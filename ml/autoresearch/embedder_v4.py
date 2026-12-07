"""Train and export the W1 gallery-anchored, background-gated SigLIP2 embedder."""

from __future__ import annotations

import argparse
import copy
import io
import json
import math
import random
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import torch
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from torch import nn
from torch.nn import functional as F
from torch.utils.data import DataLoader, Dataset

from ml.autoresearch.embedder_v4_data import (
    CACHE,
    SEED,
    SIDE,
    PKSampler,
    composite,
    image_tensor,
    paste_budget,
)
from ml.autoresearch.eval_harness import _crop, sha256_file
from ml.autoresearch.train_iteration import path_under

BACKBONE = "google/siglip2-base-patch16-256"
BACKBONE_REVISION = "3f9f96cb90da5dbc758b01813f2f6f1aee24c1ab"
BACKBONE_WEIGHTS_SHA256 = (
    "6125cacc01fa93bdc98a0c5101cefcd69b2ed1f8ab4f38d86f4ad5984f5dc863"
)
TARGETS = ("q_proj", "k_proj", "v_proj", "out_proj", "fc1", "fc2")


def gated_embedding(features, gate):
    features = F.normalize(features.float(), dim=-1)
    gate = gate.float().reshape(-1, 1)
    return F.normalize(torch.cat((gate * features, 1 - gate), dim=-1), dim=-1)


class Embedder(nn.Module):
    def __init__(self, vision, dimension):
        super().__init__()
        self.vision = vision
        self.projection = nn.Linear(dimension, dimension, bias=False)
        nn.init.eye_(self.projection.weight)
        self.gate = nn.Sequential(
            nn.LayerNorm(dimension),
            nn.Linear(dimension, 256),
            nn.GELU(),
            nn.Linear(256, 1),
        )
        nn.init.constant_(self.gate[-1].bias, 1.5)

    def encode(self, pixels):
        # Fixed SigLIP2 uses a native attention-pooling probe in place of a CLS patch token.
        cls = self.vision(pixel_values=pixels).pooler_output
        features = F.normalize(self.projection(cls).float(), dim=-1)
        logits = self.gate(cls).float().flatten()
        return features, logits, gated_embedding(features, logits.sigmoid())

    def forward(self, pixels):
        return self.encode(pixels)[-1]


def build_model(device, pretrained=None):
    from peft import LoraConfig, get_peft_model
    from transformers import SiglipVisionModel

    if (
        pretrained
        and sha256_file(Path(pretrained) / "model.safetensors")
        != BACKBONE_WEIGHTS_SHA256
    ):
        raise ValueError(
            "Local backbone bytes differ from the pinned public SigLIP2 weights"
        )
    vision = SiglipVisionModel.from_pretrained(
        pretrained or BACKBONE,
        revision=BACKBONE_REVISION,
        attn_implementation="sdpa",
        use_kernels=False,
    )
    teacher = copy.deepcopy(vision).requires_grad_(False).eval().to(device)
    backbone = getattr(vision, "vision_model", vision)
    last_blocks = backbone.encoder.layers[-4:]
    # Scope fc1/fc2 to the transformer MLPs to keep the native pooling probe intact.
    targets = [
        name
        for name, _ in vision.named_modules()
        if ".encoder.layers." in f".{name}." and name.split(".")[-1] in TARGETS
    ]
    if len(targets) != len(backbone.encoder.layers) * len(TARGETS):
        raise RuntimeError("Missing SigLIP2 attention/MLP adapter targets")
    vision = get_peft_model(
        vision, LoraConfig(r=16, lora_alpha=32, target_modules=targets, bias="none")
    )
    for block in last_blocks:
        block.requires_grad_(True)
    model = Embedder(vision, vision.config.hidden_size).to(device)
    lora, blocks, head = [], [], []
    for name, parameter in model.named_parameters():
        if not parameter.requires_grad:
            continue
        if "lora_" in name:
            lora.append(parameter)
        elif name.startswith("vision."):
            blocks.append(parameter)
        else:
            head.append(parameter)
    if not all((lora, blocks, head)):
        raise RuntimeError("Missing parameter group")
    groups = [
        {"params": params, "lr": lr}
        for params, lr in ((lora, 2e-4), (blocks, 2e-5), (head, 1e-3))
    ]
    return model, teacher, groups


def calibration_loss(scores, proto_labels, products):
    known = proto_labels >= 0
    target = proto_labels[known]
    products_scores = scores[known]
    mask = F.one_hot(target, scores.shape[-1]).bool()
    own = products_scores[mask]
    hardest = products_scores.masked_fill(mask, -torch.inf).amax(dim=-1)
    positive = (F.relu(0.55 - own) + F.relu(hardest - own + 0.15)).sum() / max(
        1, len(own)
    )
    background = scores[~products].amax(dim=-1)
    return positive + F.relu(background - 0.15).sum() / max(1, len(background))


def prototype_margin_loss(scores, prototypes, margin=0.15, scale=24.0):
    enrolled = prototypes >= 0
    if not bool(enrolled.any()):
        return scores.sum() * 0
    logits = scores.clone()
    logits[enrolled, prototypes[enrolled]] -= margin
    return F.cross_entropy(
        logits[enrolled] * scale, prototypes[enrolled], reduction="sum"
    ) / enrolled.sum().clamp_min(1)


def pair_loss(features, labels, cluster_ids):
    matrix = features @ features.T
    same = (labels[:, None] == labels[None, :]) & ~torch.eye(
        len(labels), dtype=torch.bool, device=labels.device
    )
    confused = (
        ~same
        & (cluster_ids[:, None] == cluster_ids[None, :])
        & (cluster_ids[:, None] >= 0)
    )
    confused &= labels[:, None] != labels[None, :]
    valid = same.any(dim=1) & confused.any(dim=1)
    nearest_other = matrix.masked_fill(~confused, -2).amax(dim=1)
    hardest_own = matrix.masked_fill(~same, 2).amin(dim=1)
    return (
        F.relu(nearest_other - hardest_own + 0.15) * valid
    ).sum() / valid.sum().clamp_min(1)


class ParameterEMA:
    def __init__(self, model, decay=0.99):
        if not 0.0 <= decay <= 1.0:
            raise ValueError("EMA decay must be in [0, 1]")
        self.decay = float(decay)
        self.params = {
            name: p for name, p in model.named_parameters() if p.requires_grad
        }
        self.shadow = {
            name: parameter.detach().clone() for name, parameter in self.params.items()
        }

    @torch.no_grad()
    def update(self):
        torch._foreach_lerp_(
            tuple(self.shadow.values()), tuple(self.params.values()), 1.0 - self.decay
        )

    @contextmanager
    def applied(self):
        with torch.no_grad():
            live = {
                name: parameter.detach().clone()
                for name, parameter in self.params.items()
            }
            for name, parameter in self.params.items():
                parameter.copy_(self.shadow[name])
        try:
            yield
        finally:
            with torch.no_grad():
                for name, parameter in self.params.items():
                    parameter.copy_(live[name])


class GalleryBank:
    def __init__(self, root, enrollment, batch_size):
        views = []
        self.ranges = []
        for paths in enrollment.values():
            start = len(views)
            for path in paths:
                with Image.open(path_under(root, path)) as image:
                    views.append(image_tensor(composite(image)))
            self.ranges.append((start, len(views)))
        self.inputs = torch.from_numpy(np.stack(views))
        self.batch_size = batch_size
        self.centroids = None

    @torch.inference_mode()
    def refresh(self, model, device, momentum=0.5):
        model.eval()
        with torch.autocast(
            device.type, enabled=device.type == "cuda", dtype=torch.float16
        ):
            vectors = torch.cat(
                [
                    model(inputs.to(device))
                    for inputs in self.inputs.split(self.batch_size)
                ]
            )
        centers = F.normalize(
            torch.stack([vectors[start:end].mean(0) for start, end in self.ranges])
        )
        if self.centroids is not None:
            centers = F.normalize(momentum * self.centroids + (1.0 - momentum) * centers)
        # Training autograd saves the detached bank for the query gradient.
        with torch.inference_mode(False):
            self.centroids = centers.clone()
        model.train()


def paste_occlusion(image, assets, rng, visibility):
    limit = paste_budget(visibility)
    if limit == 0:
        return image
    with Image.open(rng.choice(assets)) as source:
        cutout = source.convert("RGBA")
    alpha = cutout.getchannel("A")
    if alpha.getbbox() is None:
        return image
    cutout = cutout.crop(alpha.getbbox())
    # Resize to the target effective alpha coverage inside the available occlusion budget.
    opaque = np.asarray(cutout.getchannel("A"), dtype=np.float32).mean() / 255
    area = min(0.95, rng.uniform(0.15, limit) / max(0.1, opaque))
    width, height = image.size
    scale = math.sqrt(area)
    cutout = cutout.resize(
        (max(1, round(width * scale)), max(1, round(height * scale))),
        Image.Resampling.BICUBIC,
    )
    canvas = image.convert("RGBA")
    canvas.alpha_composite(
        cutout,
        (
            rng.randrange(width - cutout.width + 1),
            rng.randrange(height - cutout.height + 1),
        ),
    )
    return canvas.convert("RGB")


def query_effects(image, rng):
    width, height = image.size
    if rng.random() < 0.3:
        # QUAD maps to a projective crop without reversing text or adding gray edges.
        dx, dy = width * 0.09, height * 0.09
        quad = (
            rng.uniform(0, dx),
            rng.uniform(0, dy),
            rng.uniform(0, dx),
            height - rng.uniform(0, dy),
            width - rng.uniform(0, dx),
            height - rng.uniform(0, dy),
            width - rng.uniform(0, dx),
            rng.uniform(0, dy),
        )
        image = image.transform(
            image.size, Image.Transform.QUAD, quad, Image.Resampling.BICUBIC
        )
    if rng.random() < 0.25:
        image = image.filter(ImageFilter.GaussianBlur(rng.uniform(0.25, 1.8)))
    if rng.random() < 0.3:
        brightness = rng.uniform(0.88, 1.12)
        gains = [brightness * rng.uniform(0.97, 1.03) for _ in range(3)]
        table = [
            min(255, round(i * gain))
            for gain in gains
            for i in range(256)
        ]
        image = image.point(table)
    if rng.random() < 0.2:
        image = ImageEnhance.Contrast(image).enhance(rng.uniform(0.72, 1.15))
        glare = Image.new("L", image.size)
        from PIL import ImageDraw

        x, y = rng.randrange(width), rng.randrange(height)
        ImageDraw.Draw(glare).ellipse(
            (x - width / 5, y - height / 4, x + width / 5, y + height / 4),
            fill=rng.randint(35, 100),
        )
        image = Image.composite(
            Image.new("RGB", image.size, "white"),
            image,
            glare.filter(ImageFilter.GaussianBlur(max(1, min(image.size) / 10))),
        )
    if rng.random() < 0.3:
        with io.BytesIO() as buffer:
            image.save(buffer, "JPEG", quality=rng.randrange(48, 93))
            buffer.seek(0)
            with Image.open(buffer) as jpeg:
                image = jpeg.copy()
    return image


class Crops(Dataset):
    def __init__(self, root, data, augment=True):
        self.rows = data["rows"]
        self.paths = [path_under(root, row["path"]) for row in self.rows]
        self.products = sorted(
            {row["sku"] for row in self.rows if row["sku"] is not None}
        )
        self.classes = {sku: i for i, sku in enumerate(self.products)}
        self.enrollment = {sku: i for i, sku in enumerate(data["enrollment"])}
        self.clusters = {
            sku: i for i, cluster in enumerate(data["clusters"]) for sku in cluster
        }
        self.textures = []
        for path in sorted((root / "textures").glob("*.png")):
            with Image.open(path) as texture:
                self.textures.append(texture.copy())
        self.cutouts = list(
            dict.fromkeys(
                path
                for path, row in zip(self.paths, self.rows, strict=True)
                if row["source"] == "reference" and path.suffix.lower() == ".png"
            )
        )
        self.augment = augment

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        row, path = self.rows[index], self.paths[index]
        sku = row["sku"]
        with Image.open(path) as source:
            if row["source"] == "reference":
                draw = random.random() if self.augment else 0
                texture = random.choice(self.textures) if 0.4 <= draw < 0.8 else None
                image = composite(source, 128 if draw >= 0.8 else 240, texture)
            elif "box" in row:
                scene = ImageOps.exif_transpose(source).convert("RGB")
                pad = random.uniform(0, 0.15) if sku and self.augment else 0
                image = _crop(scene, row["box"], pad)
            else:
                image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((SIDE * 2, SIDE * 2), Image.Resampling.LANCZOS)
        if self.augment and row["source"] != "reference":
            if "box" in row and sku and self.cutouts and random.random() < 0.30:
                image = paste_occlusion(
                    image, self.cutouts, random, row.get("visibility", 1.0)
                )
            image = query_effects(image, random)
        prototype = self.enrollment.get(sku, -1) if row["source"] != "reference" else -1
        return (
            image_tensor(image),
            self.classes.get(sku, -1),
            prototype,
            self.clusters.get(sku, -1),
        )


def schedule(step, steps):
    warmup = max(1, round(0.05 * steps))
    if step < warmup:
        return (step + 1) / warmup
    return 0.5 * (1 + math.cos(math.pi * (step - warmup) / max(1, steps - warmup)))


def export_onnx(model, samples, output):
    import onnxruntime as ort

    model = model.eval().cpu().float()
    if hasattr(model.vision, "merge_and_unload"):
        model.vision = model.vision.merge_and_unload(safe_merge=True)
        model.vision.config._attn_implementation = "eager"
    tmp = output.with_suffix(".pending.onnx")
    with torch.no_grad():
        torch.onnx.export(
            model,
            samples[:1],
            tmp,
            dynamo=False,
            opset_version=17,
            input_names=["pixel_values"],
            output_names=["embedding"],
            dynamic_axes={"pixel_values": {0: "batch"}, "embedding": {0: "batch"}},
        )
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    session = ort.InferenceSession(
        str(tmp), sess_options=options, providers=["CPUExecutionProvider"]
    )
    similarities = []
    for batch in (samples[:1], samples):
        with torch.inference_mode():
            expected = model(batch)
        actual = torch.from_numpy(session.run(None, {"pixel_values": batch.numpy()})[0])
        if actual.shape != expected.shape or not bool(torch.isfinite(actual).all()):
            raise RuntimeError(
                f"Unexpected ONNX output shape or values: {actual.shape}, expected {expected.shape}"
            )
        similarities.extend(F.cosine_similarity(actual, expected).tolist())
    minimum = min(similarities)
    report = {
        "min_cosine": minimum,
        "samples": len(samples),
        "threshold": 0.9999,
        "opset": 17,
        "dynamic_batch": True,
    }
    if minimum < 0.9999:
        raise RuntimeError(f"ONNX parity failure: {report}")
    (output.parent / "onnx_parity.json").write_text(json.dumps(report, indent=2) + "\n")
    tmp.replace(output)
    return report


def save_checkpoint(
    path, step, ema, optimizer, scaler, scheduler, sampler, bank, dataset_sha
):
    temp = path.with_suffix(".pending.pt")
    torch.save(
        {
            "step": step,
            "shadow": ema.shadow,
            "trainable": {
                name: parameter.detach() for name, parameter in ema.params.items()
            },
            "optimizer": optimizer.state_dict(),
            "scaler": scaler.state_dict(),
            "scheduler": scheduler.state_dict(),
            "centroids": bank.centroids,
            "sampler_step": sampler.step,
            "sampler_rng": sampler.rng.getstate(),
            "torch_rng": torch.get_rng_state(),
            "dataset_sha": dataset_sha,
        },
        temp,
    )
    temp.replace(path)


def select_export_weights(ema, export_weights):
    if export_weights == "ema":
        # Export after copying EMA values so merge/unload cannot mutate optimizer state.
        with torch.no_grad():
            for name, parameter in ema.params.items():
                parameter.copy_(ema.shadow[name])


def train(args):
    from pytorch_metric_learning import losses, miners

    random.seed(SEED)
    np.random.seed(SEED)
    torch.manual_seed(SEED)
    torch.set_num_threads(4)
    device = torch.device(args.device)
    use_amp = device.type == "cuda"
    if use_amp and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but unavailable")
    dataset_path = args.corpus / "dataset.json"
    dataset_sha = sha256_file(dataset_path)
    data = json.loads(dataset_path.read_text())
    dataset = Crops(args.corpus, data)
    sampler = PKSampler(
        data["rows"], data["clusters"], args.classes, 2, args.backgrounds, SEED
    )
    bank = GalleryBank(args.corpus, data["enrollment"], args.embed_batch)
    model, teacher, groups = build_model(device, args.pretrained)
    ema = ParameterEMA(model, decay=args.ema_decay)
    optimizer = torch.optim.AdamW(groups, weight_decay=0.05, fused=use_amp)
    scaler = torch.amp.GradScaler(device.type, enabled=use_amp)
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda step: schedule(step, args.steps)
    )
    ms_loss = losses.MultiSimilarityLoss(alpha=2, beta=50, base=0.5)
    ms_miner = miners.MultiSimilarityMiner(epsilon=0.15)
    checkpoint = args.output / "checkpoint.pt"
    args.output.mkdir(parents=True, exist_ok=True)
    first_step = 0
    if args.resume:
        saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
        if saved["dataset_sha"] != dataset_sha:
            raise ValueError("Cannot resume from a different staged corpus")
        with torch.no_grad():
            for name, tensor in saved["trainable"].items():
                ema.params[name].copy_(tensor)
                ema.shadow[name].copy_(saved["shadow"][name])
        optimizer.load_state_dict(saved["optimizer"])
        scaler.load_state_dict(saved["scaler"])
        scheduler.load_state_dict(saved["scheduler"])
        bank.centroids = saved["centroids"].to(device)
        sampler.step = saved["sampler_step"]
        sampler.rng.setstate(saved["sampler_rng"])
        torch.set_rng_state(saved["torch_rng"])
        first_step = saved["step"]
        del saved
    loader = DataLoader(
        dataset, batch_sampler=sampler, num_workers=args.workers, pin_memory=use_amp
    )
    iterator = iter(loader)
    started = time.perf_counter()
    print(
        f"training {len(dataset)} crops, {len(data['enrollment'])} prototypes, {device}, {args.steps} steps",
        flush=True,
    )
    for step in range(first_step, args.steps):
        if bank.centroids is None or step % args.bank_refresh == 0:
            bank.refresh(model, device, momentum=args.bank_momentum)
        images, labels, prototypes, clusters = (
            tensor.to(device, non_blocking=use_amp) for tensor in next(iterator)
        )
        optimizer.zero_grad(set_to_none=True)
        products = labels >= 0
        with torch.autocast(device.type, enabled=use_amp, dtype=torch.float16):
            features, gate_logits, vectors = model.encode(images)
            selected = torch.randperm(len(images), device=device)[: len(images) // 2]
            with torch.no_grad():
                teacher_features = teacher(
                    pixel_values=images[selected]
                ).pooler_output.float()
        scores = vectors @ bank.centroids.T
        proto = prototype_margin_loss(
            scores, prototypes, margin=args.proto_margin, scale=args.proto_scale
        )
        cal = calibration_loss(scores, prototypes, products)
        pair = pair_loss(features[products], labels[products], clusters[products])
        mined = ms_miner(features[products], labels[products])
        ms = ms_loss(features[products], labels[products], mined)
        kd = (1 - F.cosine_similarity(features[selected], teacher_features)).mean()
        gate = F.binary_cross_entropy_with_logits(gate_logits, products.float())
        loss = proto + cal + 0.5 * pair + 0.5 * ms + args.kd_weight * kd + gate
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        scheduler.step()
        ema.update()
        if (step + 1) % 50 == 0 or step == first_step:
            print(
                json.dumps(
                    {
                        "step": step + 1,
                        "seconds": round(time.perf_counter() - started, 1),
                        **{
                            key: round(value.detach().item(), 4)
                            for key, value in zip(
                                ("loss", "proto", "cal", "pair", "ms", "kd", "gate"),
                                (loss, proto, cal, pair, ms, kd, gate),
                                strict=True,
                            )
                        },
                        "product_gate": round(
                            gate_logits[products].sigmoid().mean().item(), 4
                        ),
                        "background_gate": round(
                            gate_logits[~products].sigmoid().mean().item(), 4
                        ),
                    }
                ),
                flush=True,
            )
        if (step + 1) % 500 == 0 or step + 1 == args.steps:
            save_checkpoint(
                checkpoint,
                step + 1,
                ema,
                optimizer,
                scaler,
                scheduler,
                sampler,
                bank,
                dataset_sha,
            )
    del iterator, teacher, optimizer
    select_export_weights(ema, args.export_weights)
    dataset.augment = False
    indices = [
        next(i for i, row in enumerate(dataset.rows) if row["source"] == origin)
        for origin in ("reference", "photoreal", "synthetic", "texture", "fragment")
    ]
    samples = torch.from_numpy(np.stack([dataset[i][0] for i in indices]))
    print(
        json.dumps(export_onnx(model, samples, args.output / "embedder.onnx")),
        flush=True,
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=CACHE / "corpus")
    parser.add_argument("--output", type=Path, default=CACHE / "train")
    parser.add_argument(
        "--pretrained", help="Local copy of the pinned public SigLIP2 checkpoint"
    )
    parser.add_argument("--steps", type=int, default=3000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--classes", type=int, default=5)
    parser.add_argument("--backgrounds", type=int, default=3)
    parser.add_argument("--embed-batch", type=int, default=24)
    parser.add_argument("--bank-refresh", type=int, default=50)
    parser.add_argument("--bank-momentum", type=float, default=0.5)
    parser.add_argument("--proto-margin", type=float, default=0.15)
    parser.add_argument("--proto-scale", type=float, default=24.0)
    parser.add_argument("--kd-weight", type=float, default=0.10)
    parser.add_argument("--ema-decay", type=float, default=0.99)
    parser.add_argument("--export-weights", choices=("live", "ema"), default="live")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    args = parser.parse_args(argv)
    if not args.output.resolve().is_relative_to(
        CACHE
    ) or not args.corpus.resolve().is_relative_to(CACHE):
        parser.error(f"training paths must be under {CACHE}")
    if (
        min(
            args.steps,
            args.classes,
            args.backgrounds,
            args.embed_batch,
            args.bank_refresh,
        )
        < 1
        or args.workers < 0
    ):
        parser.error(
            "steps, refresh interval, and batch sizes must be positive, and workers cannot be negative"
        )
    if not 0.0 <= args.bank_momentum <= 1.0 or not 0.0 <= args.ema_decay <= 1.0:
        parser.error("bank-momentum and ema-decay must be in [0, 1]")
    if args.proto_margin < 0.0 or args.proto_scale <= 0.0 or args.kd_weight < 0.0:
        parser.error("proto-margin and kd-weight must be >= 0, and proto-scale must be > 0")
    return args


def main():
    train(parse_args())


if __name__ == "__main__":
    main()
