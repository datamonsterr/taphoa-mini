"""Train D-FINE-M at 640 px from verified W3 stage bundles."""

import argparse
import json
import random
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch
from PIL import Image
from torch.utils.data import DataLoader, Dataset
from transformers import DFineForObjectDetection

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.detr_data import letterbox, target_boxes
from ml.autoresearch.detr_detector_onnx import IMAGENET_MEAN, IMAGENET_STD
from ml.autoresearch.prepare_detr_pretraining import CAPS, with_replay, write_json

SIZE = 640
BASE_SHA256 = "5a53154fb87af91ad1ca3081599f21423a5681c46b613e15f2ff556837b02634"


def load_bundle(path: Path, stage: str, manifest_sha: str) -> tuple[list, dict]:
    bundle = json.loads(path.read_text())
    if bundle.get("schema") != 1 or bundle.get("stage") != stage or not bundle.get("records"):
        raise ValueError(f"Invalid training bundle: {path}")
    meta = bundle["audit"] if stage == "a" else bundle
    if meta.get("benchmark_manifest_sha256") != manifest_sha:
        raise ValueError(f"Training bundle refers to a different benchmark: {path}")
    sources = {"a": "stage_a", "b": "phase3", "c": "photoreal_train"}
    records = bundle["records"]
    if any(row["source"] != sources[stage] for row in records):
        raise ValueError(f"Unexpected training source: {path}")
    if len({row["sha256"] for row in records}) != len(records):
        raise ValueError(f"Duplicate training images in {path}")
    if stage == "a":
        approved = {row["training_sha256"] for row in meta["decisions"] if row["outcome"] == "approved"}
        if not meta["protected_images"] or not meta["protected_phashes"] or not meta["review_sha256"]:
            raise ValueError(f"Missing Stage A screening evidence: {path}")
        if len(approved) != meta["outcomes"]["approved"] or approved != {row["sha256"] for row in records}:
            raise ValueError(f"Stage A records differ from the screening audit: {path}")
    rows = []
    for row in records:
        image = eh._relative_path(path.parent, row["image"])
        if eh.sha256_file(image) != row["sha256"]:
            raise ValueError(f"Bundled training image changed: {image}")
        rows.append((image, row["boxes"], row["source"]))
    return rows, meta


class RetailDataset(Dataset):
    def __init__(self, rows: list):
        self.rows = rows
        self.mean = torch.tensor(IMAGENET_MEAN)[:, None, None]
        self.std = torch.tensor(IMAGENET_STD)[:, None, None]

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int) -> tuple[torch.Tensor, dict]:
        path, boxes, _ = self.rows[index]
        with Image.open(path) as image:
            pixels, scale, offset = letterbox(image, SIZE)
        normalized = (torch.from_numpy(pixels) - self.mean) / self.std
        return normalized, {
            "boxes": torch.from_numpy(target_boxes(boxes, SIZE, scale, offset)),
            "class_labels": torch.zeros(len(boxes), dtype=torch.long),
        }


def collate(samples):
    images, targets = zip(*samples, strict=True)
    return torch.stack(images), list(targets)


def train_epoch(model, loader, optimizer, scaler, device, epoch: int) -> float:
    model.train()
    total = 0.
    for step, (images, targets) in enumerate(loader, 1):
        images = images.to(device, non_blocking=True)
        targets = [{key: value.to(device, non_blocking=True) for key, value in row.items()} for row in targets]
        optimizer.zero_grad(set_to_none=True)
        with torch.autocast(device.type, dtype=torch.float16, enabled=scaler.is_enabled()):
            result = model(pixel_values=images, labels=targets)
        loss = result.loss
        if not loss.isfinite():
            raise FloatingPointError(f"Non-finite D-FINE loss at epoch {epoch}, step {step}")
        scaler.scale(loss).backward()
        scaler.unscale_(optimizer)
        torch.nn.utils.clip_grad_norm_(model.parameters(), .1)
        scaler.step(optimizer)
        scaler.update()
        total += loss.detach().item()
        if step == 1 or step % 50 == 0:
            print(f"epoch={epoch} batch={step}/{len(loader)} loss={total / step:.5f}", flush=True)
    return total / len(loader)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["a", "b", "c"])
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--stage-a", type=Path, required=True)
    parser.add_argument("--phase3", type=Path, nargs="*", default=[])
    parser.add_argument("--photoreal", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--epochs", type=int)
    parser.add_argument("--batch", type=int, default=4)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=5050)
    parser.add_argument("--fp32", action="store_true")
    args = parser.parse_args()
    manifest_sha = eh.sha256_file(eh.MANIFEST)
    stage_a, _ = load_bundle(args.stage_a, "a", manifest_sha)
    data_paths = [args.stage_a]
    checkpoint_sha = eh.sha256_file(args.checkpoint / "model.safetensors")
    phase3 = []
    if args.stage == "a":
        epochs = 10 if args.epochs is None else args.epochs
        if not 10 <= epochs <= 15:
            parser.error("Stage A requires 10–15 epochs")
        if checkpoint_sha != BASE_SHA256:
            parser.error("Stage A requires the pinned COCO-only D-FINE-M checkpoint")
    else:
        parent = json.loads((args.checkpoint / "training.json").read_text())
        prior = {"b": "a", "c": "b"}[args.stage]
        if parent["stage"] != prior or parent["benchmark_manifest_sha256"] != manifest_sha or (
            parent["checkpoint_sha256"] != checkpoint_sha
            or parent["data_sha256"][0] != eh.sha256_file(args.stage_a)
        ):
            parser.error(f"Stage {args.stage.upper()} requires the completed Stage {prior.upper()} checkpoint")
        phase_digests = set()
        for path in args.phase3:
            rows, meta = load_bundle(path, "b", manifest_sha)
            digests = {row["sha256"] for row in meta["records"]}
            if phase_digests & digests:
                parser.error("Phase-3 curriculum reuses input images across bins")
            phase_digests.update(digests)
            phase3.append((meta["cap"], rows))
        phase3.sort()
        if [cap for cap, _ in phase3] != list(CAPS) or sum(len(rows) for _, rows in phase3) < 3000:
            parser.error("The Phase-3 curriculum requires all five caps and at least 3,000 scenes")
        data_paths.extend(sorted(args.phase3))
        epochs = len(CAPS)
        if args.stage == "c":
            if args.photoreal is None:
                parser.error("Stage C requires the photoreal_train bundle")
            photoreal, _ = load_bundle(args.photoreal, "c", manifest_sha)
            data_paths.append(args.photoreal)
            epochs = 3 if args.epochs is None else args.epochs
        elif args.epochs not in (None, epochs):
            parser.error("Stage B runs one epoch at each of the five occlusion caps")
    if min(epochs, args.batch) < 1 or args.workers < 0:
        parser.error("Invalid training epoch, batch or worker count")
    if args.output.exists():
        parser.error(f"Checkpoint already exists: {args.output}")
    if not torch.cuda.is_available():
        parser.error("Run training on the authorized Colab CUDA runtime")
    device = torch.device("cuda")
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    torch.set_num_threads(2)
    settings = {"id2label": {0: "product"}, "label2id": {"product": 0}, "ignore_mismatched_sizes": True}
    model = DFineForObjectDetection.from_pretrained(
        args.checkpoint, local_files_only=True, **(settings if args.stage == "a" else {}),
    ).to(device)
    if model.config.num_labels != 1 or model.config.num_queries != 300:
        raise ValueError("W3 requires a one-class, 300-query detector")
    scaler = torch.amp.GradScaler("cuda", enabled=not args.fp32)
    optimizer = torch.optim.AdamW(model.parameters(), lr={"a": 2e-4, "b": 1e-4, "c": 4e-5}[args.stage],
                                  weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, epochs)
    history = []
    for epoch in range(epochs):
        seed = args.seed + epoch
        if args.stage == "a":
            rows = stage_a
        elif args.stage == "b":
            rows = with_replay(phase3[epoch][1], stage_a, seed)
        else:
            rng = random.Random(seed)
            synthetic = [row for _, rows_at_cap in phase3 for row in rng.sample(rows_at_cap, 60)]
            repeated_photoreal = [*photoreal]
            repeated_photoreal.extend(rng.choices(photoreal, k=max(0, len(synthetic) - len(photoreal))))
            rows = with_replay(repeated_photoreal + synthetic, stage_a, seed)
        mix = dict(Counter(row[2] for row in rows))
        print(f"stage={args.stage} epoch={epoch + 1}/{epochs} mix={mix}", flush=True)
        loader = DataLoader(
            RetailDataset(rows), batch_size=args.batch, shuffle=True, num_workers=args.workers, collate_fn=collate,
            pin_memory=True, generator=torch.Generator().manual_seed(seed),
        )
        average_loss = train_epoch(model, loader, optimizer, scaler, device, epoch + 1)
        scheduler.step()
        history.append({"epoch": epoch + 1, "average_loss": average_loss, "mix": mix})

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output.parent) as temporary:
        destination = Path(temporary) / "model"
        model.save_pretrained(destination, safe_serialization=True)
        write_json(destination / "training.json", {
            "stage": args.stage, "size": SIZE, "seed": args.seed, "history": history,
            "benchmark_manifest_sha256": manifest_sha, "checkpoint_sha256": eh.sha256_file(
                destination / "model.safetensors"
            ),
            "parent_sha256": checkpoint_sha, "data_sha256": [eh.sha256_file(path) for path in data_paths],
        })
        destination.rename(args.output)
    print(args.output, flush=True)


if __name__ == "__main__":
    main()
