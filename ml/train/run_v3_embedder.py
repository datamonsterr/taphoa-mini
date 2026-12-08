#!/usr/bin/env python3
"""Issue #496 Track 2 — Embedder V3 Photorealistic Domain-Bridge Training (Colab GPU -> HF).

Trains & archives two high-accuracy SigLIP2 architectures (in separate <=12-min Colab runs):
  - E10_v3_siglip2_b16_224_photoreal:
      google/siglip2-base-patch16-224 (768-d, drop-in `embed.rs` contract)
      + DoRA/LoRA (r=24, alpha=48) + unfrozen MAP head + last-2 vision blocks (lr=3e-5)
  - E11_v3_siglip2_b16_384_photoreal:
      google/siglip2-base-patch16-384 (768-d, 576 spatial tokens = 2.94x resolution)
      + DoRA/LoRA (r=16, alpha=32) + unfrozen MAP head + last-2 vision blocks (lr=2e-5)

Photorealistic Domain-Bridge Recipe:
  - Mix V2 clean crops + 30-family Banana photorealistic crops (strictly seen SKUs only, upsampled x3)
  - Asymmetric detector box-jitter padding (0.02..0.18)
  - 3D perspective/homography warp (45-75 deg oblique simulation), NO horizontal flip
  - Directional shadow gradients + specular glare + motion/Gaussian blur + ISO noise + JPEG q=60-90
  - EMA (decay=0.995) + Cosine LR w/ warmup
  - Label-smoothed Balanced Sub-Center ArcFace (K=3, m=20 deg, s=32, ls=0.05) + 0.5*MultiSimilarityLoss
  - Brand-Family PK hard-negative mining
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from peft import LoraConfig, get_peft_model
from PIL import Image, ImageFilter, ImageOps
from pytorch_metric_learning import losses as pml_losses
from pytorch_metric_learning import miners as pml_miners
from torch.utils.data import DataLoader, Dataset
from torchvision import transforms as T
from transformers import AutoModel

TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRAIN_DIR.parents[1]
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import (  # noqa: E402
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    evaluate_a1_retrieval,
    letterbox_pil,
    load_cropped_image,
    set_seed,
)
from prepare_v3_photoreal_data import prepare_v3_photoreal_data  # noqa: E402
from run_embedder_experiments import (  # noqa: E402
    BrandFamilyPKSampler,
    Siglip2VisionWrapper,
    make_embed_fn,
)
from run_v2_embedder import (  # noqa: E402
    RandomDownscaleUpscale,
    _strip_private,
    ensure_v2_embedder_dataset,
    export_embedder_onnx_and_verify,
)

DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class LabelSmoothedSubCenterArcFaceLoss(nn.Module):
    """Mean-reduced Sub-Center ArcFace with label smoothing for domain-bridge robustness."""

    def __init__(
        self,
        num_classes: int,
        embedding_size: int,
        sub_centers: int = 3,
        margin_deg: float = 20.0,
        scale: float = 32.0,
        label_smoothing: float = 0.05,
    ) -> None:
        super().__init__()
        self.num_classes = num_classes
        self.embedding_size = embedding_size
        self.sub_centers = sub_centers
        self.scale = float(scale)
        self.label_smoothing = float(label_smoothing)
        self.margin_rad = math.radians(margin_deg)
        self.cos_m = math.cos(self.margin_rad)
        self.sin_m = math.sin(self.margin_rad)
        self.th = math.cos(math.pi - self.margin_rad)
        self.mm = math.sin(math.pi - self.margin_rad) * self.margin_rad
        self.weight = nn.Parameter(torch.empty(num_classes * sub_centers, embedding_size))
        nn.init.xavier_uniform_(self.weight)

    def forward(self, embeddings: torch.Tensor, labels: torch.Tensor) -> torch.Tensor:
        emb = F.normalize(embeddings.float(), p=2, dim=-1)
        w = F.normalize(self.weight.float(), p=2, dim=-1)
        cosine_all = F.linear(emb, w)
        cosine = cosine_all.view(-1, self.num_classes, self.sub_centers).max(dim=2).values
        sine = torch.sqrt((1.0 - cosine.pow(2)).clamp(min=1e-7))
        phi = cosine * self.cos_m - sine * self.sin_m
        phi = torch.where(cosine > self.th, phi, cosine - self.mm)
        one_hot = F.one_hot(labels, num_classes=self.num_classes).float()
        logits = (one_hot * phi + (1.0 - one_hot) * cosine) * self.scale
        return F.cross_entropy(logits, labels, reduction="mean", label_smoothing=self.label_smoothing)


class ModelEMA:
    """Exponential Moving Average over trainable model parameters."""

    def __init__(self, model: nn.Module, decay: float = 0.995) -> None:
        self.decay = decay
        self.shadow: dict[str, torch.Tensor] = {}
        self.backup: dict[str, torch.Tensor] = {}
        for name, param in model.named_parameters():
            if param.requires_grad:
                self.shadow[name] = param.detach().clone().float().cpu()

    @torch.no_grad()
    def update(self, model: nn.Module) -> None:
        d = self.decay
        for name, param in model.named_parameters():
            if name in self.shadow:
                self.shadow[name].mul_(d).add_(param.detach().float().cpu(), alpha=(1.0 - d))

    @contextlib.contextmanager
    def apply_shadow(self, model: nn.Module):
        self.backup = {}
        for name, param in model.named_parameters():
            if name in self.shadow:
                self.backup[name] = param.detach().clone()
                param.data.copy_(self.shadow[name].to(device=param.device, dtype=param.dtype))
        try:
            yield
        finally:
            for name, param in model.named_parameters():
                if name in self.backup:
                    param.data.copy_(self.backup[name])
            self.backup = {}

    @torch.no_grad()
    def copy_to(self, model: nn.Module) -> None:
        for name, param in model.named_parameters():
            if name in self.shadow:
                param.data.copy_(self.shadow[name].to(device=param.device, dtype=param.dtype))


class RandomBoxJitterPad:
    """Simulate detector box-jitter padding (0.02..0.18) and tight cropping."""

    def __init__(self, p: float = 0.65, bg_rgb: tuple[int, int, int] = (128, 128, 128)) -> None:
        self.p = p
        self.bg_rgb = bg_rgb

    def __call__(self, img: Image.Image) -> Image.Image:
        if random.random() >= self.p:
            return img
        w, h = img.size
        if w < 16 or h < 16:
            return img
        if random.random() < 0.55:
            # Asymmetric outward padding simulating loose detector box + background bleed
            pl = int(w * random.uniform(0.01, 0.12))
            pr = int(w * random.uniform(0.01, 0.12))
            pt = int(h * random.uniform(0.01, 0.12))
            pb = int(h * random.uniform(0.01, 0.12))
            fill = tuple(int(max(0, min(255, c + random.randint(-35, 35)))) for c in self.bg_rgb)
            return ImageOps.expand(img, border=(pl, pt, pr, pb), fill=fill)
        # Tight asymmetric trim simulating clipped detector box
        cl = int(w * random.uniform(0.0, 0.08))
        cr = w - int(w * random.uniform(0.0, 0.08))
        ct = int(h * random.uniform(0.0, 0.08))
        cb = h - int(h * random.uniform(0.0, 0.08))
        if cr - cl < 12 or cb - ct < 12:
            return img
        return img.crop((cl, ct, cr, cb))


class RandomGlareAndShadow:
    """Simulate shop fluorescent specular glare and directional cast shadows."""

    def __init__(self, p: float = 0.55) -> None:
        self.p = p

    def __call__(self, img: Image.Image) -> Image.Image:
        if random.random() >= self.p:
            return img
        arr = np.asarray(img, dtype=np.float32)
        h, w, _ = arr.shape
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)

        # Directional illumination/shadow gradient
        angle = random.uniform(0.0, 2.0 * math.pi)
        proj = ((xx / max(1, w - 1)) - 0.5) * math.cos(angle) + ((yy / max(1, h - 1)) - 0.5) * math.sin(angle)
        strength = random.uniform(0.18, 0.42)
        grad = 1.0 + strength * proj
        arr = arr * grad[:, :, None]

        # Optional soft elliptical specular glare highlight
        if random.random() < 0.60:
            gx = random.uniform(0.15, 0.85) * w
            gy = random.uniform(0.15, 0.85) * h
            sx = random.uniform(0.12, 0.35) * w
            sy = random.uniform(0.08, 0.28) * h
            glare = np.exp(-0.5 * (((xx - gx) / max(1.0, sx)) ** 2 + ((yy - gy) / max(1.0, sy)) ** 2))
            amp = random.uniform(35.0, 95.0)
            arr = arr + amp * glare[:, :, None]

        return Image.fromarray(np.clip(arr, 0.0, 255.0).astype(np.uint8))


class RandomPhoneDegradation:
    """Apply motion/Gaussian blur, ISO sensor noise, and JPEG q=60..90 artifacts."""

    def __init__(self, p_blur: float = 0.25, p_noise: float = 0.30, p_jpeg: float = 0.25) -> None:
        self.p_blur = p_blur
        self.p_noise = p_noise
        self.p_jpeg = p_jpeg

    def __call__(self, img: Image.Image) -> Image.Image:
        if random.random() < self.p_blur:
            img = img.filter(ImageFilter.GaussianBlur(radius=random.uniform(0.3, 1.3)))
        if random.random() < self.p_noise:
            arr = np.asarray(img, dtype=np.float32)
            sigma = random.uniform(3.0, 11.0)
            noise = np.random.normal(0.0, sigma, size=arr.shape).astype(np.float32)
            img = Image.fromarray(np.clip(arr + noise, 0.0, 255.0).astype(np.uint8))
        if random.random() < self.p_jpeg:
            q = random.randint(60, 90)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=q)
            buf.seek(0)
            img = Image.open(buf).convert("RGB")
        return img


class V3PhotorealBridgeDataset(Dataset):
    """Domain-bridge dataset mixing V2 clean crops + V3 Banana photorealistic crops (NO hflip!)."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        sku_to_label: dict[str, int],
        side: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        letterbox: bool = True,
    ) -> None:
        self.rows = rows
        self.sku_to_label = sku_to_label
        self.side = side
        self.mean = mean
        self.std = std
        self.letterbox = letterbox
        self.bg_rgb = tuple(int(min(255, max(0, round(m * 255.0)))) for m in mean)

        self.box_jitter = RandomBoxJitterPad(p=0.65, bg_rgb=self.bg_rgb)
        self.glare_shadow = RandomGlareAndShadow(p=0.55)
        self.phone_deg = RandomPhoneDegradation(p_blur=0.25, p_noise=0.30, p_jpeg=0.25)
        self.pil_aug = T.Compose([
            T.RandomResizedCrop(side, scale=(0.80, 1.0), ratio=(0.88, 1.15)),
            T.RandomPerspective(distortion_scale=0.32, p=0.60, fill=self.bg_rgb),
            RandomDownscaleUpscale(p=0.35, min_side=max(64, side // 4), max_side=max(112, side // 2)),
            T.RandomAffine(degrees=18, translate=(0.05, 0.05), scale=(0.88, 1.06), fill=self.bg_rgb),
            T.RandomApply([T.ColorJitter(brightness=0.25, contrast=0.25, saturation=0.24, hue=0.05)], p=0.80),
        ])
        self.tensor_erasing = T.RandomErasing(p=0.25, scale=(0.03, 0.18), ratio=(0.3, 3.3), value=0.0)

    def __len__(self) -> int:
        return len(self.rows)

    def _to_tensor(self, img: Image.Image) -> torch.Tensor:
        arr = np.asarray(img, dtype=np.float32) / 255.0
        mean_arr = np.asarray(self.mean, dtype=np.float32).reshape(1, 1, 3)
        std_arr = np.asarray(self.std, dtype=np.float32).reshape(1, 1, 3)
        arr = (arr - mean_arr) / std_arr
        return torch.from_numpy(np.transpose(arr, (2, 0, 1)).copy())

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, int]:
        row = self.rows[idx]
        img = Image.open(row["_abs_path"]).convert("RGB")
        img = self.box_jitter(img)
        if self.letterbox:
            img = letterbox_pil(img, self.side, bg_rgb=self.bg_rgb)
        else:
            img = img.resize((self.side, self.side), Image.Resampling.BICUBIC)
        img = self.pil_aug(img)
        img = self.glare_shadow(img)
        img = self.phone_deg(img)
        tensor = self.tensor_erasing(self._to_tensor(img))
        return tensor, self.sku_to_label[row["sku_id"]]


def load_v3_train_rows(
    emb_dir: Path,
    photoreal_dir: Path,
    banana_upsample: int = 3,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Combine V2 train_manifest + strictly seen-SKU Banana train crops (upsampled)."""
    v2_rows = [
        json.loads(line)
        for line in (emb_dir / "train_manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for r in v2_rows:
        r["_abs_path"] = str((emb_dir / r["rel_path"]).resolve())

    banana_all = [
        json.loads(line)
        for line in (photoreal_dir / "photoreal_train_manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # Strictly exclude the 15 Open-Set SKUs so A1 Open-Set & Unknown AUROC remain 100% zero-shot
    banana_seen = [r for r in banana_all if r.get("is_seen_sku", False)]
    for r in banana_seen:
        r["_abs_path"] = str((photoreal_dir / r["rel_path"]).resolve())

    combined = list(v2_rows)
    for _ in range(max(1, banana_upsample)):
        for r in banana_seen:
            combined.append(dict(r))

    stats = {
        "v2_rows": len(v2_rows),
        "banana_seen_unique_crops": len(banana_seen),
        "banana_openset_excluded": len(banana_all) - len(banana_seen),
        "banana_upsample": banana_upsample,
        "banana_upsampled_rows": len(banana_seen) * max(1, banana_upsample),
        "total_train_rows": len(combined),
    }
    print(f"[v3-emb] Combined train rows: {stats}")
    return combined, stats


def build_siglip2_v3_model(
    model_name: str,
    lora_r: int,
    lora_alpha: int,
    unfreeze_last2: bool,
    lora_lr: float,
    head_lr: float,
    block_lr: float,
    device: torch.device,
    *,
    gradient_checkpointing: bool = False,
) -> tuple[Siglip2VisionWrapper, list[dict[str, Any]], bool]:
    """Build SigLIP2 + DoRA/LoRA + unfrozen MAP head + lightly tuned last-2 vision blocks."""
    full_siglip = AutoModel.from_pretrained(model_name)
    vision = full_siglip.vision_model
    if gradient_checkpointing:
        # Non-reentrant checkpointing also backpropagates through frozen patch embeddings.
        checkpoint_kwargs = {"use_reentrant": False}
        if hasattr(full_siglip, "activation_checkpointing_enable"):
            full_siglip.activation_checkpointing_enable(activation_checkpointing_kwargs=checkpoint_kwargs)
        else:
            full_siglip.gradient_checkpointing_enable(gradient_checkpointing_kwargs=checkpoint_kwargs)
    used_dora = True
    try:
        lora_cfg = LoraConfig(
            r=lora_r,
            lora_alpha=lora_alpha,
            lora_dropout=0.05,
            use_dora=True,
            target_modules=["q_proj", "k_proj", "v_proj", "out_proj"],
            modules_to_save=["head"],
            bias="none",
        )
        peft_vision = get_peft_model(vision, lora_cfg)
    except Exception as exc:
        print(f"[v3-emb] DoRA unavailable ({exc}), falling back to LoRA r={lora_r}")
        used_dora = False
        lora_cfg = LoraConfig(
            r=lora_r,
            lora_alpha=lora_alpha,
            lora_dropout=0.05,
            target_modules=["q_proj", "k_proj", "v_proj", "out_proj"],
            modules_to_save=["head"],
            bias="none",
        )
        peft_vision = get_peft_model(vision, lora_cfg)

    if unfreeze_last2:
        depth = vision.config.num_hidden_layers
        last_layers = tuple(f"encoder.layers.{layer}." for layer in range(max(0, depth - 2), depth))
        for n, p in peft_vision.named_parameters():
            # Lightly adapt MLP & LayerNorms in last 2 blocks (avoid double-tuning LoRA q/k/v/out weights)
            if (
                (any(layer in n for layer in last_layers) or "post_layernorm." in n)
                and "lora_" not in n
                and not any(k in n for k in ("q_proj.base_layer", "k_proj.base_layer", "v_proj.base_layer", "out_proj.base_layer"))
            ):
                p.requires_grad = True

    wrapper = Siglip2VisionWrapper(peft_vision).to(device)

    lora_params, head_params, block_params = [], [], []
    for n, p in peft_vision.named_parameters():
        if not p.requires_grad:
            continue
        if "head" in n:
            head_params.append(p)
        elif "lora_" in n:
            lora_params.append(p)
        else:
            block_params.append(p)

    param_groups = [
        {"params": lora_params, "lr": lora_lr},
        {"params": head_params, "lr": head_lr},
    ]
    if block_params:
        param_groups.append({"params": block_params, "lr": block_lr})

    trainable_count = sum(p.numel() for p in peft_vision.parameters() if p.requires_grad)
    total_count = sum(p.numel() for p in peft_vision.parameters())
    print(
        f"[v3-emb] {model_name} | DoRA={used_dora} r={lora_r} alpha={lora_alpha} | "
        f"trainable={trainable_count:,}/{total_count:,} "
        f"(lora={len(lora_params)}, head={len(head_params)}, last2={len(block_params)})"
    )
    return wrapper, param_groups, used_dora


def train_v3_embedder_run(
    run_id: str,
    model_name: str,
    side: int,
    lora_r: int,
    lora_alpha: int,
    unfreeze_last2: bool,
    lora_lr: float,
    head_lr: float,
    block_lr: float,
    epochs: int,
    batches_per_epoch: int,
    train_rows: list[dict[str, Any]],
    sku_to_label: dict[str, int],
    a1_seen_dir: Path,
    a1_openset_dir: Path,
    sample_crops: list[Image.Image],
    work_dir: Path,
    model_repo: str,
    ema_decay: float = 0.995,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    t0 = time.time()

    wrapper, param_groups, used_dora = build_siglip2_v3_model(
        model_name=model_name,
        lora_r=lora_r,
        lora_alpha=lora_alpha,
        unfreeze_last2=unfreeze_last2,
        lora_lr=lora_lr,
        head_lr=head_lr,
        block_lr=block_lr,
        device=device,
    )
    ema = ModelEMA(wrapper, decay=ema_decay)

    num_classes = len(sku_to_label)
    arcface_loss = LabelSmoothedSubCenterArcFaceLoss(
        num_classes=num_classes,
        embedding_size=768,
        sub_centers=3,
        margin_deg=20.0,
        scale=32.0,
        label_smoothing=0.05,
    ).to(device)
    ms_loss = pml_losses.MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5).to(device)
    ms_miner = pml_miners.MultiSimilarityMiner(epsilon=0.15)

    all_param_groups = list(param_groups) + [{"params": arcface_loss.parameters(), "lr": 1e-3}]
    optimizer = torch.optim.AdamW(all_param_groups, weight_decay=1e-2)
    total_steps = epochs * batches_per_epoch
    warmup_steps = max(1, int(0.10 * total_steps))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        progress = (step - warmup_steps) / max(1, total_steps - warmup_steps)
        return 0.05 + 0.95 * 0.5 * (1.0 + math.cos(math.pi * progress))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)

    # VRAM-safe PK sizing: 384px uses ~2.9x tokens; use P=12, K=4 if GPU < 20GB
    vram_gb = (torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)) if device.type == "cuda" else 0.0
    p_classes = 12 if (side >= 384 and vram_gb < 20.0) else 16
    k_instances = 4

    ds = V3PhotorealBridgeDataset(
        rows=train_rows,
        sku_to_label=sku_to_label,
        side=side,
        mean=SIGLIP2_MEAN,
        std=SIGLIP2_STD,
        letterbox=True,
    )
    sampler = BrandFamilyPKSampler(
        train_rows, p_classes=p_classes, k_instances=k_instances, batches_per_epoch=batches_per_epoch, seed=seed
    )
    loader = DataLoader(
        ds,
        batch_sampler=sampler,
        num_workers=2,
        pin_memory=(device.type == "cuda"),
        persistent_workers=True,
        prefetch_factor=3,
    )

    amp_dtype = torch.bfloat16 if (device.type == "cuda" and torch.cuda.get_device_capability(0)[0] >= 8) else torch.float16
    use_scaler = device.type == "cuda" and amp_dtype == torch.float16
    scaler = torch.amp.GradScaler("cuda", enabled=use_scaler)

    best_score = -1.0
    best_epoch = 0
    best_eval: dict[str, Any] | None = None
    best_ema_shadow: dict[str, torch.Tensor] | None = None
    history: list[dict[str, Any]] = []
    eval_epochs = {max(1, epochs // 2), epochs}

    for epoch in range(1, epochs + 1):
        wrapper.train()
        arcface_loss.train()
        running_total = running_arc = running_ms = 0.0

        for imgs, labels in loader:
            imgs = imgs.to(device, non_blocking=True)
            labels = labels.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)

            with torch.amp.autocast("cuda", dtype=amp_dtype, enabled=device.type == "cuda"):
                emb = wrapper(imgs)
                emb_norm = F.normalize(emb.float(), p=2, dim=-1)
                l_arc = arcface_loss(emb_norm, labels)
                mined = ms_miner(emb_norm, labels)
                l_ms = ms_loss(emb_norm, labels, mined)
                loss = l_arc + 0.5 * l_ms

            if use_scaler:
                scaler.scale(loss).backward()
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(wrapper.parameters(), 1.0)
                scaler.step(optimizer)
                scaler.update()
            else:
                loss.backward()
                torch.nn.utils.clip_grad_norm_(wrapper.parameters(), 1.0)
                optimizer.step()

            scheduler.step()
            ema.update(wrapper)
            running_total += float(loss.item())
            running_arc += float(l_arc.item())
            running_ms += float(l_ms.item())

        n_b = max(1, len(loader))
        if epoch in eval_epochs:
            with ema.apply_shadow(wrapper):
                ev = evaluate_a1_retrieval(
                    make_embed_fn(wrapper, side, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
                    a1_seen_dir,
                    a1_openset_dir,
                    use_7view_gallery=True,
                )
            seen_t1 = ev["seen"]["top1"]
            la_t1 = ev["seen"]["lookalike_top1"] or seen_t1
            os_t1 = ev["openset"]["top1"]
            score = 0.45 * seen_t1 + 0.35 * la_t1 + 0.20 * os_t1
            rec = {
                "epoch": epoch,
                "train_loss": round(running_total / n_b, 4),
                "arcface_loss": round(running_arc / n_b, 4),
                "ms_loss": round(running_ms / n_b, 4),
                "seen_top1": seen_t1,
                "lookalike_top1": la_t1,
                "openset_top1": os_t1,
                "unknown_auroc": ev["openset"].get("unknown_auroc"),
                "selection_score": round(score, 4),
            }
            history.append(rec)
            print(
                f"  [{run_id}] Ep {epoch:02d}/{epochs} loss={rec['train_loss']:.3f} "
                f"(arc={rec['arcface_loss']:.3f}, ms={rec['ms_loss']:.3f}) | "
                f"Seen@1={seen_t1:.4f} LA@1={la_t1:.4f} OS@1={os_t1:.4f} AUROC={rec['unknown_auroc']}"
            )
            if score > best_score:
                best_score = score
                best_epoch = epoch
                best_eval = _strip_private(ev)
                best_ema_shadow = {k: v.clone() for k, v in ema.shadow.items()}
            if ev["seen"]["top_confused_pairs"]:
                top_pairs = [(p["gt_sku"], p["pred_sku"]) for p in ev["seen"]["top_confused_pairs"][:15]]
                sampler.update_confused_pairs(top_pairs)

    if best_ema_shadow is not None:
        ema.shadow = best_ema_shadow
    ema.copy_to(wrapper)

    run_export_dir = work_dir / "exports" / run_id
    run_export_dir.mkdir(parents=True, exist_ok=True)
    wrapper.vision_model.save_pretrained(str(run_export_dir / "peft_adapter"))
    merged_vision = wrapper.vision_model.merge_and_unload()
    merged_wrapper = Siglip2VisionWrapper(merged_vision).to(device).eval()

    final_eval = best_eval if best_eval is not None else _strip_private(
        evaluate_a1_retrieval(
            make_embed_fn(merged_wrapper, side, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
            a1_seen_dir,
            a1_openset_dir,
            use_7view_gallery=True,
        )
    )
    train_sec = round(time.time() - t0, 1)
    torch.save(merged_wrapper.state_dict(), run_export_dir / "model_merged.pt")

    parity = export_embedder_onnx_and_verify(
        merged_wrapper,
        run_export_dir / f"{run_id}.onnx",
        sample_crops,
        side=side,
        mean=SIGLIP2_MEAN,
        std=SIGLIP2_STD,
        letterbox=True,
        expected_dim=768,
        quantize_int8=False,
    )

    payload = {
        "run_id": run_id,
        "architecture": model_name,
        "adapter": f"{'DoRA' if used_dora else 'LoRA'}(r={lora_r},alpha={lora_alpha})",
        "train_seconds": train_sec,
        "config": {
            "backbone": model_name,
            "side": side,
            "use_dora": used_dora,
            "lora_r": lora_r,
            "lora_alpha": lora_alpha,
            "unfreeze_last2": unfreeze_last2,
            "lora_lr": lora_lr,
            "head_lr": head_lr,
            "block_lr": block_lr,
            "ema_decay": ema_decay,
            "epochs": epochs,
            "batches_per_epoch": batches_per_epoch,
            "p_classes": p_classes,
            "k_instances": k_instances,
            "loss": "LabelSmoothed(0.05) BalancedSubCenterArcFace(m=20,s=32,K=3) + 0.5*MSLoss(eps=0.15)",
            "photoreal_domain_bridge_aug": True,
        },
        "metrics": {
            "seen_top1": final_eval["seen"]["top1"],
            "seen_top5": final_eval["seen"]["top5"],
            "seen_map5": final_eval["seen"]["map5"],
            "lookalike_top1": final_eval["seen"]["lookalike_top1"],
            "openset_top1": final_eval["openset"]["top1"],
            "unknown_auroc": final_eval["openset"].get("unknown_auroc"),
            "cpu_4t_mean_ms": parity["cpu_4t_mean_ms"],
        },
        "eval": final_eval,
        "history": history,
        "onnx_parity": parity,
    }
    (run_export_dir / "metrics.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    (run_export_dir / "config.json").write_text(json.dumps(payload["config"], indent=2) + "\n", encoding="utf-8")

    checksums = {}
    for p in sorted(run_export_dir.rglob("*")):
        if p.is_file() and p.name != "sha256.json":
            checksums[p.relative_to(run_export_dir).as_posix()] = {
                "sha256": sha256_file(p),
                "size_bytes": p.stat().st_size,
            }
    (run_export_dir / "sha256.json").write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")

    print(
        f"[{run_id}] Done in {train_sec}s | Seen@1={final_eval['seen']['top1']:.4f} "
        f"LA@1={final_eval['seen']['lookalike_top1']:.4f} OS@1={final_eval['openset']['top1']:.4f} "
        f"AUROC={final_eval['openset'].get('unknown_auroc')} | ORT={parity['cpu_4t_mean_ms']}ms "
        f"min_cos={parity['min_cosine_sim']} passed={parity['parity_gate_passed']}"
    )

    if not skip_upload:
        cmd = [
            sys.executable,
            str(REPO_ROOT / "ml/scripts/upload_to_hf.py"),
            "--upload-checkpoint",
            str(run_export_dir),
            "--run-id",
            run_id,
            "--track",
            "embedder",
            "--wave",
            "V3",
            "--architecture",
            model_name,
            "--notes",
            f"V3 Photorealistic Domain-Bridge: {model_name} + {'DoRA' if used_dora else 'LoRA'}(r={lora_r}) + EMA + last2",
            "--model-repo",
            model_repo,
        ]
        subprocess.run(cmd, check=True)
    else:
        print(f"[v3-emb] --skip-upload set; kept {run_id} locally in {run_export_dir}")

    return payload


def run_v3_embedders(
    dataset_root: Path,
    photoreal_dir: Path,
    work_dir: Path,
    out_metrics: Path,
    model_repo: str = MODEL_REPO,
    dataset_repo: str = DATASET_REPO,
    selected_runs: list[str] | None = None,
    banana_upsample: int = 3,
    e10_epochs: int = 8,
    e10_batches: int = 75,
    e11_epochs: int = 8,
    e11_batches: int = 65,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    emb_dir = ensure_v2_embedder_dataset(dataset_root, dataset_repo)
    if not (photoreal_dir / "photoreal_train_manifest.jsonl").exists():
        prepare_v3_photoreal_data(
            work_root=dataset_root,
            out_dir=photoreal_dir,
            dataset_repo=dataset_repo,
            model_repo=model_repo,
            seed=seed,
            skip_upload=skip_upload,
        )

    work_dir.mkdir(parents=True, exist_ok=True)
    a1_seen_dir = emb_dir / "a1_seen"
    a1_openset_dir = emb_dir / "a1_openset"
    train_rows, data_stats = load_v3_train_rows(emb_dir, photoreal_dir, banana_upsample=banana_upsample)
    unique_skus = sorted({r["sku_id"] for r in train_rows})
    sku_to_label = {s: i for i, s in enumerate(unique_skus)}

    seen_manifest = json.loads((a1_seen_dir / "manifest.json").read_text(encoding="utf-8"))
    sample_crops = [load_cropped_image(a1_seen_dir, q) for q in seen_manifest["queries"][:10]]

    results: dict[str, Any] = {
        "schema_version": 3,
        "wave": "V3",
        "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "train_data_stats": data_stats,
        "runs": {},
    }
    if out_metrics.exists():
        try:
            prev = json.loads(out_metrics.read_text(encoding="utf-8"))
            results["runs"].update(prev.get("runs", {}))
        except Exception:
            pass
    from huggingface_hub import hf_hub_download
    for existing_id in ("E10_v3_siglip2_b16_224_photoreal", "E11_v3_siglip2_b16_384_photoreal"):
        if existing_id not in results["runs"] and (not selected_runs or existing_id not in selected_runs):
            try:
                p_ex = Path(hf_hub_download(repo_id=model_repo, filename=f"experiments/{existing_id}/metrics.json", repo_type="model"))
                results["runs"][existing_id] = json.loads(p_ex.read_text(encoding="utf-8"))
            except Exception:
                pass

    def _save() -> None:
        out_metrics.parent.mkdir(parents=True, exist_ok=True)
        out_metrics.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    specs = [
        {
            "run_id": "E10_v3_siglip2_b16_224_photoreal",
            "model_name": "google/siglip2-base-patch16-224",
            "side": 224,
            "lora_r": 24,
            "lora_alpha": 48,
            "unfreeze_last2": True,
            "lora_lr": 1.5e-4,
            "head_lr": 1e-4,
            "block_lr": 3e-5,
            "epochs": e10_epochs,
            "batches_per_epoch": e10_batches,
        },
        {
            "run_id": "E11_v3_siglip2_b16_384_photoreal",
            "model_name": "google/siglip2-base-patch16-384",
            "side": 384,
            "lora_r": 16,
            "lora_alpha": 32,
            "unfreeze_last2": True,
            "lora_lr": 1.5e-4,
            "head_lr": 1e-4,
            "block_lr": 2e-5,
            "epochs": e11_epochs,
            "batches_per_epoch": e11_batches,
        },
    ]

    for sp in specs:
        rid = sp["run_id"]
        if selected_runs and rid not in selected_runs:
            continue
        print(f"\n=== [{rid}] Starting training ===")
        payload = train_v3_embedder_run(
            run_id=rid,
            model_name=sp["model_name"],
            side=sp["side"],
            lora_r=sp["lora_r"],
            lora_alpha=sp["lora_alpha"],
            unfreeze_last2=sp["unfreeze_last2"],
            lora_lr=sp["lora_lr"],
            head_lr=sp["head_lr"],
            block_lr=sp["block_lr"],
            epochs=sp["epochs"],
            batches_per_epoch=sp["batches_per_epoch"],
            train_rows=train_rows,
            sku_to_label=sku_to_label,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            sample_crops=sample_crops,
            work_dir=work_dir,
            model_repo=model_repo,
            skip_upload=skip_upload,
            seed=seed,
        )
        results["runs"][rid] = payload
        _save()
        if not skip_upload and out_metrics.exists():
            from huggingface_hub import HfApi
            HfApi().upload_file(
                path_or_fileobj=str(out_metrics),
                path_in_repo="experiments/v3_embedder/v3_embedder_metrics.json",
                repo_id=model_repo,
                repo_type="model",
                commit_message=f"Update V3 embedder metrics after {rid} (#496)",
            )
        torch.cuda.empty_cache()

    return results


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run V3 Embedder Training on Colab GPU (#496).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_dataset_v3"))
    p.add_argument("--photoreal-dir", type=Path, default=Path("/content/taphoa_v3_photoreal"))
    p.add_argument("--work-dir", type=Path, default=Path("/content/taphoa_v3_emb"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v3_emb/v3_embedder_metrics.json"))
    p.add_argument("--model-repo", type=str, default=MODEL_REPO)
    p.add_argument("--dataset-repo", type=str, default=DATASET_REPO)
    p.add_argument("--runs", nargs="*", default=[])
    p.add_argument("--banana-upsample", type=int, default=3)
    p.add_argument("--e10-epochs", type=int, default=8)
    p.add_argument("--e10-batches", type=int, default=75)
    p.add_argument("--e11-epochs", type=int, default=8)
    p.add_argument("--e11-batches", type=int, default=65)
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_v3_embedders(
        dataset_root=args.dataset_root,
        photoreal_dir=args.photoreal_dir,
        work_dir=args.work_dir,
        out_metrics=args.out_metrics,
        model_repo=args.model_repo,
        dataset_repo=args.dataset_repo,
        selected_runs=args.runs,
        banana_upsample=args.banana_upsample,
        e10_epochs=args.e10_epochs,
        e10_batches=args.e10_batches,
        e11_epochs=args.e11_epochs,
        e11_batches=args.e11_batches,
        skip_upload=args.skip_upload,
        seed=args.seed,
    )
