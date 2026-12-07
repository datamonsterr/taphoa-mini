"""Run Embedder Experiments E0, E1, E2, E3, E5 + ONNX Export & Parity Gate (#486).

Experiments:
  - E0_112: Frozen facebook/dinov2-small (384-d CLS, 112px stretch)
  - E0_224: Frozen facebook/dinov2-small (384-d CLS, 224px stretch)
  - E1:     Frozen google/siglip2-base-patch16-224 (768-d pooled, 224px letterbox)
  - E2:     DINOv2-small + LoRA (r=16, alpha=32) + SubCenterArcFace + Brand-Family PK
  - E3:     SigLIP2-B/16 + LoRA (r=16, alpha=32) + unfrozen MAP head + SubCenterArcFace + Brand-Family PK
  - E5:     SigLIP2-B/16 + LoRA + SubCenterArcFace + 0.3*MultiSimilarityLoss (MultiSimilarityMiner)
            + Brand-Family PK + Offline Confusion Refresh
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image
from peft import LoraConfig, get_peft_model
from pytorch_metric_learning import losses as pml_losses
from pytorch_metric_learning import miners as pml_miners
from sklearn.decomposition import PCA
from torch.utils.data import DataLoader, Dataset, Sampler
from torchvision import transforms as T
from transformers import AutoModel

from common import (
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


class EmbedderTrainDataset(Dataset):
    """Loads crops from `embedder/train_manifest.jsonl` with text-safe augmentations (NO hflip!)."""

    def __init__(
        self,
        embedder_dir: Path,
        rows: list[dict[str, Any]],
        sku_to_label: dict[str, int],
        side: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        letterbox: bool,
    ) -> None:
        self.embedder_dir = embedder_dir
        self.rows = rows
        self.sku_to_label = sku_to_label
        self.side = side
        self.mean = mean
        self.std = std
        self.letterbox = letterbox
        self.bg_rgb = tuple(int(min(255, max(0, round(m * 255.0)))) for m in mean)

        # Text-safe retail augmentations (NO RandomHorizontalFlip!)
        self.pil_aug = T.Compose([
            T.RandomAffine(degrees=15, translate=(0.05, 0.05), scale=(0.88, 1.05), fill=self.bg_rgb),
            T.RandomApply([T.ColorJitter(brightness=0.2, contrast=0.2, saturation=0.2, hue=0.05)], p=0.7),
            T.RandomApply([T.GaussianBlur(kernel_size=3, sigma=(0.1, 1.5))], p=0.2),
        ])
        self.tensor_erasing = T.RandomErasing(p=0.35, scale=(0.05, 0.25), ratio=(0.3, 3.3), value=0.0)

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, int]:
        row = self.rows[idx]
        img_path = self.embedder_dir / row["rel_path"]
        img = Image.open(img_path).convert("RGB")
        if self.letterbox:
            img = letterbox_pil(img, self.side, bg_rgb=self.bg_rgb)
        else:
            img = img.resize((self.side, self.side), Image.Resampling.BICUBIC)
        img = self.pil_aug(img)
        arr = np.asarray(img, dtype=np.float32) / 255.0
        mean_arr = np.asarray(self.mean, dtype=np.float32).reshape(1, 1, 3)
        std_arr = np.asarray(self.std, dtype=np.float32).reshape(1, 1, 3)
        arr = (arr - mean_arr) / std_arr
        tensor = torch.from_numpy(np.transpose(arr, (2, 0, 1)).copy())
        tensor = self.tensor_erasing(tensor)
        return tensor, self.sku_to_label[row["sku_id"]]


class BrandFamilyPKSampler(Sampler[list[int]]):
    """Samples P=16 SKUs x K=4 views per batch, packing sibling SKUs from look-alike families together."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        p_classes: int = 16,
        k_instances: int = 4,
        batches_per_epoch: int = 80,
        seed: int = 42,
        reference_views: int = 0,
        background_indices: list[int] | None = None,
        background_per_batch: int = 0,
    ) -> None:
        if not 0 <= reference_views < k_instances:
            raise ValueError("reference_views must leave at least one scene view per SKU")
        self.rows = rows
        self.p = p_classes
        self.k = k_instances
        self.batches_per_epoch = batches_per_epoch
        self.rng = random.Random(seed)
        self.reference_views = reference_views
        self.background_indices = background_indices or []
        self.background_per_batch = background_per_batch
        if background_per_batch < 0 or (background_per_batch and not self.background_indices):
            raise ValueError("Background sampling needs a nonempty background pool and a positive count")

        self.sku_to_indices: dict[str, list[int]] = defaultdict(list)
        self.sku_to_references: dict[str, list[int]] = defaultdict(list)
        self.sku_to_scenes: dict[str, list[int]] = defaultdict(list)
        self.sku_weight: dict[str, float] = {}
        self.group_to_skus: dict[str, list[str]] = defaultdict(list)

        for idx, r in enumerate(rows):
            sku = r["sku_id"]
            self.sku_to_indices[sku].append(idx)
            by_source = self.sku_to_references if r.get("source") == "reference" else self.sku_to_scenes
            by_source[sku].append(idx)
            self.sku_weight[sku] = max(self.sku_weight.get(sku, 0.0), float(r.get("weight", 0.3)))

        seen_group_sku: set[tuple[str, str]] = set()
        for r in rows:
            sku = r["sku_id"]
            grp = r.get("lookalike_group") or ""
            if grp and (grp, sku) not in seen_group_sku:
                self.group_to_skus[grp].append(sku)
                seen_group_sku.add((grp, sku))

        self.all_skus = sorted(self.sku_to_indices.keys())
        self.all_weights = [self.sku_weight[s] for s in self.all_skus]
        # Multi-SKU look-alike families (prioritize VN seen families with weight == 1.0)
        self.multi_groups = [
            g for g, skus in self.group_to_skus.items()
            if len(skus) >= 2 and any(self.sku_weight[s] >= 0.99 for s in skus)
        ]
        self.confused_pairs: list[tuple[str, str]] = []

    def update_confused_pairs(self, pairs: list[tuple[str, str]]) -> None:
        self.confused_pairs = [
            (a, b) for a, b in pairs if a != b and a in self.sku_to_indices and b in self.sku_to_indices
        ]

    def __len__(self) -> int:
        return self.batches_per_epoch

    def __iter__(self):
        for _ in range(self.batches_per_epoch):
            chosen_skus: list[str] = []
            chosen_set: set[str] = set()

            # 1) Inject 1-2 recently confused SKU pairs if available
            if self.confused_pairs:
                for a, b in self.rng.sample(self.confused_pairs, k=min(2, len(self.confused_pairs))):
                    missing = [sku for sku in (a, b) if sku not in chosen_set]
                    if len(chosen_skus) + len(missing) <= self.p:
                        chosen_skus.extend(missing)
                        chosen_set.update(missing)

            # 2) Sample 4-5 brand look-alike families, taking 2-3 siblings from each
            if self.multi_groups:
                n_fam = min(len(self.multi_groups), self.rng.randint(4, 5))
                for grp in self.rng.sample(self.multi_groups, k=n_fam):
                    siblings = [s for s in self.group_to_skus[grp] if s not in chosen_set]
                    if len(siblings) >= 2:
                        take = min(len(siblings), self.rng.randint(2, 3), self.p - len(chosen_skus))
                        for s in self.rng.sample(siblings, k=take):
                            chosen_skus.append(s)
                            chosen_set.add(s)
                    if len(chosen_skus) >= self.p - 2:
                        break

            # 3) Fill remaining slots by tier sampling weight
            while len(chosen_skus) < self.p:
                cand = self.rng.choices(self.all_skus, weights=self.all_weights, k=1)[0]
                if cand not in chosen_set:
                    chosen_skus.append(cand)
                    chosen_set.add(cand)

            batch_indices: list[int] = []
            for sku in chosen_skus:
                pool = self.sku_to_indices[sku]
                refs, scenes = self.sku_to_references[sku], self.sku_to_scenes[sku]
                if self.reference_views and refs and scenes:
                    selected = self.rng.sample(refs, k=min(self.reference_views, len(refs)))
                    selected += self.rng.sample(scenes, k=min(self.k - len(selected), len(scenes)))
                    remaining = [index for index in pool if index not in selected]
                    selected += self.rng.sample(remaining, k=min(self.k - len(selected), len(remaining)))
                    selected += self.rng.choices(pool, k=self.k - len(selected))
                    batch_indices.extend(selected)
                elif len(pool) >= self.k:
                    batch_indices.extend(self.rng.sample(pool, k=self.k))
                else:
                    batch_indices.extend(self.rng.choices(pool, k=self.k))
            if self.background_per_batch <= len(self.background_indices):
                batch_indices.extend(self.rng.sample(self.background_indices, k=self.background_per_batch))
            else:
                batch_indices.extend(self.rng.choices(self.background_indices, k=self.background_per_batch))
            yield batch_indices


class Siglip2VisionWrapper(nn.Module):
    """Wraps SigLIP2 vision_model -> [B, 768] pooler_output (matches `embed.rs` output='output')."""

    def __init__(self, vision_model: nn.Module) -> None:
        super().__init__()
        self.vision_model = vision_model

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        out = self.vision_model(pixel_values=pixel_values)
        return out.pooler_output


class Dinov2ClsWrapper(nn.Module):
    """Wraps DINOv2 -> [B, 384] CLS token for training/eval."""

    def __init__(self, backbone: nn.Module) -> None:
        super().__init__()
        self.backbone = backbone

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        out = self.backbone(pixel_values=pixel_values)
        return out.last_hidden_state[:, 0, :]


def make_embed_fn(
    model: nn.Module,
    side: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    letterbox: bool,
    device: torch.device,
):
    model.eval()

    @torch.no_grad()
    def _embed(images: list[Image.Image]) -> np.ndarray:
        arr = np.stack(
            [preprocess_pil_to_nchw(im, side, mean, std, letterbox) for im in images], axis=0
        )
        t = torch.from_numpy(arr).to(device)
        with torch.amp.autocast("cuda", dtype=torch.bfloat16 if (device.type == "cuda" and torch.cuda.get_device_capability(0)[0] >= 8) else torch.float16, enabled=device.type == "cuda"):
            emb = model(t)
        return emb.float().cpu().numpy()

    return _embed


def train_metric_embedder(
    run_name: str,
    model_family: str,  # "dinov2" or "siglip2"
    use_ms_loss: bool,
    embedder_dir: Path,
    train_rows: list[dict[str, Any]],
    a1_seen_dir: Path,
    a1_openset_dir: Path,
    epochs: int,
    batches_per_epoch: int,
    device: torch.device,
    seed: int = 42,
) -> tuple[nn.Module, dict[str, Any], list[dict[str, Any]]]:
    """Train LoRA metric-learning embedder with Sub-Center ArcFace (+ optional MS Loss)."""
    set_seed(seed)
    unique_skus = sorted({r["sku_id"] for r in train_rows})
    sku_to_label = {s: i for i, s in enumerate(unique_skus)}
    num_classes = len(unique_skus)

    if model_family == "dinov2":
        side, mean, std, letterbox, dim = 224, IMAGENET_MEAN, IMAGENET_STD, False, 384
        base = AutoModel.from_pretrained("facebook/dinov2-small")
        lora_cfg = LoraConfig(
            r=16,
            lora_alpha=32,
            lora_dropout=0.05,
            target_modules=["query", "key", "value", "dense"],
            bias="none",
        )
        peft_backbone = get_peft_model(base, lora_cfg)
        wrapper: nn.Module = Dinov2ClsWrapper(peft_backbone).to(device)
        param_groups = [
            {"params": [p for p in peft_backbone.parameters() if p.requires_grad], "lr": 2e-4},
        ]
    else:
        side, mean, std, letterbox, dim = 224, SIGLIP2_MEAN, SIGLIP2_STD, True, 768
        full_siglip = AutoModel.from_pretrained("google/siglip2-base-patch16-224")
        vision = full_siglip.vision_model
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
            if "head" in n:
                head_params.append(p)
            else:
                lora_params.append(p)
        param_groups = [
            {"params": lora_params, "lr": 2e-4},
            {"params": head_params, "lr": 1e-4},
        ]

    arcface_loss = pml_losses.SubCenterArcFaceLoss(
        num_classes=num_classes,
        embedding_size=dim,
        sub_centers=3,
        margin=20.0,
        scale=32.0,
    ).to(device)
    param_groups.append({"params": arcface_loss.parameters(), "lr": 1e-3})

    ms_loss = pml_losses.MultiSimilarityLoss(alpha=2.0, beta=50.0, base=0.5).to(device) if use_ms_loss else None
    ms_miner = pml_miners.MultiSimilarityMiner(epsilon=0.1) if use_ms_loss else None

    optimizer = torch.optim.AdamW(param_groups, weight_decay=1e-2)
    total_steps = epochs * batches_per_epoch
    warmup_steps = max(1, int(0.1 * total_steps))

    def lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        progress = (step - warmup_steps) / max(1, total_steps - warmup_steps)
        return 0.05 + 0.95 * 0.5 * (1.0 + math.cos(math.pi * progress))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda)

    ds = EmbedderTrainDataset(embedder_dir, train_rows, sku_to_label, side, mean, std, letterbox)
    sampler = BrandFamilyPKSampler(train_rows, p_classes=16, k_instances=4, batches_per_epoch=batches_per_epoch, seed=seed)
    loader = DataLoader(ds, batch_sampler=sampler, num_workers=2, pin_memory=(device.type == "cuda"))

    amp_dtype = torch.bfloat16 if (device.type == "cuda" and torch.cuda.is_bf16_supported()) else torch.float16
    use_scaler = device.type == "cuda" and amp_dtype == torch.float16
    scaler = torch.amp.GradScaler("cuda", enabled=use_scaler)

    best_score = -1.0
    best_state: dict[str, torch.Tensor] | None = None
    history: list[dict[str, Any]] = []

    for epoch in range(1, epochs + 1):
        wrapper.train()
        arcface_loss.train()
        running_loss = 0.0
        for imgs, labels in loader:
            imgs = imgs.to(device, non_blocking=True)
            labels = labels.to(device, non_blocking=True)
            optimizer.zero_grad(set_to_none=True)

            with torch.amp.autocast("cuda", dtype=amp_dtype, enabled=device.type == "cuda"):
                emb = wrapper(imgs)
                emb_norm = F.normalize(emb.float(), p=2, dim=-1)
                loss = arcface_loss(emb_norm, labels)
                if ms_loss is not None and ms_miner is not None:
                    mined = ms_miner(emb_norm, labels)
                    loss = loss + 0.3 * ms_loss(emb_norm, labels, mined)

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
            running_loss += float(loss.item())

        avg_loss = running_loss / max(1, len(loader))
        # Evaluate at midpoint and final epoch to maximize GPU training throughput
        mid_epoch = max(1, epochs // 2)
        if epoch == mid_epoch or epoch == epochs:
            ev = evaluate_a1_retrieval(
                make_embed_fn(wrapper, side, mean, std, letterbox, device),
                a1_seen_dir,
                a1_openset_dir,
                use_7view_gallery=True,
            )
            seen_t1 = ev["seen"]["top1"]
            la_t1 = ev["seen"]["lookalike_top1"] or seen_t1
            os_t1 = ev["openset"]["top1"]
            # Harmonic-style selection balancing look-alike + seen + open-set retention
            score = 0.45 * seen_t1 + 0.35 * la_t1 + 0.20 * os_t1
            history.append({
                "epoch": epoch,
                "train_loss": round(avg_loss, 4),
                "seen_top1": seen_t1,
                "lookalike_top1": la_t1,
                "openset_top1": os_t1,
                "unknown_auroc": ev["openset"].get("unknown_auroc"),
                "selection_score": round(score, 4),
            })
            print(
                f"  [{run_name}] Epoch {epoch:02d}/{epochs} loss={avg_loss:.4f} | "
                f"Seen@1={seen_t1:.4f} LA@1={la_t1:.4f} OpenSet@1={os_t1:.4f} AUROC={ev['openset'].get('unknown_auroc')}"
            )
            if score > best_score:
                best_score = score
                best_state = {k: v.detach().cpu().clone() for k, v in wrapper.state_dict().items()}
            # Offline confusion-pair refresh for E5
            if use_ms_loss and ev["seen"]["top_confused_pairs"]:
                top_pairs = [(p["gt_sku"], p["pred_sku"]) for p in ev["seen"]["top_confused_pairs"][:15]]
                sampler.update_confused_pairs(top_pairs)

    if best_state is not None:
        wrapper.load_state_dict(best_state)

    # Merge LoRA weights cleanly back into base vision backbone
    if model_family == "dinov2":
        merged = wrapper.backbone.merge_and_unload()
        final_model: nn.Module = Dinov2ClsWrapper(merged).to(device).eval()
    else:
        merged = wrapper.vision_model.merge_and_unload()
        final_model = Siglip2VisionWrapper(merged).to(device).eval()

    final_eval = evaluate_a1_retrieval(
        make_embed_fn(final_model, side, mean, std, letterbox, device),
        a1_seen_dir,
        a1_openset_dir,
        use_7view_gallery=True,
        return_embeddings=True,
    )
    return final_model, final_eval, history


def export_siglip2_onnx(
    wrapper: Siglip2VisionWrapper,
    out_onnx: Path,
    test_images: list[Image.Image],
) -> dict[str, Any]:
    """Export merged SigLIP2 vision model to FP32 ONNX opset 17 & run parity gate."""
    out_onnx.parent.mkdir(parents=True, exist_ok=True)
    cpu_model = wrapper.cpu().eval()
    dummy = torch.randn(1, 3, 224, 224, dtype=torch.float32)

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

    return verify_embedder_onnx(
        onnx_path=out_onnx,
        pytorch_embed_tensor_fn=pt_tensor_fn,
        test_images=test_images,
        side=224,
        mean=SIGLIP2_MEAN,
        std=SIGLIP2_STD,
        letterbox=True,
        expected_output_name="output",
        expected_dim=768,
        pooling="pooled",
        num_threads=4,
    )


def compute_2d_embedding_projection(
    embs: np.ndarray,
    queries: list[dict[str, Any]],
    target_groups: list[str],
) -> list[dict[str, Any]]:
    """Compute 2D PCA projection for selected look-alike families for visualization."""
    mask = [i for i, q in enumerate(queries) if (q.get("lookalike_group") or "") in target_groups]
    if len(mask) < 4:
        return []
    sub_embs = embs[mask]
    coords = PCA(n_components=2, random_state=42).fit_transform(sub_embs)
    points = []
    for idx_pos, qi in enumerate(mask):
        q = queries[qi]
        points.append({
            "sku": q["product_id"],
            "group": q["lookalike_group"],
            "x": round(float(coords[idx_pos, 0]), 4),
            "y": round(float(coords[idx_pos, 1]), 4),
        })
    return points


def _strip_private(ev: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for split_k, split_v in ev.items():
        out[split_k] = {k: v for k, v in split_v.items() if not k.startswith("_")}
    return out


def run_experiments(
    dataset_root: Path,
    work_dir: Path,
    results_dir: Path,
    epochs: int = 12,
    batches_per_epoch: int = 75,
    stages: set[str] | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    all_stages = {"E0", "E1", "E2", "E3", "E5", "export"}
    active = all_stages if not stages else stages
    embedder_dir = dataset_root / "embedder"
    a1_seen_dir = embedder_dir / "a1_seen"
    a1_openset_dir = embedder_dir / "a1_openset"
    work_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    train_rows = [
        json.loads(line)
        for line in (embedder_dir / "train_manifest.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    out_json = results_dir / "embedder_metrics.json"
    existing: dict[str, Any] = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
    runs: dict[str, Any] = dict(existing.get("runs", {}))
    target_groups = [
        "cocacola_cans",
        "haohao_noodles",
        "omachi_noodles",
        "vinamilk_cartons",
        "energy_drinks_bottle",
        "fish_sauce_bottles",
    ]
    pca_block: dict[str, Any] = dict(existing.get("embedding_2d_pca", {"target_groups": target_groups}))

    def _save_partial() -> None:
        payload = dict(existing)
        payload["seed"] = seed
        payload["runs"] = runs
        payload["embedding_2d_pca"] = pca_block
        out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------
    # E0 (Baseline 1): Frozen DINOv2-small at 112px and 224px
    # ------------------------------------------------------------------
    if "E0" in active:
        print("\n=== [E0] Frozen DINOv2 ViT-S/14 (112px & 224px) ===")
        t0 = time.time()
        dino_frozen = Dinov2ClsWrapper(AutoModel.from_pretrained("facebook/dinov2-small")).to(device).eval()
        e0_112 = evaluate_a1_retrieval(
            make_embed_fn(dino_frozen, 112, IMAGENET_MEAN, IMAGENET_STD, False, device),
            a1_seen_dir,
            a1_openset_dir,
        )
        e0_224 = evaluate_a1_retrieval(
            make_embed_fn(dino_frozen, 224, IMAGENET_MEAN, IMAGENET_STD, False, device),
            a1_seen_dir,
            a1_openset_dir,
        )
        runs["E0_dinov2_frozen_112"] = {
            "model": "facebook/dinov2-small (frozen, 112px stretch, 384-d)",
            "eval": _strip_private(e0_112),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        runs["E0_dinov2_frozen_224"] = {
            "model": "facebook/dinov2-small (frozen, 224px stretch, 384-d)",
            "eval": _strip_private(e0_224),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        print(f"  E0(112): Seen@1={e0_112['seen']['top1']} LA@1={e0_112['seen']['lookalike_top1']} OpenSet@1={e0_112['openset']['top1']} AUROC={e0_112['openset']['unknown_auroc']}")
        print(f"  E0(224): Seen@1={e0_224['seen']['top1']} LA@1={e0_224['seen']['lookalike_top1']} OpenSet@1={e0_224['openset']['top1']} AUROC={e0_224['openset']['unknown_auroc']}")
        del dino_frozen
        torch.cuda.empty_cache()
        _save_partial()

    # ------------------------------------------------------------------
    # E1 (Baseline 2): Frozen SigLIP2 B/16 (224px letterbox, 768-d)
    # ------------------------------------------------------------------
    if "E1" in active:
        print("\n=== [E1] Frozen SigLIP2 B/16 (224px letterbox) ===")
        t0 = time.time()
        siglip_frozen = Siglip2VisionWrapper(
            AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model
        ).to(device).eval()
        e1_ev = evaluate_a1_retrieval(
            make_embed_fn(siglip_frozen, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
            a1_seen_dir,
            a1_openset_dir,
            return_embeddings=True,
        )
        runs["E1_siglip2_frozen_224"] = {
            "model": "google/siglip2-base-patch16-224 (frozen, 224px letterbox, 768-d)",
            "eval": _strip_private(e1_ev),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        print(f"  E1: Seen@1={e1_ev['seen']['top1']} Top5={e1_ev['seen']['top5']} LA@1={e1_ev['seen']['lookalike_top1']} OpenSet@1={e1_ev['openset']['top1']} AUROC={e1_ev['openset']['unknown_auroc']}")
        pca_block["before_E1_frozen_siglip2"] = compute_2d_embedding_projection(
            e1_ev["seen"]["_query_embs"], e1_ev["seen"]["_queries"], target_groups
        )
        del siglip_frozen
        torch.cuda.empty_cache()
        _save_partial()

    # ------------------------------------------------------------------
    # E2 (Tuned Lightweight): DINOv2-small + LoRA + SubCenterArcFace
    # ------------------------------------------------------------------
    if "E2" in active:
        print("\n=== [E2] DINOv2-small + LoRA + SubCenterArcFace ===")
        t0 = time.time()
        e2_model, e2_ev, e2_hist = train_metric_embedder(
            run_name="E2",
            model_family="dinov2",
            use_ms_loss=False,
            embedder_dir=embedder_dir,
            train_rows=train_rows,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            epochs=epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        runs["E2_dinov2_lora_arcface"] = {
            "model": "facebook/dinov2-small + LoRA(r=16,a=32) + SubCenterArcFace(K=3)",
            "eval": _strip_private(e2_ev),
            "history": e2_hist,
            "elapsed_sec": round(time.time() - t0, 1),
        }
        del e2_model
        torch.cuda.empty_cache()
        _save_partial()

    # ------------------------------------------------------------------
    # E3 (Tuned Primary): SigLIP2 + LoRA + MAP head + SubCenterArcFace
    # ------------------------------------------------------------------
    e3_ckpt = work_dir / "e3_siglip2_merged.pt"
    if "E3" in active:
        print("\n=== [E3] SigLIP2-B/16 + LoRA + MAP head + SubCenterArcFace ===")
        t0 = time.time()
        e3_model, e3_ev, e3_hist = train_metric_embedder(
            run_name="E3",
            model_family="siglip2",
            use_ms_loss=False,
            embedder_dir=embedder_dir,
            train_rows=train_rows,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            epochs=epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        runs["E3_siglip2_lora_arcface"] = {
            "model": "google/siglip2-base-patch16-224 + LoRA(r=16,a=32) + MAP + SubCenterArcFace(K=3)",
            "eval": _strip_private(e3_ev),
            "history": e3_hist,
            "elapsed_sec": round(time.time() - t0, 1),
        }
        torch.save(e3_model.state_dict(), e3_ckpt)
        pca_block["after_E3"] = compute_2d_embedding_projection(
            e3_ev["seen"]["_query_embs"], e3_ev["seen"]["_queries"], target_groups
        )
        del e3_model
        torch.cuda.empty_cache()
        _save_partial()

    # ------------------------------------------------------------------
    # E5 (Tuned Hard-Negative): SigLIP2 + LoRA + SubCenterArcFace + 0.3*MSLoss
    # ------------------------------------------------------------------
    e5_ckpt = work_dir / "e5_siglip2_merged.pt"
    e5_model = None
    if "E5" in active:
        print("\n=== [E5] SigLIP2-B/16 + LoRA + SubCenterArcFace + 0.3*MultiSimilarityLoss ===")
        t0 = time.time()
        e5_model, e5_ev, e5_hist = train_metric_embedder(
            run_name="E5",
            model_family="siglip2",
            use_ms_loss=True,
            embedder_dir=embedder_dir,
            train_rows=train_rows,
            a1_seen_dir=a1_seen_dir,
            a1_openset_dir=a1_openset_dir,
            epochs=epochs,
            batches_per_epoch=batches_per_epoch,
            device=device,
            seed=seed,
        )
        runs["E5_siglip2_lora_arcface_ms"] = {
            "model": "google/siglip2-base-patch16-224 + LoRA(r=16,a=32) + MAP + SubCenterArcFace + 0.3*MSLoss",
            "eval": _strip_private(e5_ev),
            "history": e5_hist,
            "elapsed_sec": round(time.time() - t0, 1),
        }
        torch.save(e5_model.state_dict(), e5_ckpt)
        pca_block["after_E5"] = compute_2d_embedding_projection(
            e5_ev["seen"]["_query_embs"], e5_ev["seen"]["_queries"], target_groups
        )
        _save_partial()

    if "export" not in active:
        print(f"\nSaved partial embedder metrics -> {out_json} (stages={sorted(active)})")
        return json.loads(out_json.read_text(encoding="utf-8"))

    # Pick best tuned SigLIP2 model among available checkpoints
    def _rank_key(k: str) -> float:
        ev = runs[k]["eval"]
        return 0.45 * ev["seen"]["top1"] + 0.35 * (ev["seen"]["lookalike_top1"] or 0.0) + 0.20 * ev["openset"]["top1"]

    candidates = [
        k for k in ["E3_siglip2_lora_arcface", "E5_siglip2_lora_arcface_ms"] if k in runs
    ]
    best_key = max(candidates, key=_rank_key)
    if best_key == "E5_siglip2_lora_arcface_ms" and (e5_model is not None or e5_ckpt.exists()):
        if e5_model is not None:
            best_model = e5_model.cpu()
        else:
            best_model = Siglip2VisionWrapper(
                AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model
            )
            best_model.load_state_dict(torch.load(e5_ckpt, map_location="cpu"))
        pca_block["after_best_tuned"] = pca_block.get("after_E5", [])
    else:
        best_model = Siglip2VisionWrapper(
            AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model
        )
        best_model.load_state_dict(torch.load(e3_ckpt if e3_ckpt.exists() else e5_ckpt, map_location="cpu"))
        pca_block["after_best_tuned"] = pca_block.get("after_E3", pca_block.get("after_E5", []))

    best_weights_path = work_dir / "best_embedder_siglip2.pt"
    torch.save(best_model.state_dict(), best_weights_path)

    print(f"\n=== Exporting Best Tuned Embedder ({best_key}) to ONNX opset 17 ===")
    seen_meta = json.loads((a1_seen_dir / "metadata.json").read_text(encoding="utf-8"))
    parity_imgs = [load_cropped_image(a1_seen_dir, q) for q in seen_meta["queries"][:16]]
    onnx_path = work_dir / "exported" / "siglip2_taphoa_tuned.onnx"
    onnx_parity = export_siglip2_onnx(best_model, onnx_path, parity_imgs)
    print(
        f"  ONNX Parity: passed={onnx_parity['parity_gate_passed']} "
        f"min_cos={onnx_parity['min_cosine_sim']} max_diff={onnx_parity['max_abs_diff']} "
        f"cpu_4t={onnx_parity['cpu_4t_mean_ms']}ms size={onnx_parity['size_mb']}MB"
    )

    summary = {
        "seed": seed,
        "best_embedder_key": best_key,
        "best_embedder_weights": str(best_weights_path),
        "best_embedder_onnx": onnx_parity,
        "runs": runs,
        "embedding_2d_pca": pca_block,
    }
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    parity_json = results_dir / "onnx_parity.json"
    parity_payload: dict[str, Any] = {"embedder": onnx_parity}
    det_metrics_path = results_dir / "detector_metrics.json"
    if det_metrics_path.exists():
        det_data = json.loads(det_metrics_path.read_text(encoding="utf-8"))
        parity_payload["detectors"] = {
            k: v["onnx"] for k, v in det_data.get("runs", {}).items() if "onnx" in v
        }
    parity_json.write_text(json.dumps(parity_payload, indent=2), encoding="utf-8")

    print(f"\nSaved embedder metrics -> {out_json} (best: {best_key})")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run taphoa-mini embedder experiments (E0-E5)")
    parser.add_argument("--dataset-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=Path("work/embedder"))
    parser.add_argument("--results-dir", type=Path, default=Path("results"))
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--batches-per-epoch", type=int, default=75)
    parser.add_argument("--stages", type=str, default="all", help="Comma-separated: E0,E1,E2,E3,E5,export or 'all'")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    stages = None if args.stages == "all" else {s.strip() for s in args.stages.split(",") if s.strip()}
    run_experiments(
        dataset_root=args.dataset_root,
        work_dir=args.work_dir,
        results_dir=args.results_dir,
        epochs=args.epochs,
        batches_per_epoch=args.batches_per_epoch,
        stages=stages,
        seed=args.seed,
    )


if __name__ == "__main__":
    main()
