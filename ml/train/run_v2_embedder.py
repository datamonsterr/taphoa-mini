#!/usr/bin/env python3
"""Wave 4B (#490) V2 Embedder Training, Loss Fix, New Architectures & Knowledge Distillation.

Trains & archives all 4 V2 embedders directly to HuggingFace (`datamonsterr/taphoa-vn-recognition-models`):
  - E7_v2_siglip2_dora_balanced: V2 Teacher — SigLIP2-B/16 + DoRA/LoRA + unfrozen MAP head + balanced ArcFace + 0.5*MSLoss
  - E6_v2_convnext_tiny_gem:     Fast CPU CNN — timm convnext_tiny.fb_in22k_ft_in1k + GeM(p=3) + 768-d head + FP32/INT8 ONNX
  - E8_v2_fast_vit_small:        Fast ViT Challenger — timm vit_small_patch16_224 + balanced ArcFace + MSLoss
  - E9_v2_distilled_student:     Knowledge Distillation — E7 SigLIP2-B/16 teacher -> ConvNeXt-Tiny+GeM student + FP32/INT8 ONNX
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
import timm
import torch
import torch.nn as nn
import torch.nn.functional as F
from huggingface_hub import hf_hub_download
from peft import LoraConfig, get_peft_model
from PIL import Image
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
    IMAGENET_MEAN,
    IMAGENET_STD,
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    evaluate_a1_retrieval,
    letterbox_pil,
    load_cropped_image,
    preprocess_pil_to_nchw,
    set_seed,
    verify_embedder_onnx,
)
from run_embedder_experiments import (  # noqa: E402
    BrandFamilyPKSampler,
    Siglip2VisionWrapper,
    make_embed_fn,
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_v2_embedder_dataset(
    dataset_root: Path,
    dataset_repo: str = "datamonsterr/taphoa-vn-100sku-dataset",
) -> Path:
    emb_dir = dataset_root / "embedder"
    if (emb_dir / "train_manifest.jsonl").exists():
        print(f"[v2-emb] Using existing V2 embedder dataset at {emb_dir}")
        return emb_dir
    dataset_root.mkdir(parents=True, exist_ok=True)
    print(f"[v2-emb] Downloading v2/embedder_v2.tar.gz from {dataset_repo}...")
    t0 = time.time()
    tar_path = hf_hub_download(
        repo_id=dataset_repo,
        filename="v2/embedder_v2.tar.gz",
        repo_type="dataset",
    )
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(dataset_root)
    print(f"[v2-emb] Unpacked embedder_v2 in {time.time() - t0:.1f}s -> {emb_dir}")
    return emb_dir


class BalancedSubCenterArcFaceLoss(nn.Module):
    """Exact mean-reduced Sub-Center ArcFace loss (fixes V1 ~580 PML scale bug).

    Computes standard mean CrossEntropy over cosine logits with angular margin `margin_deg`
    and logit scale `scale`, returning O(1..12) loss properly balanced with MultiSimilarityLoss.
    """

    def __init__(
        self,
        num_classes: int,
        embedding_size: int,
        sub_centers: int = 3,
        margin_deg: float = 20.0,
        scale: float = 32.0,
    ) -> None:
        super().__init__()
        self.num_classes = num_classes
        self.embedding_size = embedding_size
        self.sub_centers = sub_centers
        self.scale = float(scale)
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
        # [B, C * K] -> [B, C, K] -> max over K sub-centers -> [B, C]
        cosine_all = F.linear(emb, w)
        cosine = cosine_all.view(-1, self.num_classes, self.sub_centers).max(dim=2).values
        sine = torch.sqrt((1.0 - cosine.pow(2)).clamp(min=1e-7))
        phi = cosine * self.cos_m - sine * self.sin_m
        phi = torch.where(cosine > self.th, phi, cosine - self.mm)
        one_hot = F.one_hot(labels, num_classes=self.num_classes).float()
        logits = (one_hot * phi + (1.0 - one_hot) * cosine) * self.scale
        return F.cross_entropy(logits, labels, reduction="mean")


class RandomDownscaleUpscale:
    """Simulate small/blurry checkout crops (72-112px -> 224px) to close the 2.09x small-crop error gap."""

    def __init__(self, p: float = 0.45, min_side: int = 72, max_side: int = 112) -> None:
        self.p = p
        self.min_side = min_side
        self.max_side = max_side

    def __call__(self, img: Image.Image) -> Image.Image:
        if random.random() >= self.p:
            return img
        w, h = img.size
        small_s = random.randint(self.min_side, self.max_side)
        resample_down = random.choice([Image.Resampling.BILINEAR, Image.Resampling.BICUBIC])
        resample_up = random.choice([Image.Resampling.BILINEAR, Image.Resampling.BICUBIC])
        small = img.resize((small_s, small_s), resample_down)
        return small.resize((w, h), resample_up)


class V2EmbedderTrainDataset(Dataset):
    """V2 text-safe retail dataset (NO horizontal flip!) with multi-scale & small-crop blur augmentation."""

    def __init__(
        self,
        embedder_dir: Path,
        rows: list[dict[str, Any]],
        sku_to_label: dict[str, int],
        side: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        letterbox: bool,
        dual_teacher_norm: bool = False,
    ) -> None:
        self.embedder_dir = embedder_dir
        self.rows = rows
        self.sku_to_label = sku_to_label
        self.side = side
        self.mean = mean
        self.std = std
        self.letterbox = letterbox
        self.dual_teacher_norm = dual_teacher_norm
        self.bg_rgb = tuple(int(min(255, max(0, round(m * 255.0)))) for m in mean)

        # Text-safe V2 augmentations: NO RandomHorizontalFlip!
        self.pil_aug = T.Compose([
            T.RandomResizedCrop(side, scale=(0.82, 1.0), ratio=(0.88, 1.12)),
            RandomDownscaleUpscale(p=0.45, min_side=72, max_side=112),
            T.RandomAffine(degrees=15, translate=(0.05, 0.05), scale=(0.90, 1.05), fill=self.bg_rgb),
            T.RandomApply([T.ColorJitter(brightness=0.22, contrast=0.22, saturation=0.22, hue=0.05)], p=0.75),
            T.RandomApply([T.GaussianBlur(kernel_size=3, sigma=(0.15, 1.5))], p=0.25),
        ])
        self.tensor_erasing = T.RandomErasing(p=0.30, scale=(0.04, 0.22), ratio=(0.3, 3.3), value=0.0)

    def __len__(self) -> int:
        return len(self.rows)

    def _to_tensor(self, img: Image.Image, mean: tuple[float, float, float], std: tuple[float, float, float]) -> torch.Tensor:
        arr = np.asarray(img, dtype=np.float32) / 255.0
        mean_arr = np.asarray(mean, dtype=np.float32).reshape(1, 1, 3)
        std_arr = np.asarray(std, dtype=np.float32).reshape(1, 1, 3)
        arr = (arr - mean_arr) / std_arr
        return torch.from_numpy(np.transpose(arr, (2, 0, 1)).copy())

    def __getitem__(self, idx: int):
        row = self.rows[idx]
        img = Image.open(self.embedder_dir / row["rel_path"]).convert("RGB")
        if self.letterbox:
            img = letterbox_pil(img, self.side, bg_rgb=self.bg_rgb)
        else:
            img = img.resize((self.side, self.side), Image.Resampling.BICUBIC)
        aug_img = self.pil_aug(img)
        t_student = self.tensor_erasing(self._to_tensor(aug_img, self.mean, self.std))
        label = self.sku_to_label[row["sku_id"]]
        if self.dual_teacher_norm:
            # Teacher (SigLIP2) sees the same augmented view with SigLIP2 normalization
            t_teacher = self._to_tensor(aug_img, SIGLIP2_MEAN, SIGLIP2_STD)
            return t_student, t_teacher, label
        return t_student, label


class GeM2d(nn.Module):
    """Generalized Mean Pooling (p=3.0) with ONNX-opset-17 friendly ops."""

    def __init__(self, p: float = 3.0, eps: float = 1e-6) -> None:
        super().__init__()
        self.p = nn.Parameter(torch.ones(1) * p)
        self.eps = eps

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        p = self.p.clamp(min=1.0, max=6.0)
        x_clamped = x.clamp(min=self.eps)
        return x_clamped.pow(p).mean(dim=(-2, -1)).pow(1.0 / p)


class ConvNeXtTinyGeMEmbedder(nn.Module):
    """ConvNeXt-Tiny + GeM(p=3) + LayerNorm + 768-d Linear + L2-norm embedder."""

    def __init__(self, out_dim: int = 768, pretrained: bool = True) -> None:
        super().__init__()
        self.backbone = timm.create_model(
            "convnext_tiny.fb_in22k_ft_in1k",
            pretrained=pretrained,
            num_classes=0,
            global_pool="",
        )
        in_dim = self.backbone.num_features  # 768
        self.gem = GeM2d(p=3.0)
        self.head = nn.Sequential(
            nn.LayerNorm(in_dim),
            nn.Linear(in_dim, out_dim),
        )

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        feat = self.backbone.forward_features(pixel_values)  # [B, 768, 7, 7]
        pooled = self.gem(feat)
        emb = self.head(pooled)
        return F.normalize(emb, p=2, dim=-1)


class TimmViTEmbedder(nn.Module):
    """Fast timm ViT/EVA02 backbone + LayerNorm + Linear projection + L2-norm."""

    def __init__(self, model_name: str, out_dim: int = 768, pretrained: bool = True) -> None:
        super().__init__()
        self.model_name = model_name
        self.backbone = timm.create_model(model_name, pretrained=pretrained, num_classes=0)
        in_dim = self.backbone.num_features
        self.head = nn.Sequential(
            nn.LayerNorm(in_dim),
            nn.Linear(in_dim, out_dim),
        )

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        feat = self.backbone(pixel_values)
        emb = self.head(feat)
        return F.normalize(emb, p=2, dim=-1)


def _strip_private(ev: dict[str, Any]) -> dict[str, Any]:
    return {
        split_k: {k: v for k, v in split_v.items() if not k.startswith("_")}
        for split_k, split_v in ev.items()
    }


def export_embedder_onnx_and_verify(
    model: nn.Module,
    out_onnx: Path,
    test_images: list[Image.Image],
    side: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    letterbox: bool,
    expected_dim: int = 768,
    quantize_int8: bool = False,
    a1_seen_dir: Path | None = None,
    a1_openset_dir: Path | None = None,
) -> dict[str, Any]:
    """Export FP32 ONNX opset 17, verify parity, and optionally benchmark Dynamic INT8 ONNX."""
    out_onnx.parent.mkdir(parents=True, exist_ok=True)
    cpu_model = model.cpu().eval()
    dummy = torch.randn(1, 3, side, side, dtype=torch.float32)

    torch.onnx.export(
        cpu_model,
        (dummy,),
        str(out_onnx),
        export_params=True,
        opset_version=17,
        do_constant_folding=True,
        input_names=["pixel_values"],
        output_names=["output"],
        dynamic_axes={"pixel_values": {0: "batch_size"}, "output": {0: "batch_size"}},
        dynamo=False,
    )

    def pt_tensor_fn(arr: np.ndarray) -> np.ndarray:
        with torch.no_grad():
            return cpu_model(torch.from_numpy(arr)).cpu().numpy()

    parity = verify_embedder_onnx(
        onnx_path=out_onnx,
        pytorch_embed_tensor_fn=pt_tensor_fn,
        test_images=test_images,
        side=side,
        mean=mean,
        std=std,
        letterbox=letterbox,
        expected_output_name="output",
        expected_dim=expected_dim,
        pooling="pooled",
        num_threads=4,
    )

    if quantize_int8:
        try:
            from onnxruntime.quantization import QuantType, quantize_dynamic

            int8_path = out_onnx.with_name(out_onnx.stem + "_int8.onnx")
            quantize_dynamic(
                model_input=str(out_onnx),
                model_output=str(int8_path),
                weight_type=QuantType.QUInt8,
            )
            int8_parity = verify_embedder_onnx(
                onnx_path=int8_path,
                pytorch_embed_tensor_fn=pt_tensor_fn,
                test_images=test_images,
                side=side,
                mean=mean,
                std=std,
                letterbox=letterbox,
                expected_output_name="output",
                expected_dim=expected_dim,
                pooling="pooled",
                num_threads=4,
            )
            # Also measure INT8 A1 accuracy (1-view gallery so CPU ORT eval finishes in ~30-45s)
            if a1_seen_dir is not None and a1_openset_dir is not None:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 4
                opts.inter_op_num_threads = 1
                sess = ort.InferenceSession(str(int8_path), sess_options=opts, providers=["CPUExecutionProvider"])
                inp_name = sess.get_inputs()[0].name

                def ort_embed(images: list[Image.Image]) -> np.ndarray:
                    arr = np.stack(
                        [preprocess_pil_to_nchw(im, side, mean, std, letterbox) for im in images], axis=0
                    )
                    return sess.run(["output"], {inp_name: arr})[0]

                int8_eval = evaluate_a1_retrieval(ort_embed, a1_seen_dir, a1_openset_dir, use_7view_gallery=False)
                int8_parity["a1_seen_top1"] = int8_eval["seen"]["top1"]
                int8_parity["a1_lookalike_top1"] = int8_eval["seen"]["lookalike_top1"]
                int8_parity["a1_openset_top1"] = int8_eval["openset"]["top1"]
                int8_parity["a1_eval_mode"] = "1view_gallery"
            parity["int8_dynamic"] = int8_parity
        except Exception as exc:
            parity["int8_dynamic"] = {"error": str(exc)}

    return parity


def upload_run_checkpoint(
    run_dir: Path,
    run_id: str,
    architecture: str,
    notes: str,
    model_repo: str = "datamonsterr/taphoa-vn-recognition-models",
    skip_upload: bool = False,
) -> None:
    checksums = {}
    for p in sorted(run_dir.rglob("*")):
        if p.is_file() and p.name != "sha256.json":
            checksums[p.relative_to(run_dir).as_posix()] = {
                "sha256": sha256_file(p),
                "size_bytes": p.stat().st_size,
            }
    (run_dir / "sha256.json").write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")

    if skip_upload:
        print(f"[v2-emb] --skip-upload set; kept {run_id} locally in {run_dir}")
        return

    cmd = [
        sys.executable,
        str(REPO_ROOT / "ml/scripts/upload_to_hf.py"),
        "--upload-checkpoint",
        str(run_dir),
        "--run-id",
        run_id,
        "--track",
        "embedder",
        "--wave",
        "V2",
        "--architecture",
        architecture,
        "--notes",
        notes,
        "--model-repo",
        model_repo,
    ]
    subprocess.run(cmd, check=True)


def diagnose_v1_pml_loss(num_classes: int = 150, dim: int = 768) -> dict[str, Any]:
    """Verify why V1 PML SubCenterArcFaceLoss returned ~580 vs our BalancedSubCenterArcFaceLoss."""
    x = F.normalize(torch.randn(64, dim), p=2, dim=-1)
    y = torch.randint(0, num_classes, (64,))
    pml_fn = pml_losses.SubCenterArcFaceLoss(num_classes=num_classes, embedding_size=dim, sub_centers=3, margin=20.0, scale=32.0)
    bal_fn = BalancedSubCenterArcFaceLoss(num_classes=num_classes, embedding_size=dim, sub_centers=3, margin_deg=20.0, scale=32.0)
    ms_fn = pml_losses.MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5)
    ms_miner = pml_miners.MultiSimilarityMiner(epsilon=0.15)
    with torch.no_grad():
        pml_val = float(pml_fn(x, y).item())
        bal_val = float(bal_fn(x, y).item())
        ms_val = float(ms_fn(x, y, ms_miner(x, y)).item())
    diag = {
        "v1_pml_subcenter_arcface_init_loss": round(pml_val, 3),
        "v2_balanced_subcenter_arcface_init_loss": round(bal_val, 3),
        "v2_ms_loss_init": round(ms_val, 3),
        "ratio_v1_arcface_to_0p3ms": round(pml_val / max(1e-6, 0.3 * ms_val), 1),
        "ratio_v2_arcface_to_0p5ms": round(bal_val / max(1e-6, 0.5 * ms_val), 2),
    }
    print(f"[v2-emb] Loss scale diagnostic: {diag}")
    return diag


def train_loop_metric(
    run_id: str,
    model: nn.Module,
    param_groups: list[dict[str, Any]],
    embedder_dir: Path,
    train_rows: list[dict[str, Any]],
    sku_to_label: dict[str, int],
    a1_seen_dir: Path,
    a1_openset_dir: Path,
    side: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    letterbox: bool,
    dim: int,
    epochs: int,
    batches_per_epoch: int,
    device: torch.device,
    seed: int = 42,
    teacher_model: nn.Module | None = None,
) -> tuple[nn.Module, dict[str, Any], list[dict[str, Any]]]:
    """Unified V2 metric-learning (+ optional knowledge distillation) training loop."""
    set_seed(seed)
    num_classes = len(sku_to_label)
    arcface_loss = BalancedSubCenterArcFaceLoss(
        num_classes=num_classes,
        embedding_size=dim,
        sub_centers=3,
        margin_deg=20.0,
        scale=32.0,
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

    ds = V2EmbedderTrainDataset(
        embedder_dir,
        train_rows,
        sku_to_label,
        side,
        mean,
        std,
        letterbox,
        dual_teacher_norm=(teacher_model is not None),
    )
    sampler = BrandFamilyPKSampler(
        train_rows, p_classes=16, k_instances=4, batches_per_epoch=batches_per_epoch, seed=seed
    )
    loader = DataLoader(ds, batch_sampler=sampler, num_workers=2, pin_memory=(device.type == "cuda"))

    amp_dtype = torch.bfloat16 if (device.type == "cuda" and torch.cuda.get_device_capability(0)[0] >= 8) else torch.float16
    use_scaler = device.type == "cuda" and amp_dtype == torch.float16
    scaler = torch.amp.GradScaler("cuda", enabled=use_scaler)

    best_score = -1.0
    best_state: dict[str, torch.Tensor] | None = None
    history: list[dict[str, Any]] = []
    # Distillation uses a fixed schedule. Retrieval queries are reserved for its final score.
    eval_epochs = {epochs} if teacher_model is not None else {max(1, epochs // 3), max(1, 2 * epochs // 3), epochs}

    if teacher_model is not None:
        teacher_model.eval()
        for p in teacher_model.parameters():
            p.requires_grad = False

    for epoch in range(1, epochs + 1):
        model.train()
        arcface_loss.train()
        running_total = running_arc = running_ms = running_distill = 0.0

        for batch in loader:
            if teacher_model is not None:
                imgs, t_imgs, labels = batch
                t_imgs = t_imgs.to(device, non_blocking=True)
            else:
                imgs, labels = batch
                t_imgs = None
            imgs = imgs.to(device, non_blocking=True)
            labels = labels.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)

            with torch.amp.autocast("cuda", dtype=amp_dtype, enabled=device.type == "cuda"):
                emb = model(imgs)
                emb_norm = F.normalize(emb.float(), p=2, dim=-1)
                l_arc = arcface_loss(emb_norm, labels)
                mined = ms_miner(emb_norm, labels)
                l_ms = ms_loss(emb_norm, labels, mined)
                if teacher_model is not None and t_imgs is not None:
                    with torch.no_grad():
                        t_emb = F.normalize(teacher_model(t_imgs).float(), p=2, dim=-1)
                    l_distill = (1.0 - F.cosine_similarity(emb_norm, t_emb, dim=-1)).mean()
                    loss = 2.0 * l_distill + 0.5 * l_arc + 0.25 * l_ms
                else:
                    l_distill = torch.tensor(0.0, device=device)
                    loss = l_arc + 0.5 * l_ms

            if use_scaler:
                scaler.scale(loss).backward()
                scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                scaler.step(optimizer)
                scaler.update()
            else:
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                optimizer.step()

            scheduler.step()
            running_total += float(loss.item())
            running_arc += float(l_arc.item())
            running_ms += float(l_ms.item())
            running_distill += float(l_distill.item())

        n_b = max(1, len(loader))
        if epoch in eval_epochs:
            ev = evaluate_a1_retrieval(
                make_embed_fn(model, side, mean, std, letterbox, device),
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
                "distill_loss": round(running_distill / n_b, 4),
                "seen_top1": seen_t1,
                "lookalike_top1": la_t1,
                "openset_top1": os_t1,
                "unknown_auroc": ev["openset"].get("unknown_auroc"),
                "selection_score": round(score, 4),
            }
            history.append(rec)
            print(
                f"  [{run_id}] Ep {epoch:02d}/{epochs} loss={rec['train_loss']:.3f} "
                f"(arc={rec['arcface_loss']:.3f}, ms={rec['ms_loss']:.3f}, dist={rec['distill_loss']:.3f}) | "
                f"Seen@1={seen_t1:.4f} LA@1={la_t1:.4f} OS@1={os_t1:.4f} AUROC={rec['unknown_auroc']}"
            )
            if teacher_model is not None:
                return model, _strip_private(ev), history
            if score > best_score:
                best_score = score
                best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
            if ev["seen"]["top_confused_pairs"]:
                top_pairs = [(p["gt_sku"], p["pred_sku"]) for p in ev["seen"]["top_confused_pairs"][:15]]
                sampler.update_confused_pairs(top_pairs)

    if best_state is not None:
        model.load_state_dict(best_state)
    final_eval = evaluate_a1_retrieval(
        make_embed_fn(model, side, mean, std, letterbox, device),
        a1_seen_dir,
        a1_openset_dir,
        use_7view_gallery=True,
    )
    return model, _strip_private(final_eval), history


def run_v2_embedders(
    dataset_root: Path,
    work_dir: Path,
    out_metrics: Path,
    model_repo: str,
    selected_runs: list[str],
    batches_per_epoch: int = 60,
    e7_epochs: int = 6,
    e6_epochs: int = 10,
    e8_epochs: int = 10,
    e9_epochs: int = 12,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    emb_dir = ensure_v2_embedder_dataset(dataset_root)
    work_dir.mkdir(parents=True, exist_ok=True)

    a1_seen_dir = emb_dir / "a1_seen"
    a1_openset_dir = emb_dir / "a1_openset"
    train_rows = [
        json.loads(line)
        for line in (emb_dir / "train_manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    unique_skus = sorted({r["sku_id"] for r in train_rows})
    sku_to_label = {s: i for i, s in enumerate(unique_skus)}

    # Sample 10 test crops for ONNX parity verification
    seen_manifest = json.loads((a1_seen_dir / "manifest.json").read_text(encoding="utf-8"))
    sample_crops = [
        load_cropped_image(a1_seen_dir, q)
        for q in seen_manifest["queries"][:10]
    ]

    results: dict[str, Any] = {
        "schema_version": 2,
        "wave": "V2",
        "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "loss_diagnostic": diagnose_v1_pml_loss(len(unique_skus), 768),
        "runs": {},
    }
    if out_metrics.exists():
        try:
            prev = json.loads(out_metrics.read_text(encoding="utf-8"))
            results["runs"].update(prev.get("runs", {}))
        except Exception:
            pass

    def _save_all() -> None:
        out_metrics.parent.mkdir(parents=True, exist_ok=True)
        out_metrics.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    teacher_pt_path = work_dir / "exports" / "E7_v2_siglip2_dora_balanced" / "model_merged.pt"

    # ------------------------------------------------------------------
    # 1) E7_v2_siglip2_dora_balanced (V2 Teacher)
    # ------------------------------------------------------------------
    run_id = "E7_v2_siglip2_dora_balanced"
    if not selected_runs or run_id in selected_runs:
        print(f"\n=== [{run_id}] Training SigLIP2-B/16 + DoRA/LoRA + Balanced ArcFace+0.5*MS ===")
        t0 = time.time()
        full_siglip = AutoModel.from_pretrained("google/siglip2-base-patch16-224")
        vision = full_siglip.vision_model
        used_dora = True
        try:
            lora_cfg = LoraConfig(
                r=16,
                lora_alpha=32,
                lora_dropout=0.05,
                use_dora=True,
                target_modules=["q_proj", "k_proj", "v_proj", "out_proj"],
                modules_to_save=["head"],
                bias="none",
            )
            peft_vision = get_peft_model(vision, lora_cfg)
        except Exception as exc:
            print(f"[{run_id}] DoRA unavailable ({exc}), falling back to LoRA r=16")
            used_dora = False
            lora_cfg = LoraConfig(
                r=16,
                lora_alpha=32,
                lora_dropout=0.05,
                target_modules=["q_proj", "k_proj", "v_proj", "out_proj"],
                modules_to_save=["head"],
                bias="none",
            )
            peft_vision = get_peft_model(vision, lora_cfg)

        wrapper = Siglip2VisionWrapper(peft_vision).to(device)
        lora_params, head_params = [], []
        for n, p in peft_vision.named_parameters():
            if not p.requires_grad:
                continue
            (head_params if "head" in n else lora_params).append(p)
        param_groups = [
            {"params": lora_params, "lr": 2e-4},
            {"params": head_params, "lr": 1e-4},
        ]

        trained_w, _, history = train_loop_metric(
            run_id=run_id,
            model=wrapper,
            param_groups=param_groups,
            embedder_dir=emb_dir,
            train_rows=train_rows,
            sku_to_label=sku_to_label,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            side=224,
            mean=SIGLIP2_MEAN,
            std=SIGLIP2_STD,
            letterbox=True,
            dim=768,
            epochs=e7_epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        # Save LoRA/DoRA adapter separately before merge
        trained_w.vision_model.save_pretrained(str(run_export_dir / "peft_adapter"))
        merged_vision = trained_w.vision_model.merge_and_unload()
        merged_wrapper = Siglip2VisionWrapper(merged_vision).to(device).eval()
        final_eval = _strip_private(
            evaluate_a1_retrieval(
                make_embed_fn(merged_wrapper, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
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
            side=224,
            mean=SIGLIP2_MEAN,
            std=SIGLIP2_STD,
            letterbox=True,
            expected_dim=768,
            quantize_int8=False,
        )
        payload = {
            "run_id": run_id,
            "architecture": "google/siglip2-base-patch16-224",
            "adapter": "DoRA(r=16,alpha=32)" if used_dora else "LoRA(r=16,alpha=32)",
            "train_seconds": train_sec,
            "config": {
                "backbone": "google/siglip2-base-patch16-224",
                "use_dora": used_dora,
                "epochs": e7_epochs,
                "batches_per_epoch": batches_per_epoch,
                "loss": "BalancedSubCenterArcFace(m=20,s=32,K=3) + 0.5*MSLoss(eps=0.15)",
                "small_crop_blur_aug": True,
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
        results["runs"][run_id] = payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Seen@1={final_eval['seen']['top1']:.4f} "
            f"LA@1={final_eval['seen']['lookalike_top1']:.4f} OS@1={final_eval['openset']['top1']:.4f} "
            f"AUROC={final_eval['openset'].get('unknown_auroc')} | ORT={parity['cpu_4t_mean_ms']}ms "
            f"min_cos={parity['min_cosine_sim']}"
        )
        upload_run_checkpoint(
            run_export_dir,
            run_id,
            "google/siglip2-base-patch16-224",
            f"V2 Teacher: SigLIP2-B/16 + {'DoRA' if used_dora else 'LoRA'} + balanced ArcFace+0.5*MS",
            model_repo,
            skip_upload,
        )

    # ------------------------------------------------------------------
    # 2) E6_v2_convnext_tiny_gem (New Architecture 1 — Fast CPU CNN)
    # ------------------------------------------------------------------
    run_id = "E6_v2_convnext_tiny_gem"
    if not selected_runs or run_id in selected_runs:
        print(f"\n=== [{run_id}] Training ConvNeXt-Tiny + GeM(p=3) + Balanced ArcFace+0.5*MS ===")
        t0 = time.time()
        model = ConvNeXtTinyGeMEmbedder(out_dim=768, pretrained=True).to(device)
        # Freeze stem + stages 0,1; unfreeze stages 2,3 + GeM + head
        for p in model.backbone.parameters():
            p.requires_grad = False
        for n, p in model.backbone.named_parameters():
            if any(k in n for k in ("stages.2", "stages.3", "norm_pre", "head")):
                p.requires_grad = True
        bb_params = [p for p in model.backbone.parameters() if p.requires_grad]
        head_params = list(model.gem.parameters()) + list(model.head.parameters())
        param_groups = [
            {"params": bb_params, "lr": 1.5e-4},
            {"params": head_params, "lr": 5e-4},
        ]
        model, final_eval, history = train_loop_metric(
            run_id=run_id,
            model=model,
            param_groups=param_groups,
            embedder_dir=emb_dir,
            train_rows=train_rows,
            sku_to_label=sku_to_label,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            dim=768,
            epochs=e6_epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        train_sec = round(time.time() - t0, 1)
        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        torch.save(model.state_dict(), run_export_dir / "model.pt")
        parity = export_embedder_onnx_and_verify(
            model,
            run_export_dir / f"{run_id}.onnx",
            sample_crops,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            expected_dim=768,
            quantize_int8=True,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
        )
        payload = {
            "run_id": run_id,
            "architecture": "convnext_tiny.fb_in22k_ft_in1k+GeM",
            "train_seconds": train_sec,
            "config": {
                "backbone": "convnext_tiny.fb_in22k_ft_in1k",
                "pooling": "GeM(p=3.0)",
                "unfrozen": "stages.2+stages.3+gem+head",
                "epochs": e6_epochs,
                "batches_per_epoch": batches_per_epoch,
                "loss": "BalancedSubCenterArcFace + 0.5*MSLoss",
            },
            "metrics": {
                "seen_top1": final_eval["seen"]["top1"],
                "seen_top5": final_eval["seen"]["top5"],
                "seen_map5": final_eval["seen"]["map5"],
                "lookalike_top1": final_eval["seen"]["lookalike_top1"],
                "openset_top1": final_eval["openset"]["top1"],
                "unknown_auroc": final_eval["openset"].get("unknown_auroc"),
                "cpu_4t_mean_ms": parity["cpu_4t_mean_ms"],
                "int8_cpu_4t_mean_ms": parity.get("int8_dynamic", {}).get("cpu_4t_mean_ms"),
                "int8_seen_top1": parity.get("int8_dynamic", {}).get("a1_seen_top1"),
            },
            "eval": final_eval,
            "history": history,
            "onnx_parity": parity,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Seen@1={final_eval['seen']['top1']:.4f} "
            f"LA@1={final_eval['seen']['lookalike_top1']:.4f} OS@1={final_eval['openset']['top1']:.4f} | "
            f"FP32 ORT={parity['cpu_4t_mean_ms']}ms | INT8 ORT={parity.get('int8_dynamic', {}).get('cpu_4t_mean_ms')}ms"
        )
        upload_run_checkpoint(
            run_export_dir,
            run_id,
            "convnext_tiny.fb_in22k_ft_in1k+GeM",
            "Fast CPU CNN: ConvNeXt-Tiny + GeM(p=3) + balanced ArcFace+MS + FP32/INT8 ONNX",
            model_repo,
            skip_upload,
        )

    # ------------------------------------------------------------------
    # 3) E8_v2_eva02_or_vit_small (New Architecture 2 — Fast ViT Challenger)
    # ------------------------------------------------------------------
    run_id = "E8_v2_fast_vit_small"
    if not selected_runs or run_id in selected_runs:
        print(f"\n=== [{run_id}] Training Fast ViT Challenger (vit_small_patch16_224.augreg_in21k_ft_in1k) ===")
        t0 = time.time()
        # vit_small_patch16_224.augreg_in21k_ft_in1k: 22M params, ~110ms/crop on 2-vCPU, 100% clean opset-17 ONNX!
        vit_name = "vit_small_patch16_224.augreg_in21k_ft_in1k"
        model = TimmViTEmbedder(vit_name, out_dim=768, pretrained=True).to(device)
        # Unfreeze last 4 transformer blocks + norm + head
        for p in model.backbone.parameters():
            p.requires_grad = False
        for n, p in model.backbone.named_parameters():
            if any(k in n for k in ("blocks.8", "blocks.9", "blocks.10", "blocks.11", "norm")):
                p.requires_grad = True
        bb_params = [p for p in model.backbone.parameters() if p.requires_grad]
        param_groups = [
            {"params": bb_params, "lr": 1.5e-4},
            {"params": model.head.parameters(), "lr": 5e-4},
        ]
        model, final_eval, history = train_loop_metric(
            run_id=run_id,
            model=model,
            param_groups=param_groups,
            embedder_dir=emb_dir,
            train_rows=train_rows,
            sku_to_label=sku_to_label,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            dim=768,
            epochs=e8_epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        train_sec = round(time.time() - t0, 1)
        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        torch.save(model.state_dict(), run_export_dir / "model.pt")
        parity = export_embedder_onnx_and_verify(
            model,
            run_export_dir / f"{run_id}.onnx",
            sample_crops,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            expected_dim=768,
            quantize_int8=True,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
        )
        payload = {
            "run_id": run_id,
            "architecture": vit_name,
            "train_seconds": train_sec,
            "config": {
                "backbone": vit_name,
                "unfrozen": "blocks.8-11+norm+head",
                "epochs": e8_epochs,
                "batches_per_epoch": batches_per_epoch,
                "loss": "BalancedSubCenterArcFace + 0.5*MSLoss",
            },
            "metrics": {
                "seen_top1": final_eval["seen"]["top1"],
                "seen_top5": final_eval["seen"]["top5"],
                "seen_map5": final_eval["seen"]["map5"],
                "lookalike_top1": final_eval["seen"]["lookalike_top1"],
                "openset_top1": final_eval["openset"]["top1"],
                "unknown_auroc": final_eval["openset"].get("unknown_auroc"),
                "cpu_4t_mean_ms": parity["cpu_4t_mean_ms"],
                "int8_cpu_4t_mean_ms": parity.get("int8_dynamic", {}).get("cpu_4t_mean_ms"),
                "int8_seen_top1": parity.get("int8_dynamic", {}).get("a1_seen_top1"),
            },
            "eval": final_eval,
            "history": history,
            "onnx_parity": parity,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Seen@1={final_eval['seen']['top1']:.4f} "
            f"LA@1={final_eval['seen']['lookalike_top1']:.4f} OS@1={final_eval['openset']['top1']:.4f} | "
            f"FP32 ORT={parity['cpu_4t_mean_ms']}ms | INT8 ORT={parity.get('int8_dynamic', {}).get('cpu_4t_mean_ms')}ms"
        )
        upload_run_checkpoint(
            run_export_dir,
            run_id,
            vit_name,
            "Fast ViT Challenger: ViT-Small/16 (22M) + balanced ArcFace+MS + FP32/INT8 ONNX",
            model_repo,
            skip_upload,
        )

    # ------------------------------------------------------------------
    # 4) E9_v2_distilled_student (Knowledge Distillation: E7 -> ConvNeXt-Tiny+GeM)
    # ------------------------------------------------------------------
    run_id = "E9_v2_distilled_student"
    if not selected_runs or run_id in selected_runs:
        print(f"\n=== [{run_id}] Knowledge Distillation: E7 SigLIP2-B/16 Teacher -> ConvNeXt-Tiny+GeM Student ===")
        t0 = time.time()
        # Load E7 teacher weights (local if available, else pull from HF)
        if not teacher_pt_path.exists():
            print(f"[{run_id}] Downloading E7 teacher weights from {model_repo}...")
            dl = hf_hub_download(
                repo_id=model_repo,
                filename="experiments/E7_v2_siglip2_dora_balanced/model_merged.pt",
                repo_type="model",
            )
            teacher_pt_path = Path(dl)
        full_siglip = AutoModel.from_pretrained("google/siglip2-base-patch16-224")
        teacher = Siglip2VisionWrapper(full_siglip.vision_model).to(device)
        teacher.load_state_dict(torch.load(teacher_pt_path, map_location=device, weights_only=True))
        teacher.eval()

        # Pick student: ConvNeXt-Tiny + GeM (unfreeze stages 1,2,3 + GeM + head for richer distillation capacity)
        student = ConvNeXtTinyGeMEmbedder(out_dim=768, pretrained=True).to(device)
        for p in student.backbone.parameters():
            p.requires_grad = False
        for n, p in student.backbone.named_parameters():
            if any(k in n for k in ("stages.1", "stages.2", "stages.3", "norm_pre", "head")):
                p.requires_grad = True
        bb_params = [p for p in student.backbone.parameters() if p.requires_grad]
        head_params = list(student.gem.parameters()) + list(student.head.parameters())
        param_groups = [
            {"params": bb_params, "lr": 1.8e-4},
            {"params": head_params, "lr": 6e-4},
        ]

        student, final_eval, history = train_loop_metric(
            run_id=run_id,
            model=student,
            param_groups=param_groups,
            embedder_dir=emb_dir,
            train_rows=train_rows,
            sku_to_label=sku_to_label,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            dim=768,
            epochs=e9_epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed + 9,
            teacher_model=teacher,
        )
        train_sec = round(time.time() - t0, 1)
        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        torch.save(student.state_dict(), run_export_dir / "model.pt")
        parity = export_embedder_onnx_and_verify(
            student,
            run_export_dir / f"{run_id}.onnx",
            sample_crops,
            side=224,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            letterbox=True,
            expected_dim=768,
            quantize_int8=True,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
        )
        payload = {
            "run_id": run_id,
            "architecture": "convnext_tiny+GeM (distilled from E7 SigLIP2-B/16)",
            "train_seconds": train_sec,
            "config": {
                "student": "convnext_tiny.fb_in22k_ft_in1k+GeM(p=3.0)",
                "teacher": "E7_v2_siglip2_dora_balanced",
                "unfrozen": "stages.1+stages.2+stages.3+gem+head",
                "epochs": e9_epochs,
                "batches_per_epoch": batches_per_epoch,
                "loss": "2.0*CosineDistill + 0.5*BalancedSubCenterArcFace + 0.25*MSLoss",
                "checkpoint_selection": "final_epoch",
            },
            "metrics": {
                "seen_top1": final_eval["seen"]["top1"],
                "seen_top5": final_eval["seen"]["top5"],
                "seen_map5": final_eval["seen"]["map5"],
                "lookalike_top1": final_eval["seen"]["lookalike_top1"],
                "openset_top1": final_eval["openset"]["top1"],
                "unknown_auroc": final_eval["openset"].get("unknown_auroc"),
                "cpu_4t_mean_ms": parity["cpu_4t_mean_ms"],
                "int8_cpu_4t_mean_ms": parity.get("int8_dynamic", {}).get("cpu_4t_mean_ms"),
                "int8_seen_top1": parity.get("int8_dynamic", {}).get("a1_seen_top1"),
            },
            "eval": final_eval,
            "history": history,
            "onnx_parity": parity,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Seen@1={final_eval['seen']['top1']:.4f} "
            f"LA@1={final_eval['seen']['lookalike_top1']:.4f} OS@1={final_eval['openset']['top1']:.4f} | "
            f"FP32 ORT={parity['cpu_4t_mean_ms']}ms | INT8 ORT={parity.get('int8_dynamic', {}).get('cpu_4t_mean_ms')}ms"
        )
        upload_run_checkpoint(
            run_export_dir,
            run_id,
            "convnext_tiny+GeM (distilled from E7 SigLIP2-B/16)",
            "Knowledge Distillation: E7 SigLIP2-B/16 -> ConvNeXt-Tiny+GeM student + FP32/INT8 ONNX",
            model_repo,
            skip_upload,
        )

    return results


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run V2 Embedder Experiments & Distillation on Colab GPU (#490).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_dataset_v2"))
    p.add_argument("--work-dir", type=Path, default=Path("/content/taphoa_v2_emb"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v2_emb/v2_embedder_metrics.json"))
    p.add_argument("--model-repo", type=str, default="datamonsterr/taphoa-vn-recognition-models")
    p.add_argument("--runs", nargs="*", default=[], help="Optional subset of run_ids to execute.")
    p.add_argument("--batches-per-epoch", type=int, default=60)
    p.add_argument("--e7-epochs", type=int, default=6)
    p.add_argument("--e6-epochs", type=int, default=10)
    p.add_argument("--e8-epochs", type=int, default=10)
    p.add_argument("--e9-epochs", type=int, default=12)
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_v2_embedders(
        dataset_root=args.dataset_root,
        work_dir=args.work_dir,
        out_metrics=args.out_metrics,
        model_repo=args.model_repo,
        selected_runs=args.runs,
        batches_per_epoch=args.batches_per_epoch,
        e7_epochs=args.e7_epochs,
        e6_epochs=args.e6_epochs,
        e8_epochs=args.e8_epochs,
        e9_epochs=args.e9_epochs,
        skip_upload=args.skip_upload,
        seed=args.seed,
    )
