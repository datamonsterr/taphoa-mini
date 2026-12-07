#!/usr/bin/env python3
"""Build a seen-only hybrid dataset, train one iteration, and measure it."""

from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
from pathlib import Path

import yaml
from PIL import Image

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch.eval_harness import sha256_file, verify_integrity

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CACHE = Path.home() / ".cache" / "taphoa-ml"


def path_under(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes {root}: {relative}")
    return path


def filter_references(source: Path, destination: Path, seen: set[str]) -> dict:
    index = json.loads((source / "references_index.json").read_text())
    skus = {sku["id"]: sku for sku in index["skus"] if sku["id"] in seen}
    if skus.keys() != seen:
        raise ValueError("Reference index is missing seen SKU metadata")
    references = [ref for ref in index["references"] if ref["sku_id"] in seen]
    if {ref["sku_id"] for ref in references} != seen:
        raise ValueError("Every seen SKU needs at least one synthesis reference")

    for ref in references:
        for field, kind in (("raw_path", "raw"), ("cutout_path", "cutouts")):
            relative = Path(ref[field])
            if relative.parts[:2] != (kind, ref["sku_id"]):
                raise ValueError(
                    f"Reference does not belong to {ref['sku_id']}: {relative}"
                )
            source_path = path_under(source, str(relative)).resolve(strict=True)
            destination_path = path_under(destination, str(relative))
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            if not destination_path.is_symlink():
                destination_path.symlink_to(source_path)
    filtered = {"skus": list(skus.values()), "references": references}
    (destination / "references_index.json").write_text(
        json.dumps(filtered, ensure_ascii=False)
    )
    return skus


def source_sample(
    rows: list[dict], size: int, group: str, rng: random.Random
) -> list[dict]:
    """Sample without replacement, taking one row per group before filling the rest."""
    indices = rng.sample(range(len(rows)), len(rows))
    first_by_group = {}
    for index in indices:
        first_by_group.setdefault(rows[index][group], index)
    first = list(first_by_group.values())
    first_set = set(first)
    return [
        rows[index]
        for index in (first + [i for i in indices if i not in first_set])[:size]
    ]


def link_scene(root: Path, split: str, name: str, image: Path, label: Path) -> None:
    (root / "images" / split / f"{name}{image.suffix}").symlink_to(image.resolve())
    (root / "labels" / split / f"{name}.txt").symlink_to(label.resolve())


def add_scene_crops(
    image: Image.Image,
    items: list[dict],
    source: str,
    scene_number: int,
    family: str,
    skus: dict,
    dataset: Path,
    pad: float,
) -> list[dict]:
    width, height = image.size
    rows = []
    for item_number, item in enumerate(items):
        sku = item["sku_id"]
        if sku not in skus:
            raise ValueError(f"Training family {family} contains a non-seen SKU: {sku}")
        x1, y1, x2, y2 = item["bbox"]
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError(f"Invalid training box in {family}: {item['bbox']}")
        dx, dy = pad * (x2 - x1), pad * (y2 - y1)
        crop_box = (
            max(0, x1 - dx),
            max(0, y1 - dy),
            min(width, x2 + dx),
            min(height, y2 + dy),
        )
        rel = f"crops/{source}_{scene_number:05d}_{item_number:02d}.jpg"
        image.crop(crop_box).save(dataset / rel, quality=95)
        rows.append(
            {
                "sku_id": sku,
                "lookalike_group": skus[sku].get("lookalike_group", ""),
                "family_id": family,
                "source": source,
                "weight": 1.0,
                "rel_path": rel,
            }
        )
    return rows


def prepare_hybrid_dataset(
    root: Path, gallery: Path, manifest: dict, config: dict, work_dir: Path
) -> tuple[Path, list[dict]]:
    synth = config["synthesis"]
    seed = config["seed"]
    fraction = float(synth["photoreal_fraction"])
    if not 0.10 <= fraction <= 0.15:
        raise ValueError("photoreal_fraction must be between 0.10 and 0.15")
    crop_pad = float(synth["crop_padding"])
    if not 0 <= crop_pad <= 1:
        raise ValueError("crop_padding must be between 0 and 1")
    if not 1 <= synth["min_items"] <= synth["max_items"] <= 5:
        raise ValueError("Synthetic basket sizes must be in 1..5")

    photo_split = manifest["splits"]["photoreal_train"]
    photos = json.loads(path_under(root, photo_split["path"]).read_text())
    if not photos or {scene["family_id"] for scene in photos} != set(
        photo_split["family_ids"]
    ):
        raise ValueError("Missing or inconsistent photoreal_train families")
    seen = set(manifest["seen_skus"])
    if seen.intersection(manifest["unseen_skus"]):
        raise ValueError("Seen and unseen SKU sets overlap")
    for scene in photos:
        if not scene["items"] or any(
            item["sku_id"] not in seen for item in scene["items"]
        ):
            raise ValueError(f"Empty or unseen-SKU training scene: {scene['scene_id']}")
        image = path_under(root, scene["image_path"])
        if sha256_file(image) != scene["image_sha256"]:
            raise ValueError(f"Photoreal training image SHA-256 mismatch: {image}")

    # Count every selected photoreal scene once. Hold out separately generated
    # cut-paste scenes for the detector's checkpoint selection.
    num_cutpaste = round(len(photos) / fraction) - len(photos)
    num_val = int(synth["synthetic_validation_scenes"])
    if num_val < 1:
        raise ValueError("synthetic_validation_scenes must be positive")
    total = num_cutpaste + num_val + 1  # The synthesizer also requires a test fold.
    refs = work_dir / "seen_references"
    skus = filter_references(gallery, refs, seen)
    synthetic = work_dir / "synthetic"
    command = [
        sys.executable,
        str(REPO / "ml/scripts/synthesize_dataset.py"),
        "--references-dir",
        str(refs),
        "--output-dir",
        str(synthetic),
        "--num-scenes",
        str(total),
        "--train-ratio",
        str(num_cutpaste / total),
        "--val-ratio",
        str(num_val / total),
        "--seed",
        str(seed),
        "--class-agnostic",
    ]
    for key in (
        "min_items",
        "max_items",
        "img_width",
        "img_height",
        "max_iou",
        "lookalike_prob",
    ):
        command.extend([f"--{key.replace('_', '-')}", str(synth[key])])
    if synth.get("background_dir"):
        bg = Path(synth["background_dir"]).expanduser().resolve(strict=True)
        command.extend(["--bg-dir", str(bg)])
    subprocess.run(command, cwd=REPO, check=True)

    dataset = work_dir / "hybrid"
    for split in ("train", "val"):
        for kind in ("images", "labels"):
            (dataset / kind / split).mkdir(parents=True)
    (dataset / "crops").mkdir()
    (dataset / "photo_labels").mkdir()
    synth_crops = []
    metadata = json.loads((synthetic / "metadata.json").read_text())
    if (
        metadata["split_counts"]["train"] != num_cutpaste
        or metadata["split_counts"]["val"] != num_val
    ):
        raise ValueError(
            "Synthetic compositor did not produce every requested train and validation scene"
        )

    for number, scene in enumerate(metadata["scenes"]):
        split = scene["split"]
        if split not in ("train", "val"):
            continue
        image_path = synthetic / "yolo" / scene["image_rel"]
        label_path = synthetic / "yolo" / scene["label_rel"]
        link_scene(dataset, split, f"cutpaste_{number:05d}", image_path, label_path)
        if split == "train":
            items = []
            for item in scene["items"]:
                x, y, width, height = item["bbox_xywh"]
                items.append(
                    {"sku_id": item["sku_id"], "bbox": (x, y, x + width, y + height)}
                )
            with Image.open(image_path) as image:
                synth_crops.extend(
                    add_scene_crops(
                        image.convert("RGB"),
                        items,
                        "cutpaste",
                        number,
                        scene["scene_id"],
                        skus,
                        dataset,
                        crop_pad,
                    )
                )

    photo_crops = []
    for number, scene in enumerate(photos):
        name = f"photoreal_{number:05d}"
        image_path = path_under(root, scene["image_path"])
        label_path = dataset / "photo_labels" / f"{name}.txt"
        with Image.open(image_path) as image:
            photo_crops.extend(
                add_scene_crops(
                    image.convert("RGB"),
                    scene["items"],
                    "photoreal",
                    number,
                    scene["family_id"],
                    skus,
                    dataset,
                    crop_pad,
                )
            )
            width, height = image.size
        lines = []
        for item in scene["items"]:
            x1, y1, x2, y2 = item["bbox"]
            box = (
                (x1 + x2) / (2 * width),
                (y1 + y2) / (2 * height),
                (x2 - x1) / width,
                (y2 - y1) / height,
            )
            lines.append("0 " + " ".join(f"{v:.8f}" for v in box))
        label_path.write_text("\n".join(lines) + "\n")
        link_scene(dataset, "train", name, image_path, label_path)

    num_synth_crops = min(
        len(synth_crops), round(len(photo_crops) / fraction) - len(photo_crops)
    )
    num_photo_crops = min(
        len(photo_crops), round(num_synth_crops * fraction / (1 - fraction))
    )
    rng = random.Random(seed)
    embed_rows = source_sample(synth_crops, num_synth_crops, "sku_id", rng)
    embed_rows += source_sample(photo_crops, num_photo_crops, "family_id", rng)
    scene_fraction = len(photos) / (num_cutpaste + len(photos))
    crop_fraction = num_photo_crops / len(embed_rows)
    if not (0.10 <= scene_fraction <= 0.15 and 0.10 <= crop_fraction <= 0.15):
        raise ValueError(
            "Hybrid scene or crop split could not satisfy the 10–15% photoreal fraction"
        )

    (dataset / "detector.yaml").write_text(
        yaml.safe_dump(
            {
                "path": str(dataset),
                "train": "images/train",
                "val": "images/val",
                "names": {0: "product"},
            }
        )
    )
    (dataset / "embedder_train.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in embed_rows)
    )
    mix = {
        "seed": seed,
        "cutpaste_scenes": num_cutpaste,
        "photoreal_scenes": len(photos),
        "synthetic_validation_scenes": num_val,
        "photoreal_scene_fraction": scene_fraction,
        "cutpaste_crops": num_synth_crops,
        "photoreal_crops": num_photo_crops,
        "photoreal_crop_fraction": crop_fraction,
    }
    (dataset / "training_mix.json").write_text(json.dumps(mix, indent=2) + "\n")
    print(json.dumps(mix), flush=True)
    return dataset, embed_rows


def train_detector(
    dataset: Path, work_dir: Path, config: dict, cuda: bool, seed: int
) -> Path:
    from ultralytics import YOLO

    model = YOLO(config["model"])
    result = model.train(
        data=str(dataset / "detector.yaml"),
        epochs=config["epochs"],
        imgsz=config["imgsz"],
        batch=config["batch"],
        seed=seed,
        device=0 if cuda else "cpu",
        project=str(work_dir),
        name="detector_training",
        workers=config["workers"],
        verbose=False,
        plots=False,
    )
    checkpoint = Path(result.save_dir) / "weights" / "best.pt"
    exported = YOLO(str(checkpoint)).export(
        format="onnx",
        imgsz=config["imgsz"],
        opset=17,
        dynamic=False,
        nms=False,
        device="cpu",
    )
    detector = work_dir / "detector.onnx"
    shutil.move(exported, detector)
    return detector


def train_embedder(
    dataset: Path, rows: list[dict], work_dir: Path, config: dict, cuda: bool, seed: int
) -> Path:
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, get_peft_model
    from pytorch_metric_learning import losses, miners
    from torch.utils.data import DataLoader
    from transformers import AutoModel

    from ml.train.common import SIGLIP2_MEAN, SIGLIP2_STD, set_seed
    from ml.train.run_v2_embedder import (
        BalancedSubCenterArcFaceLoss,
        BrandFamilyPKSampler,
        Siglip2VisionWrapper,
        V2EmbedderTrainDataset,
        export_embedder_onnx_and_verify,
    )

    set_seed(seed)
    device = torch.device("cuda" if cuda else "cpu")
    backbone = AutoModel.from_pretrained(config["backbone"])
    dim = backbone.config.vision_config.hidden_size
    lora = get_peft_model(
        backbone.vision_model,
        LoraConfig(
            r=config["lora_rank"],
            lora_alpha=config["lora_alpha"],
            lora_dropout=0.05,
            use_dora=config["use_dora"],
            target_modules=["q_proj", "k_proj", "v_proj", "out_proj"],
            modules_to_save=["head"],
            bias="none",
        ),
    )
    model = Siglip2VisionWrapper(lora).to(device)

    sku_to_label = {
        sku: label for label, sku in enumerate(sorted({row["sku_id"] for row in rows}))
    }
    if len(sku_to_label) < 2:
        raise ValueError(
            "Metric learning requires crop samples for at least two seen SKUs"
        )
    side = config["side"]
    dataset_v2 = V2EmbedderTrainDataset(
        dataset, rows, sku_to_label, side, SIGLIP2_MEAN, SIGLIP2_STD, True
    )
    sampler = BrandFamilyPKSampler(
        rows,
        p_classes=min(config["classes_per_batch"], len(sku_to_label)),
        k_instances=config["instances_per_class"],
        batches_per_epoch=config["batches_per_epoch"],
        seed=seed,
    )
    batches = DataLoader(
        dataset_v2,
        batch_sampler=sampler,
        num_workers=config["workers"],
        pin_memory=cuda,
    )

    arcface = BalancedSubCenterArcFaceLoss(
        len(sku_to_label), dim, sub_centers=3, margin_deg=20.0, scale=32.0
    ).to(device)
    ms_loss = losses.MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5).to(device)
    ms_miner = miners.MultiSimilarityMiner(epsilon=0.15)
    optimizer = torch.optim.AdamW(
        [
            {
                "params": [
                    param for param in model.parameters() if param.requires_grad
                ],
                "lr": config["learning_rate"],
            },
            {"params": arcface.parameters(), "lr": 1e-3},
        ],
        weight_decay=1e-2,
    )
    amp_type = (
        torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else torch.float16
    )
    scaler = torch.amp.GradScaler("cuda", enabled=cuda and amp_type == torch.float16)

    for epoch in range(config["epochs"]):
        model.train()
        total_loss = 0.0
        for images, labels in batches:
            images, labels = (
                images.to(device, non_blocking=cuda),
                labels.to(device, non_blocking=cuda),
            )
            optimizer.zero_grad(set_to_none=True)
            with torch.amp.autocast("cuda", enabled=cuda, dtype=amp_type):
                embeddings = F.normalize(model(images).float(), dim=-1)
                loss = arcface(embeddings, labels)
                loss += config["multi_similarity_weight"] * ms_loss(
                    embeddings, labels, ms_miner(embeddings, labels)
                )
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(optimizer)
            scaler.update()
            total_loss += loss.item()
        print(
            f"Embedder epoch {epoch + 1} mean loss {total_loss / len(batches):.4f}",
            flush=True,
        )

    output = work_dir / "embedder.onnx"
    parity_images = []
    for row in rows[:16]:
        with Image.open(dataset / row["rel_path"]) as image:
            parity_images.append(image.convert("RGB"))
    model.eval()
    merged = Siglip2VisionWrapper(lora.merge_and_unload()).eval()
    parity = export_embedder_onnx_and_verify(
        merged,
        output,
        parity_images,
        side,
        SIGLIP2_MEAN,
        SIGLIP2_STD,
        True,
        expected_dim=dim,
    )
    if not parity["parity_gate_passed"]:
        raise RuntimeError(f"Embedder ONNX parity failed: {parity}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("colab", "local"), default="colab")
    parser.add_argument(
        "--track",
        choices=("detector", "embedder", "both", "postprocess"),
        default="both",
    )
    parser.add_argument(
        "--work-dir", required=True, type=Path, help="New directory for this iteration"
    )
    parser.add_argument(
        "--manifest", default=HERE / "benchmark_manifest.json", type=Path
    )
    parser.add_argument(
        "--benchmark-root", default=CACHE / "autoresearch_benchmark", type=Path
    )
    parser.add_argument(
        "--gallery", type=Path, help="Reference root with references_index.json"
    )
    parser.add_argument("--synth-config", default=HERE / "synth_config.yaml", type=Path)
    parser.add_argument("--inference-config", type=Path)
    parser.add_argument(
        "--detector",
        type=Path,
        help="Existing detector ONNX for embedder or postprocess track",
    )
    parser.add_argument(
        "--embedder",
        type=Path,
        help="Existing embedder ONNX for detector or postprocess track",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Build the hybrid data and stop before training",
    )
    args = parser.parse_args()

    manifest = verify_integrity(
        manifest_path=args.manifest, benchmark_root=args.benchmark_root
    )
    gallery = args.gallery
    if gallery is None:
        gallery = args.benchmark_root / "references"
        if not gallery.is_dir():
            gallery = CACHE / "references_100_v2"
    work_dir = args.work_dir.resolve()
    detector, embedder = args.detector, args.embedder
    train_det = args.track in ("detector", "both")
    train_emb = args.track in ("embedder", "both")

    if args.prepare_only and args.track == "postprocess":
        parser.error("--prepare-only requires a training track")
    if not args.prepare_only:
        for flag, train, artifact in (
            ("--detector", train_det, detector),
            ("--embedder", train_emb, embedder),
        ):
            if not train and (artifact is None or not artifact.is_file()):
                parser.error(
                    f"{flag} must supply an existing ONNX for the {args.track} track"
                )

    cuda = False
    if args.track != "postprocess" and not args.prepare_only:
        import torch

        cuda = torch.cuda.is_available()
        if args.backend == "colab" and not cuda:
            parser.error(
                "--backend colab requires a CUDA-enabled runtime; select a Colab GPU or use --backend local"
            )

    work_dir.mkdir(parents=True, exist_ok=False)
    if args.track != "postprocess":
        config = yaml.safe_load(args.synth_config.read_text())
        shutil.copyfile(args.synth_config, work_dir / "synth_config.yaml")
        dataset, rows = prepare_hybrid_dataset(
            args.benchmark_root, gallery, manifest, config, work_dir
        )
        if args.prepare_only:
            return 0
        if train_det:
            detector = train_detector(
                dataset, work_dir, config["detector"], cuda, config["seed"]
            )
        if train_emb:
            embedder = train_embedder(
                dataset, rows, work_dir, config["embedder"], cuda, config["seed"]
            )

    command = [
        sys.executable,
        str(HERE / "eval_harness.py"),
        "--detector",
        str(detector),
        "--embedder",
        str(embedder),
        "--gallery",
        str(gallery),
        "--manifest",
        str(args.manifest),
        "--benchmark-root",
        str(args.benchmark_root),
        "--include-index-test",
        "--output",
        str(work_dir / "metrics.json"),
    ]
    if args.inference_config:
        command.extend(["--config", str(args.inference_config)])
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
