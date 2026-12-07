"""Train and export the W4 gated student against locally cached frozen teachers."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch import nn
from torch.nn import functional as F

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.embedder_bakeoff import BACKBONES, CACHE, train_manifest

STUDENTS = ("siglip256", "siglip384")
MIN_PARITY = 0.9999
MODELS = {
    "siglip256": "3f9f96cb90da5dbc758b01813f2f6f1aee24c1ab",
    "siglip384": "f775b65a79762255128c981547af89addcfe0f88",
    "dinov2base": "f9e44c814b77203eaa57a6bdbbd535f21ede1415",
    "so400m": "e8e487298228002f3d8a82e0cd5c8ea9c567f57f",
}


def crop_tensor(image, side):
    boxed, _, _ = eh._resize_canvas(image, side, side, (128, 128, 128), Image.Resampling.BICUBIC)
    return torch.from_numpy(np.asarray(boxed, dtype=np.float32).transpose(2, 0, 1) / 255 - .5) / .5


class ImageNetInput(nn.Module):
    def __init__(self, backbone):
        super().__init__()
        self.backbone = backbone
        self.register_buffer("mean", torch.tensor([.485, .456, .406]).reshape(1, 3, 1, 1))
        self.register_buffer("std", torch.tensor([.229, .224, .225]).reshape(1, 3, 1, 1))

    def forward(self, x):
        return self.backbone((.5 * x + .5 - self.mean) / self.std)


class PooledVision(nn.Module):
    def __init__(self, vision):
        super().__init__()
        self.vision = vision

    def forward(self, pixels):
        return self.vision(pixel_values=pixels).pooler_output


class GatedNullAxis(nn.Module):
    def __init__(self, dimension):
        super().__init__()
        self.gate = nn.Linear(dimension, 1)
        nn.init.zeros_(self.gate.weight)
        nn.init.constant_(self.gate.bias, 2.)

    def forward(self, features):
        direction = F.normalize(features.float(), dim=-1)
        g = self.gate(features).float().sigmoid()
        return F.normalize(torch.cat((g * direction, 1 - g), dim=-1), dim=-1)


def load_backbone(name, checkpoint, *, attention):
    from transformers import Dinov2Model, SiglipVisionModel

    source = str(checkpoint or BACKBONES[name][0])
    kwargs = {"attn_implementation": attention, "revision": MODELS[name]}
    if checkpoint is not None:
        if (checkpoint / "revision").read_text().strip() != MODELS[name]:
            raise ValueError(f"Checkpoint revision mismatch for {name}")
        kwargs["local_files_only"] = True
    if name == "dinov2base":
        return ImageNetInput(PooledVision(Dinov2Model.from_pretrained(source, **kwargs)))
    return PooledVision(SiglipVisionModel.from_pretrained(source, **kwargs))


def relational_kl(student, teacher, tau=.08):
    if student.shape[0] != teacher.shape[0] or student.shape[0] < 2 or tau <= 0:
        raise ValueError("Relational KL requires matching batches of at least two and positive temperature")
    n = student.shape[0]
    mask = ~torch.eye(n, dtype=torch.bool, device=student.device)
    student = F.normalize(student.float(), dim=-1)
    teacher = F.normalize(teacher.detach().float(), dim=-1)
    predicted = ((student @ student.T)[mask].reshape(n, n - 1) / tau).log_softmax(dim=-1)
    target = ((teacher @ teacher.T)[mask].reshape(n, n - 1) / tau).log_softmax(dim=-1)
    return F.kl_div(predicted, target, reduction="batchmean", log_target=True)


def export_onnx(model, pixels, path):
    import onnxruntime as ort

    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".staging.onnx")
    model = model.cpu().float().eval()
    pixels = pixels.cpu().float()
    try:
        with torch.inference_mode():
            torch.onnx.export(model, (pixels[:1],), str(staged), opset_version=17, dynamo=False,
                              input_names=["pixels"], output_names=["embedding"],
                              dynamic_axes={"pixels": {0: "batch"}, "embedding": {0: "batch"}})
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = min(4, torch.get_num_threads())
            opts.inter_op_num_threads = 1
            session = ort.InferenceSession(str(staged), sess_options=opts, providers=["CPUExecutionProvider"])
            results = []
            for batch in pixels.split(5):
                expected = model(batch)
                received, = session.run(["embedding"], {"pixels": batch.numpy()})
                results.append(F.cosine_similarity(expected, torch.from_numpy(received)).min().item())
            parity = float(np.min(results))
        if not np.isfinite(parity) or parity < MIN_PARITY:
            raise ValueError(f"Minimum per-crop cosine parity {parity:.8f} is below {MIN_PARITY}")
        staged.replace(path)
        return parity
    finally:
        staged.unlink(missing_ok=True)


def student_model(name, checkpoint, attention):
    pooled = load_backbone(name, checkpoint, attention=attention)
    pooled.requires_grad_(False)
    pooled.vision.head.requires_grad_()
    for layer in pooled.vision.encoder.layers[-2:]:
        layer.requires_grad_()
    return nn.Sequential(pooled, GatedNullAxis(pooled.vision.config.hidden_size))


def loss_terms(vectors, targets, labels, prototypes, tau):
    relational = relational_kl(vectors, targets, tau)
    similarities = vectors @ prototypes.T
    product = labels >= 0
    known = labels[product]
    positives = similarities[product, known]
    proto = F.cross_entropy(similarities[product] / tau, known, reduction="sum") / product.sum().clamp_min(1)
    negative_scores = similarities[~product].amax(dim=1)
    cal = (F.relu(.78 - positives).square().sum() / product.sum().clamp_min(1)
           + F.relu(negative_scores - .40).square().sum() / (~product).sum().clamp_min(1))
    return relational, proto, cal


class CropDataset(torch.utils.data.Dataset):
    def __init__(self, bundle, side, rows, targets=None):
        self.bundle, self.side, self.rows, self.targets = bundle, side, rows, targets

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        row = self.rows[i]
        with Image.open(eh._relative_path(self.bundle, row["path"])) as image:
            pixels = crop_tensor(image.convert("RGB"), self.side)
        return (pixels, row["label"]) if self.targets is None else (pixels, row["label"], self.targets[i])


def bundle_rows(bundle):
    metadata = json.loads((bundle / "crops.json").read_text())
    rows, skus = metadata["rows"], metadata["skus"]
    manifest = train_manifest(eh.MANIFEST)
    if metadata["manifest_sha256"] != eh.sha256_file(eh.MANIFEST):
        raise ValueError("Bundle manifest SHA-256 differs from the locked manifest")
    if skus != sorted(manifest["seen_skus"]) or set(skus) & set(manifest["unseen_skus"]):
        raise ValueError("Bundle must contain exactly the verified seen labels")
    allowed = set(manifest["splits"]["photoreal_train"]["family_ids"])
    held = {family for name, split in manifest["splits"].items() if name != "photoreal_train"
            for family in split["family_ids"]}
    for index, row in enumerate(rows):
        suffix = "png" if row["source"] == "gallery" else "jpg"
        label = row["label"]
        if row["path"] != f"crops/{index:06d}.{suffix}" or type(label) is not int or not -1 <= label < len(skus):
            raise ValueError(f"Invalid crop record {index}")
        if row["source"] not in ("phase3", "photoreal_train", "gallery") or row["family"] in held:
            raise ValueError(f"Invalid training source for crop {index}")
        if row["source"] == "photoreal_train" and row["family"] not in allowed:
            raise ValueError(f"Photoreal crop {index} does not belong to training")
        if row["source"] == "gallery" and (row["family"] is not None or row["label"] < 0):
            raise ValueError(f"Invalid gallery crop {index}")
        if row["source"] == "phase3" and not row["family"].startswith("w4-phase3:"):
            raise ValueError(f"Invalid Phase 3 crop {index}")
    return rows, skus


@torch.no_grad()
def gallery_prototypes(model, gallery, classes, device):
    model.eval()
    sums = counts = None
    for pixels, labels in gallery:
        vectors = model(pixels.to(device))
        labels = labels.to(device)
        if sums is None:
            sums = vectors.new_zeros((classes, vectors.shape[-1]))
            counts = vectors.new_zeros(classes)
        sums.index_add_(0, labels, vectors)
        counts.index_add_(0, labels, torch.ones_like(labels, dtype=vectors.dtype))
    if sums is None or (counts == 0).any():
        raise ValueError("Gallery is missing one or more prototypes")
    return F.normalize(sums / counts[:, None], dim=-1)


def train(args):
    torch.manual_seed(42)
    device = torch.device("cuda:0")
    rows, skus = bundle_rows(args.bundle)
    teacher_path = args.bundle / "teacher.npy"
    teacher = json.loads((args.bundle / "teacher.json").read_text())
    if teacher != {"crops_sha256": eh.sha256_file(args.bundle / "crops.json"),
                   "teacher_sha256": eh.sha256_file(teacher_path)}:
        raise ValueError("Teacher cache fingerprint differs from the crop bundle")
    targets = np.load(teacher_path, allow_pickle=False)
    if (targets.shape != (len(rows), 1920) or not np.isfinite(targets).all()
            or not np.allclose(np.linalg.norm(targets, axis=1), 1., atol=1e-5)):
        raise ValueError("Teacher matrix does not match the crop bundle")
    if len(rows) < args.batch:
        raise ValueError("Training bundle has fewer crops than one batch")
    side = BACKBONES[args.student][1]
    data = CropDataset(args.bundle, side, rows, torch.from_numpy(targets))
    gallery_data = CropDataset(args.bundle, side, [row for row in rows if row["source"] == "gallery"])
    batches = torch.utils.data.DataLoader(data, batch_size=args.batch, shuffle=True, drop_last=True,
                                          num_workers=2, pin_memory=True, persistent_workers=True)
    gallery = torch.utils.data.DataLoader(gallery_data, batch_size=args.batch, num_workers=2, pin_memory=True)
    model = student_model(args.student, args.backbone, "sdpa").to(device)
    learnable = {name: param for name, param in model.named_parameters() if param.requires_grad}
    optimizer = torch.optim.AdamW([
        {"params": [p for name, p in learnable.items() if ".encoder." in name], "lr": 3e-5},
        {"params": [p for name, p in learnable.items() if ".encoder." not in name], "lr": 1e-4},
    ], weight_decay=.01)
    scaler = torch.amp.GradScaler("cuda")
    prototypes = gallery_prototypes(model, gallery, len(skus), device)
    history = []
    for epoch in range(args.epochs):
        model.train()
        totals = torch.zeros(3, device=device)
        for step, (pixels, labels, teacher) in enumerate(batches, start=1):
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast("cuda", dtype=torch.float16):
                vectors = model(pixels.to(device, non_blocking=True))
            terms = loss_terms(vectors, teacher.to(device, non_blocking=True), labels.to(device, non_blocking=True),
                               prototypes, .08)
            scaler.scale(terms[0] + terms[1] + 2 * terms[2]).backward()
            scaler.unscale_(optimizer)
            nn.utils.clip_grad_norm_(learnable.values(), 1.)
            scaler.step(optimizer)
            scaler.update()
            totals += torch.stack(terms).detach()
            if step % 25 == 0:
                print(f"epoch {epoch + 1}/{args.epochs} batch {step}/{len(batches)}: {(totals / step).tolist()}", flush=True)
        fitted_gallery = gallery_prototypes(model, gallery, len(skus), device)
        prototypes = F.normalize(.8 * prototypes + .2 * fitted_gallery, dim=-1)
        history.append(dict(zip(("relational_kl", "prototype_nce", "calibration"), (totals / len(batches)).tolist(), strict=True)))
        print(json.dumps({"epoch": epoch + 1, **history[-1]}), flush=True)
        dest = args.output / "student.pt"
        staged = dest.with_suffix(".part")
        torch.save({"student": args.student, "revision": MODELS[args.student], "history": history,
                    "state": {name: param.detach().cpu() for name, param in learnable.items()}}, staged)
        staged.replace(dest)


def export(args):
    checkpoint = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    name = checkpoint["student"]
    if name not in STUDENTS or checkpoint["revision"] != MODELS[name]:
        raise ValueError("Unsupported student checkpoint revision")
    model = student_model(name, CACHE / "models" / name, "eager")
    expected = {key for key, value in model.named_parameters() if value.requires_grad}
    if expected != set(checkpoint["state"]):
        raise ValueError("Student checkpoint does not cover all trainable tensors")
    model.load_state_dict(checkpoint["state"], strict=False)
    rows, _ = bundle_rows(args.bundle)
    side = BACKBONES[name][1]
    dataset = CropDataset(args.bundle, side, rows)
    indices = np.linspace(0, len(dataset) - 1, min(26, len(dataset)), dtype=int)
    pixels = torch.stack([dataset[i][0] for i in indices])
    parity = export_onnx(model, pixels, args.output / "embedder.onnx")
    report = {"student": name, "revision": MODELS[name], "min_cosine_parity": parity,
              "parity_crops": len(pixels), "history": checkpoint["history"], "embedder_size": side}
    (args.output / "export.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit = commands.add_parser("train")
    fit.add_argument("--student", choices=STUDENTS, required=True)
    fit.add_argument("--backbone", type=Path)
    fit.add_argument("--batch", type=int, default=24)
    fit.add_argument("--epochs", type=int, default=5)
    save = commands.add_parser("export")
    save.add_argument("--checkpoint", type=Path, required=True)
    for command in (fit, save):
        command.add_argument("--bundle", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.output.resolve().is_relative_to(CACHE):
        parser.error(f"Write outputs under {CACHE}")
    if args.command == "train" and (args.batch < 2 or args.epochs < 1):
        parser.error("Training needs a batch size of at least two and at least one epoch")
    torch.set_num_threads(4)
    args.output.mkdir(parents=True, exist_ok=True)
    (train if args.command == "train" else export)(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
