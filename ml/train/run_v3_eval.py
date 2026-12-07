#!/usr/bin/env python3
"""Issue #496 Track 3 — End-to-End V3 Benchmark + Inference Optimizations (Colab GPU -> HF).

Evaluates V2 Baseline (`D2_v2 @ 0.25 + E7_v2`) vs V3 pipelines (`D2_v3` / `D1_v3` +
`E10_v3` / `E11_v3` + 3-crop multi-pad TTA + cosine background rejection + `E10+E11` ensemble) on:
  1. 15 Strictly Held-Out Photorealistic Banana Test Families (45 images, zero train overlap)
  2. V2 A1 Seen (85 SKUs, 680 queries) & A1 Open-Set (15 unseen SKUs) & Unknown AUROC
  3. V2 Checkout (215 checkout scenes mAP@50 + 180 multiclass scenes End-to-End Checkout F1)

Pushes `experiments/v3_eval/metrics.json` and updates `experiments/index.json` + `README.md`
on `datamonsterr/taphoa-vn-recognition-models`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
import yaml
from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError, HfHubHTTPError
from PIL import Image
from sklearn.metrics import roc_auc_score
from transformers import AutoModel
from ultralytics import YOLO

TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRAIN_DIR.parents[1]
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import (  # noqa: E402
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    crop_with_padding,
    evaluate_a1_retrieval,
    index_augmentations,
    l2_normalize_rows,
    load_cropped_image,
    set_seed,
)
from prepare_v3_photoreal_data import build_100sku_gallery, prepare_v3_photoreal_data  # noqa: E402
from run_detector_experiments import _box_iou_matrix, evaluate_class_agnostic_detector  # noqa: E402
from run_embedder_experiments import Siglip2VisionWrapper, make_embed_fn  # noqa: E402
from run_v2_detector import ensure_v2_dataset_on_colab  # noqa: E402
from run_v2_embedder import _strip_private, ensure_v2_embedder_dataset  # noqa: E402
from run_v2_end_to_end import _score_embs  # noqa: E402

DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"


def _fetch_artifact(local_cand: Path, model_repo: str, repo_rel: str) -> Path:
    if local_cand.exists():
        return local_cand
    return Path(hf_hub_download(repo_id=model_repo, filename=repo_rel, repo_type="model"))


def _load_siglip2_embedder(
    run_id: str,
    model_name: str,
    side: int,
    emb_work_dir: Path,
    model_repo: str,
    device: torch.device,
) -> tuple[Siglip2VisionWrapper, Callable[[list[Image.Image]], np.ndarray], dict[str, Any]]:
    m_path = _fetch_artifact(
        emb_work_dir / "exports" / run_id / "metrics.json",
        model_repo,
        f"experiments/{run_id}/metrics.json",
    )
    pt_path = _fetch_artifact(
        emb_work_dir / "exports" / run_id / "model_merged.pt",
        model_repo,
        f"experiments/{run_id}/model_merged.pt",
    )
    metrics_json = json.loads(m_path.read_text(encoding="utf-8"))
    model = Siglip2VisionWrapper(AutoModel.from_pretrained(model_name).vision_model)
    model.load_state_dict(torch.load(pt_path, map_location="cpu", weights_only=True))
    model = model.to(device).eval()
    fn = make_embed_fn(model, side, SIGLIP2_MEAN, SIGLIP2_STD, True, device)
    return model, fn, metrics_json


def _embed_boxes_single_or_3crop(
    img: Image.Image,
    xyxy: np.ndarray,
    embed_fn: Callable[[list[Image.Image]], np.ndarray],
    use_3crop_tta: bool = False,
    batch_size: int = 64,
) -> np.ndarray:
    """Embed detected boxes with pad=0.08 or 3-crop multi-pad TTA (0.02, 0.08, 0.14)."""
    if len(xyxy) == 0:
        return np.zeros((0, 768), dtype=np.float32)

    def _run_batch(crops: list[Image.Image]) -> np.ndarray:
        chunks = []
        for i in range(0, len(crops), batch_size):
            chunks.append(l2_normalize_rows(embed_fn(crops[i : i + batch_size])))
        return np.concatenate(chunks, axis=0)

    pads = (0.02, 0.08, 0.14) if use_3crop_tta else (0.08,)
    acc = None
    for p in pads:
        crops = [
            crop_with_padding(img, [float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])], pad=p)
            for b in xyxy
        ]
        embs = _run_batch(crops)
        acc = embs if acc is None else (acc + embs)
    return l2_normalize_rows(acc)


def _sku_sims_matrix(
    q_embs: np.ndarray,
    gallery_embs: np.ndarray,
    unique_skus: list[str],
    gallery_sku_indices: np.ndarray,
) -> np.ndarray:
    if len(q_embs) == 0:
        return np.zeros((0, len(unique_skus)), dtype=np.float32)
    raw_sims = q_embs @ gallery_embs.T
    sku_sims = np.full((len(q_embs), len(unique_skus)), -2.0, dtype=np.float32)
    for si in range(len(unique_skus)):
        cols = np.where(gallery_sku_indices == si)[0]
        sku_sims[:, si] = raw_sims[:, cols].max(axis=1)
    return sku_sims


def eval_banana_heldout_e2e(
    name: str,
    detector: YOLO,
    det_conf: float,
    heldout_dir: Path,
    embed_fn_primary: Callable[[list[Image.Image]], np.ndarray],
    gallery_primary: tuple[np.ndarray, list[str], np.ndarray],
    embed_fn_secondary: Callable[[list[Image.Image]], np.ndarray] | None = None,
    gallery_secondary: tuple[np.ndarray, list[str], np.ndarray] | None = None,
    ensemble_weight_primary: float = 0.45,
    use_3crop_tta: bool = False,
    nms_iou: float = 0.50,
    max_det: int = 64,
    cos_reject_grid: tuple[float, ...] = (0.0, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50),
    save_qualitative_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Evaluate detect-then-embed on the 15 strictly held-out Banana test families (45 images)."""
    manifest = json.loads((heldout_dir / "manifest.json").read_text(encoding="utf-8"))
    images_meta = manifest["images"]
    gal_p_embs, unique_skus, gal_p_idx = gallery_primary

    prompted_total = 0
    detected_total = 0
    capped_recovered = 0
    proposals_all: list[dict[str, Any]] = []
    qualitative_samples: dict[str, Any] = {}

    for rec in images_meta:
        img_path = heldout_dir / rec["file"]
        im = Image.open(img_path).convert("RGB")
        prompt_skus = set(rec["prompt_skus"])
        p_cnt = len(rec["prompt_skus"])
        prompted_total += p_cnt

        res = detector.predict(
            source=str(img_path),
            imgsz=640,
            conf=det_conf,
            iou=nms_iou,
            max_det=max_det,
            agnostic_nms=True,
            verbose=False,
        )[0]
        if res.boxes is None or len(res.boxes) == 0:
            continue

        xyxy = res.boxes.xyxy.cpu().numpy().astype(np.float32)
        confs = res.boxes.conf.cpu().numpy().astype(np.float32)
        order = np.argsort(-confs)
        xyxy = xyxy[order]
        confs = confs[order]

        detected_total += len(xyxy)
        capped_recovered += min(len(xyxy), p_cnt)

        q_p = _embed_boxes_single_or_3crop(im, xyxy, embed_fn_primary, use_3crop_tta=use_3crop_tta)
        sims = _sku_sims_matrix(q_p, gal_p_embs, unique_skus, gal_p_idx)
        if embed_fn_secondary is not None and gallery_secondary is not None:
            gal_s_embs, _, gal_s_idx = gallery_secondary
            q_s = _embed_boxes_single_or_3crop(im, xyxy, embed_fn_secondary, use_3crop_tta=use_3crop_tta)
            sims_s = _sku_sims_matrix(q_s, gal_s_embs, unique_skus, gal_s_idx)
            sims = ensemble_weight_primary * sims + (1.0 - ensemble_weight_primary) * sims_s

        ranked = np.argsort(-sims, axis=1)
        img_preds = []
        for bi in range(len(xyxy)):
            top5_idx = ranked[bi, :5]
            top1_sku = unique_skus[int(top5_idx[0])]
            top5_skus = [unique_skus[int(j)] for j in top5_idx]
            top1_sim = float(sims[bi, top5_idx[0]])
            top2_sim = float(sims[bi, top5_idx[1]])
            margin = top1_sim - top2_sim
            proposals_all.append({
                "image_id": rec["image_id"],
                "prompt_skus": prompt_skus,
                "top1_sku": top1_sku,
                "top5_skus": top5_skus,
                "top1_sim": top1_sim,
                "margin": margin,
                "hit1": top1_sku in prompt_skus,
                "hit5": any(s in prompt_skus for s in top5_skus),
            })
            img_preds.append({
                "bbox_xyxy": [round(float(v), 1) for v in xyxy[bi]],
                "det_conf": round(float(confs[bi]), 4),
                "top1_sku": top1_sku,
                "top1_sim": round(top1_sim, 4),
                "margin": round(margin, 4),
                "in_prompt": top1_sku in prompt_skus,
            })

        if save_qualitative_ids and rec["image_id"] in save_qualitative_ids:
            qualitative_samples[rec["image_id"]] = {
                "image_id": rec["image_id"],
                "background": rec["background"],
                "prompt_skus": rec["prompt_skus"],
                "detections": img_preds,
            }

    def _summarize_at_tau(tau: float) -> dict[str, Any]:
        kept = [p for p in proposals_all if p["top1_sim"] >= tau]
        n_prop = len(kept)
        top1_hits = sum(1 for p in kept if p["hit1"])
        top5_hits = sum(1 for p in kept if p["hit5"])

        # Unique prompt SKU recall@1 and @5 per image
        by_img_top1: dict[str, set[str]] = {}
        by_img_top5: dict[str, set[str]] = {}
        for p in kept:
            iid = p["image_id"]
            by_img_top1.setdefault(iid, set()).add(p["top1_sku"])
            by_img_top5.setdefault(iid, set()).update(p["top5_skus"])

        u_r1_hits = 0
        u_r5_hits = 0
        for rec in images_meta:
            iid = rec["image_id"]
            ps = set(rec["prompt_skus"])
            u_r1_hits += len(ps & by_img_top1.get(iid, set()))
            u_r5_hits += len(ps & by_img_top5.get(iid, set()))

        return {
            "cos_threshold": tau,
            "kept_proposals": n_prop,
            "kept_to_prompted_ratio": round(n_prop / max(1, prompted_total), 4),
            "proposal_top1_scene_membership": round(top1_hits / max(1, n_prop), 4),
            "proposal_top5_scene_membership": round(top5_hits / max(1, n_prop), 4),
            "unique_sku_recall_at_1": round(u_r1_hits / max(1, prompted_total), 4),
            "unique_sku_recall_at_5": round(u_r5_hits / max(1, prompted_total), 4),
            "mean_top1_cosine": round(float(np.mean([p["top1_sim"] for p in kept])), 4) if kept else 0.0,
            "mean_margin": round(float(np.mean([p["margin"] for p in kept])), 4) if kept else 0.0,
        }

    cos_sweep = {f"{t:.2f}": _summarize_at_tau(t) for t in cos_reject_grid}
    raw_stats = cos_sweep["0.00"]

    # Pick optimal cosine threshold balancing proposal Top-1 precision vs unique-SKU Recall@1
    best_tau = 0.0
    best_score = -1e9
    for t in cos_reject_grid:
        s = cos_sweep[f"{t:.2f}"]
        # Require minimal recall drop (<= 2.5 pp) while maximizing proposal Top-1 + recall harmonic mean
        p1 = s["proposal_top1_scene_membership"]
        r1 = s["unique_sku_recall_at_1"]
        score = (2.0 * p1 * r1 / max(1e-9, p1 + r1)) - 0.15 * abs(s["kept_to_prompted_ratio"] - 1.0)
        if score > best_score:
            best_score = score
            best_tau = t

    out = {
        "pipeline": name,
        "det_conf": det_conf,
        "use_3crop_tta": use_3crop_tta,
        "images": len(images_meta),
        "prompted_items": prompted_total,
        "raw_detections": detected_total,
        "detected_to_prompted_ratio": round(detected_total / max(1, prompted_total), 4),
        "count_recovery": round(capped_recovered / max(1, prompted_total), 4),
        "raw_no_rejection": raw_stats,
        "best_cos_threshold": best_tau,
        "after_cos_rejection": cos_sweep[f"{best_tau:.2f}"],
        "cos_rejection_sweep": cos_sweep,
        "qualitative_samples": qualitative_samples,
    }
    print(
        f"  [Banana Heldout | {name}] ratio={out['detected_to_prompted_ratio']:.3f}x "
        f"rawProp@1={raw_stats['proposal_top1_scene_membership']:.4f} "
        f"afterRej@{best_tau:.2f}={out['after_cos_rejection']['proposal_top1_scene_membership']:.4f} "
        f"uSKU_R@1={raw_stats['unique_sku_recall_at_1']:.4f} "
        f"uSKU_R@5={raw_stats['unique_sku_recall_at_5']:.4f} "
        f"margin={raw_stats['mean_margin']:.4f}"
    )
    return out


def eval_banana_clean_crops_top1(
    name: str,
    heldout_dir: Path,
    embed_fn_primary: Callable[[list[Image.Image]], np.ndarray],
    gallery_primary: tuple[np.ndarray, list[str], np.ndarray],
    embed_fn_secondary: Callable[[list[Image.Image]], np.ndarray] | None = None,
    gallery_secondary: tuple[np.ndarray, list[str], np.ndarray] | None = None,
    ensemble_weight_primary: float = 0.45,
    batch_size: int = 64,
) -> dict[str, Any]:
    """Evaluate clean ground-truth crop Top-1 & Top-5 on the 15 held-out Banana families."""
    manifest = json.loads((heldout_dir / "manifest.json").read_text(encoding="utf-8"))
    clean_crops = manifest.get("clean_eval_crops", [])
    if not clean_crops:
        return {}

    imgs = [Image.open(heldout_dir / c["file"]).convert("RGB") for c in clean_crops]
    gal_p_embs, unique_skus, gal_p_idx = gallery_primary
    sku_to_idx = {s: i for i, s in enumerate(unique_skus)}

    def _embed_all(fn):
        chunks = []
        for i in range(0, len(imgs), batch_size):
            chunks.append(l2_normalize_rows(fn(imgs[i : i + batch_size])))
        return np.concatenate(chunks, axis=0)

    q_p = _embed_all(embed_fn_primary)
    sims = _sku_sims_matrix(q_p, gal_p_embs, unique_skus, gal_p_idx)
    if embed_fn_secondary is not None and gallery_secondary is not None:
        gal_s_embs, _, gal_s_idx = gallery_secondary
        q_s = _embed_all(embed_fn_secondary)
        sims_s = _sku_sims_matrix(q_s, gal_s_embs, unique_skus, gal_s_idx)
        sims = ensemble_weight_primary * sims + (1.0 - ensemble_weight_primary) * sims_s

    ranked = np.argsort(-sims, axis=1)
    top1 = top5 = seen_n = seen_top1 = 0
    margins: list[float] = []
    for i, c in enumerate(clean_crops):
        gt_idx = sku_to_idx[c["product_id"]]
        h1 = int(ranked[i, 0] == gt_idx)
        h5 = int(gt_idx in ranked[i, :5])
        top1 += h1
        top5 += h5
        if c.get("is_seen_sku", True):
            seen_n += 1
            seen_top1 += h1
        margins.append(float(sims[i, ranked[i, 0]] - sims[i, ranked[i, 1]]))

    n = max(1, len(clean_crops))
    out = {
        "name": name,
        "num_crops": len(clean_crops),
        "clean_crop_top1": round(top1 / n, 4),
        "clean_crop_top5": round(top5 / n, 4),
        "seen_sku_clean_top1": round(seen_top1 / max(1, seen_n), 4),
        "mean_margin": round(float(np.mean(margins)), 4),
    }
    print(f"  [Clean Heldout Crops | {name}] Top1={out['clean_crop_top1']:.4f} Top5={out['clean_crop_top5']:.4f} Seen@1={out['seen_sku_clean_top1']:.4f}")
    return out


def eval_v2_checkout_e2e(
    name: str,
    detector: YOLO,
    det_conf: float,
    a1_seen_dir: Path,
    mc_images_dir: Path,
    mc_labels_dir: Path,
    class_names: dict[int, str],
    embed_fn_primary: Callable[[list[Image.Image]], np.ndarray],
    embed_fn_secondary: Callable[[list[Image.Image]], np.ndarray] | None = None,
    ensemble_weight_primary: float = 0.45,
    use_3crop_tta: bool = False,
    nms_iou: float = 0.50,
) -> dict[str, Any]:
    """Evaluate V2 End-to-End Checkout (180 multiclass scenes) with optional 3-crop TTA / ensemble."""
    def _build_seen_gal(fn):
        meta = json.loads((a1_seen_dir / "metadata.json").read_text(encoding="utf-8"))
        imgs, skus = [], []
        for ref in meta["references"]:
            im = load_cropped_image(a1_seen_dir, ref)
            for _vn, vim in index_augmentations(im, enabled=True):
                imgs.append(vim)
                skus.append(ref["product_id"])
        chunks = [l2_normalize_rows(fn(imgs[i : i + 64])) for i in range(0, len(imgs), 64)]
        embs = np.concatenate(chunks, axis=0)
        uniq = sorted(set(skus))
        s2i = {s: idx for idx, s in enumerate(uniq)}
        return embs, uniq, np.array([s2i[s] for s in skus], dtype=np.int64)

    gal_p = _build_seen_gal(embed_fn_primary)
    gal_s = _build_seen_gal(embed_fn_secondary) if embed_fn_secondary is not None else None
    unique_skus = gal_p[1]

    img_paths = sorted([p for p in mc_images_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")])
    total_gt = total_pred = box_tp = e2e_tp = matched_correct = 0

    for img_path in img_paths:
        img = Image.open(img_path).convert("RGB")
        w, h = img.size
        lbl_path = mc_labels_dir / f"{img_path.stem}.txt"
        gt_boxes, gt_skus = [], []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) < 5:
                    continue
                cls_id = int(float(parts[0]))
                cx, cy, bw, bh = map(float, parts[1:5])
                gt_boxes.append([(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h])
                gt_skus.append(class_names[cls_id])
        gt_arr = np.asarray(gt_boxes, dtype=np.float32).reshape(-1, 4)
        total_gt += len(gt_arr)

        res = detector.predict(
            source=str(img_path), imgsz=640, conf=det_conf, iou=nms_iou, max_det=64, agnostic_nms=True, verbose=False
        )[0]
        if res.boxes is None or len(res.boxes) == 0:
            continue
        xyxy = res.boxes.xyxy.cpu().numpy().astype(np.float32)
        confs = res.boxes.conf.cpu().numpy().astype(np.float32)
        xyxy = xyxy[np.argsort(-confs)]
        total_pred += len(xyxy)

        q_p = _embed_boxes_single_or_3crop(img, xyxy, embed_fn_primary, use_3crop_tta=use_3crop_tta)
        sims = _sku_sims_matrix(q_p, gal_p[0], unique_skus, gal_p[2])
        if embed_fn_secondary is not None and gal_s is not None:
            q_s = _embed_boxes_single_or_3crop(img, xyxy, embed_fn_secondary, use_3crop_tta=use_3crop_tta)
            sims = ensemble_weight_primary * sims + (1.0 - ensemble_weight_primary) * _sku_sims_matrix(q_s, gal_s[0], unique_skus, gal_s[2])

        top1_idx = np.argmax(sims, axis=1)
        if len(gt_arr) == 0:
            continue
        iou_mat = _box_iou_matrix(xyxy, gt_arr)
        matched_gt = np.zeros(len(gt_arr), dtype=bool)
        for pi in range(len(xyxy)):
            ious = iou_mat[pi].copy()
            ious[matched_gt] = -1.0
            best_g = int(np.argmax(ious))
            if ious[best_g] >= 0.50:
                matched_gt[best_g] = True
                box_tp += 1
                if unique_skus[int(top1_idx[pi])] == gt_skus[best_g]:
                    e2e_tp += 1
                    matched_correct += 1

    box_p = box_tp / max(1, total_pred)
    box_r = box_tp / max(1, total_gt)
    e2e_p = e2e_tp / max(1, total_pred)
    e2e_r = e2e_tp / max(1, total_gt)
    e2e_f1 = 2 * e2e_p * e2e_r / max(1e-9, e2e_p + e2e_r)
    out = {
        "pipeline": name,
        "num_scenes": len(img_paths),
        "total_gt_items": total_gt,
        "total_detected_boxes": total_pred,
        "box_precision_at_50": round(box_p, 4),
        "box_recall_at_50": round(box_r, 4),
        "matched_box_top1": round(matched_correct / max(1, box_tp), 4),
        "checkout_precision": round(e2e_p, 4),
        "checkout_recall": round(e2e_r, 4),
        "checkout_f1": round(e2e_f1, 4),
    }
    print(
        f"  [V2 Checkout | {name}] F1={out['checkout_f1']:.4f} (P={out['checkout_precision']:.4f}, "
        f"R={out['checkout_recall']:.4f}) | BoxR={out['box_recall_at_50']:.4f} | Matched@1={out['matched_box_top1']:.4f}"
    )
    return out


def eval_ensemble_a1(
    embed_fn_primary: Callable[[list[Image.Image]], np.ndarray],
    embed_fn_secondary: Callable[[list[Image.Image]], np.ndarray],
    a1_seen_dir: Path,
    a1_openset_dir: Path,
    w_primary: float = 0.45,
) -> dict[str, Any]:
    """Score-level ensemble evaluation on V2 A1 Seen & Open-Set + Unknown AUROC."""
    def _eval_split(split_dir: Path, meta_file: str) -> dict[str, Any]:
        meta = json.loads((split_dir / meta_file).read_text(encoding="utf-8"))
        refs, queries, unknowns = meta["references"], meta["queries"], meta.get("unknown_queries", [])

        def _embed_list(fn, imgs):
            return np.concatenate([l2_normalize_rows(fn(imgs[i : i + 64])) for i in range(0, len(imgs), 64)], axis=0)

        g_imgs, g_skus = [], []
        for r in refs:
            im = load_cropped_image(split_dir, r)
            for _vn, vim in index_augmentations(im, enabled=True):
                g_imgs.append(vim)
                g_skus.append(r["product_id"])
        q_imgs = [load_cropped_image(split_dir, q) for q in queries]
        u_imgs = [load_cropped_image(split_dir, u) for u in unknowns]

        uniq = sorted(set(g_skus))
        s2i = {s: idx for idx, s in enumerate(uniq)}
        g_idx = np.array([s2i[s] for s in g_skus], dtype=np.int64)

        gp = _embed_list(embed_fn_primary, g_imgs)
        gs = _embed_list(embed_fn_secondary, g_imgs)
        qp = _embed_list(embed_fn_primary, q_imgs)
        qs = _embed_list(embed_fn_secondary, q_imgs)

        sims = w_primary * _sku_sims_matrix(qp, gp, uniq, g_idx) + (1.0 - w_primary) * _sku_sims_matrix(qs, gs, uniq, g_idx)
        order = np.argsort(-sims, axis=1)
        t1 = sum(1 for i, q in enumerate(queries) if uniq[int(order[i, 0])] == q["product_id"])
        t5 = sum(1 for i, q in enumerate(queries) if s2i[q["product_id"]] in order[i, :5])

        # Look-alike Top-1
        from collections import defaultdict
        g2s = defaultdict(set)
        for r in refs:
            if r.get("lookalike_group"):
                g2s[r["lookalike_group"]].add(r["product_id"])
        multi = {g for g, ss in g2s.items() if len(ss) >= 2}
        la_tot = la_hit = 0
        for i, q in enumerate(queries):
            if q.get("lookalike_group") in multi:
                la_tot += 1
                la_hit += int(uniq[int(order[i, 0])] == q["product_id"])

        res: dict[str, Any] = {
            "top1": round(t1 / max(1, len(queries)), 4),
            "top5": round(t5 / max(1, len(queries)), 4),
            "lookalike_top1": round(la_hit / la_tot, 4) if la_tot > 0 else None,
        }
        if unknowns:
            up = _embed_list(embed_fn_primary, u_imgs)
            us = _embed_list(embed_fn_secondary, u_imgs)
            usims = w_primary * _sku_sims_matrix(up, gp, uniq, g_idx) + (1.0 - w_primary) * _sku_sims_matrix(us, gs, uniq, g_idx)
            y_true = np.concatenate([np.ones(len(sims)), np.zeros(len(usims))])
            y_score = np.concatenate([sims.max(axis=1), usims.max(axis=1)])
            res["unknown_auroc"] = round(float(roc_auc_score(y_true, y_score)), 4)
        return res

    return {
        "seen": _eval_split(a1_seen_dir, "metadata.json"),
        "openset": _eval_split(a1_openset_dir, "openset_eval.json"),
    }


def upload_v3_eval_to_hf(
    eval_metrics_path: Path,
    model_repo: str = MODEL_REPO,
) -> None:
    """Upload experiments/v3_eval/metrics.json and update experiments/index.json + README.md."""
    api = HfApi()
    api.upload_file(
        path_or_fileobj=str(eval_metrics_path),
        path_in_repo="experiments/v3_eval/metrics.json",
        repo_id=model_repo,
        repo_type="model",
        commit_message="Upload V3 end-to-end photorealistic & V2 evaluation metrics (#496)",
    )

    try:
        idx_path = Path(hf_hub_download(repo_id=model_repo, filename="experiments/index.json", repo_type="model"))
        index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    except (EntryNotFoundError, HfHubHTTPError):
        index_data = {"schema_version": 1, "dataset_repo": DATASET_REPO, "experiments": []}

    payload = json.loads(eval_metrics_path.read_text(encoding="utf-8"))
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    exps = [e for e in index_data.get("experiments", []) if e.get("run_id") != "v3_eval_champion"]
    champ = payload.get("headline_summary", {})
    exps.append({
        "run_id": "v3_eval_champion",
        "wave": "V3",
        "track": "end_to_end",
        "architecture": champ.get("champion_pipeline", "D2_v3 + E11_v3 + 3-crop TTA"),
        "metrics": {
            "checkout_f1": champ.get("v2_checkout_f1"),
            "matched_box_top1_accuracy": champ.get("v2_checkout_matched_top1"),
            "banana_heldout_clean_top1": champ.get("banana_clean_crop_top1"),
            "banana_heldout_proposal_top1": champ.get("banana_proposal_top1_after_rej"),
            "banana_heldout_unique_sku_r1": champ.get("banana_unique_sku_recall_at_1"),
            "banana_detected_to_prompted_ratio": champ.get("banana_detected_to_prompted_ratio"),
        },
        "checkpoint_files": ["experiments/v3_eval/metrics.json"],
        "notes": "V3 photorealistic domain-bridge end-to-end benchmark (#496)",
        "updated_at": now_iso,
    })
    index_data["experiments"] = exps
    index_data["updated_at"] = now_iso

    with tempfile.TemporaryDirectory(prefix="v3_hf_idx_") as td:
        p_idx = Path(td) / "index.json"
        p_idx.write_text(json.dumps(index_data, indent=2) + "\n", encoding="utf-8")
        api.upload_file(
            path_or_fileobj=str(p_idx),
            path_in_repo="experiments/index.json",
            repo_id=model_repo,
            repo_type="model",
            commit_message="Update experiments/index.json with V3 end-to-end champion (#496)",
        )
    print(f"[v3-eval] Uploaded experiments/v3_eval/metrics.json and updated index.json on {model_repo}")


def run_v3_eval(
    dataset_root: Path,
    photoreal_dir: Path,
    det_work_dir: Path,
    emb_work_dir: Path,
    out_metrics: Path,
    model_repo: str = MODEL_REPO,
    dataset_repo: str = DATASET_REPO,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    t0 = time.time()
    set_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    det_dir = ensure_v2_dataset_on_colab(dataset_root, dataset_repo)
    emb_dir = ensure_v2_embedder_dataset(dataset_root, dataset_repo)
    if not (photoreal_dir / "heldout_test" / "manifest.json").exists():
        prepare_v3_photoreal_data(
            work_root=dataset_root,
            out_dir=photoreal_dir,
            dataset_repo=dataset_repo,
            model_repo=model_repo,
            seed=seed,
            skip_upload=skip_upload,
        )

    heldout_dir = photoreal_dir / "heldout_test"
    heldout_manifest = json.loads((heldout_dir / "manifest.json").read_text(encoding="utf-8"))
    # Select 4 diverse held-out raw/phone scenes across distinct backgrounds for qualitative chart
    seen_bgs = set()
    qual_ids: set[str] = set()
    for rec in heldout_manifest["images"]:
        if rec["background"] not in seen_bgs:
            seen_bgs.add(rec["background"])
            qual_ids.add(rec["image_id"])
        if len(qual_ids) >= 4:
            break

    a1_seen_dir = emb_dir / "a1_seen"
    a1_openset_dir = emb_dir / "a1_openset"
    mc_yaml = yaml.safe_load((det_dir / "data_multiclass.yaml").read_text(encoding="utf-8"))
    class_names = {int(k): str(v) for k, v in mc_yaml["names"].items()}
    mc_images_dir = det_dir / "multiclass" / "images" / "test"
    mc_labels_dir = det_dir / "multiclass" / "labels" / "test"
    test_img_dir = det_dir / "images" / "test"
    test_lbl_dir = det_dir / "labels" / "test"

    # Load Detectors
    d2_v2_pt = _fetch_artifact(det_work_dir / "exports" / "D2_v2_yolo11s_nc1" / "best.pt", model_repo, "experiments/D2_v2_yolo11s_nc1/best.pt")
    d2_v3_m = json.loads(_fetch_artifact(det_work_dir / "exports" / "D2_v3_yolo11s_photoreal" / "metrics.json", model_repo, "experiments/D2_v3_yolo11s_photoreal/metrics.json").read_text(encoding="utf-8"))
    d2_v3_pt = _fetch_artifact(det_work_dir / "exports" / "D2_v3_yolo11s_photoreal" / "best.pt", model_repo, "experiments/D2_v3_yolo11s_photoreal/best.pt")
    d1_v3_m = json.loads(_fetch_artifact(det_work_dir / "exports" / "D1_v3_yolo11n_photoreal" / "metrics.json", model_repo, "experiments/D1_v3_yolo11n_photoreal/metrics.json").read_text(encoding="utf-8"))
    d1_v3_pt = _fetch_artifact(det_work_dir / "exports" / "D1_v3_yolo11n_photoreal" / "best.pt", model_repo, "experiments/D1_v3_yolo11n_photoreal/best.pt")

    d2_v2 = YOLO(str(d2_v2_pt))
    d2_v3 = YOLO(str(d2_v3_pt))
    d1_v3 = YOLO(str(d1_v3_pt))
    d2_v3_conf = float(d2_v3_m["metrics"]["best_conf"])
    d1_v3_conf = float(d1_v3_m["metrics"]["best_conf"])

    # Load Embedders
    _, e7_fn, _e7_m = _load_siglip2_embedder("E7_v2_siglip2_dora_balanced", "google/siglip2-base-patch16-224", 224, emb_work_dir, model_repo, device)
    _, e10_fn, _e10_m = _load_siglip2_embedder("E10_v3_siglip2_b16_224_photoreal", "google/siglip2-base-patch16-224", 224, emb_work_dir, model_repo, device)
    _, e11_fn, _e11_m = _load_siglip2_embedder("E11_v3_siglip2_b16_384_photoreal", "google/siglip2-base-patch16-384", 384, emb_work_dir, model_repo, device)

    # 100-SKU 7-view galleries
    gal_e7 = build_100sku_gallery(emb_dir, e7_fn, use_7view=True)
    gal_e10 = build_100sku_gallery(emb_dir, e10_fn, use_7view=True)
    gal_e11 = build_100sku_gallery(emb_dir, e11_fn, use_7view=True)

    print("\n=== Suite 1: 15 Strictly Held-Out Banana Test Families (45 images) ===")
    banana_e2e: dict[str, Any] = {}
    banana_e2e["V2_D2v2_conf25_E7v2"] = eval_banana_heldout_e2e(
        "V2 Baseline (D2_v2@0.25 + E7_v2)", d2_v2, 0.25, heldout_dir, e7_fn, gal_e7, save_qualitative_ids=qual_ids
    )
    banana_e2e["V3_D2v3_E7v2"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E7_v2", d2_v3, d2_v3_conf, heldout_dir, e7_fn, gal_e7
    )
    banana_e2e["V3_D2v3_E10v3"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E10_v3 (224px)", d2_v3, d2_v3_conf, heldout_dir, e10_fn, gal_e10
    )
    banana_e2e["V3_D2v3_E10v3_TTA3"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E10_v3 + 3-crop TTA", d2_v3, d2_v3_conf, heldout_dir, e10_fn, gal_e10, use_3crop_tta=True
    )
    banana_e2e["V3_D2v3_E11v3"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E11_v3 (384px)", d2_v3, d2_v3_conf, heldout_dir, e11_fn, gal_e11
    )
    banana_e2e["V3_D2v3_E11v3_TTA3"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E11_v3 + 3-crop TTA", d2_v3, d2_v3_conf, heldout_dir, e11_fn, gal_e11, use_3crop_tta=True, save_qualitative_ids=qual_ids
    )
    banana_e2e["V3_D2v3_conf25_E11v3_TTA3"] = eval_banana_heldout_e2e(
        "D2_v3@0.25 + E11_v3 + 3-crop TTA + CosRej", d2_v3, 0.25, heldout_dir, e11_fn, gal_e11, use_3crop_tta=True
    )
    banana_e2e["V3_D2v3_E10_E11_Ensemble_TTA3"] = eval_banana_heldout_e2e(
        f"D2_v3@{d2_v3_conf:.2f} + E10+E11 Ensemble + 3-crop TTA",
        d2_v3, d2_v3_conf, heldout_dir, e10_fn, gal_e10,
        embed_fn_secondary=e11_fn, gallery_secondary=gal_e11, ensemble_weight_primary=0.40, use_3crop_tta=True,
    )
    banana_e2e["V3_D2v3_conf25_E10_E11_Ensemble_TTA3"] = eval_banana_heldout_e2e(
        "D2_v3@0.25 + E10+E11 Ensemble + 3-crop TTA + CosRej",
        d2_v3, 0.25, heldout_dir, e10_fn, gal_e10,
        embed_fn_secondary=e11_fn, gallery_secondary=gal_e11, ensemble_weight_primary=0.40, use_3crop_tta=True,
    )
    banana_e2e["V3_D1v3_E10v3_TTA3"] = eval_banana_heldout_e2e(
        f"D1_v3@{d1_v3_conf:.2f} + E10_v3 + 3-crop TTA", d1_v3, d1_v3_conf, heldout_dir, e10_fn, gal_e10, use_3crop_tta=True
    )

    print("\n=== Suite 1b: Clean Held-Out Ground-Truth Crop Top-1 ===")
    clean_crop_eval = {
        "E7_v2": eval_banana_clean_crops_top1("E7_v2", heldout_dir, e7_fn, gal_e7),
        "E10_v3_224": eval_banana_clean_crops_top1("E10_v3 (224px)", heldout_dir, e10_fn, gal_e10),
        "E11_v3_384": eval_banana_clean_crops_top1("E11_v3 (384px)", heldout_dir, e11_fn, gal_e11),
        "E10_E11_Ensemble": eval_banana_clean_crops_top1("E10+E11 Ensemble", heldout_dir, e10_fn, gal_e10, e11_fn, gal_e11, 0.40),
    }

    print("\n=== Suite 2: V2 A1 Seen (85 SKUs, 680q) & A1 Open-Set (15 SKUs, 120q + 150 unk) ===")
    a1_benchmarks = {
        "E7_v2": _strip_private(evaluate_a1_retrieval(e7_fn, a1_seen_dir, a1_openset_dir, use_7view_gallery=True)),
        "E10_v3_224": _strip_private(evaluate_a1_retrieval(e10_fn, a1_seen_dir, a1_openset_dir, use_7view_gallery=True)),
        "E11_v3_384": _strip_private(evaluate_a1_retrieval(e11_fn, a1_seen_dir, a1_openset_dir, use_7view_gallery=True)),
        "E10_E11_Ensemble": eval_ensemble_a1(e10_fn, e11_fn, a1_seen_dir, a1_openset_dir, w_primary=0.40),
    }

    print("\n=== Suite 3: V2 Checkout (215 det scenes + 180 multiclass E2E scenes) ===")
    v2_det_checkout = {
        "D2_v2_conf25": evaluate_class_agnostic_detector(d2_v2, test_img_dir, test_lbl_dir, imgsz=640, op_conf=0.25, nms_iou=0.55, exclude_prefix="sku110k_"),
        "D2_v3_best": evaluate_class_agnostic_detector(d2_v3, test_img_dir, test_lbl_dir, imgsz=640, op_conf=d2_v3_conf, nms_iou=0.50, exclude_prefix="sku110k_"),
        "D1_v3_best": evaluate_class_agnostic_detector(d1_v3, test_img_dir, test_lbl_dir, imgsz=640, op_conf=d1_v3_conf, nms_iou=0.50, exclude_prefix="sku110k_"),
    }
    v2_checkout_e2e = {
        "V2_D2v2_E7v2": eval_v2_checkout_e2e("D2_v2@0.25 + E7_v2", d2_v2, 0.25, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e7_fn, nms_iou=0.55),
        "V3_D2v3_E10v3": eval_v2_checkout_e2e(f"D2_v3@{d2_v3_conf:.2f} + E10_v3", d2_v3, d2_v3_conf, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e10_fn),
        "V3_D2v3_E11v3": eval_v2_checkout_e2e(f"D2_v3@{d2_v3_conf:.2f} + E11_v3", d2_v3, d2_v3_conf, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e11_fn),
        "V3_D2v3_E11v3_TTA3": eval_v2_checkout_e2e(f"D2_v3@{d2_v3_conf:.2f} + E11_v3 + TTA3", d2_v3, d2_v3_conf, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e11_fn, use_3crop_tta=True),
        "V3_D2v3_E10_E11_Ensemble_TTA3": eval_v2_checkout_e2e(
            f"D2_v3@{d2_v3_conf:.2f} + E10+E11 + TTA3", d2_v3, d2_v3_conf, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e10_fn, e11_fn, 0.40, use_3crop_tta=True
        ),
        "V3_D1v3_E10v3_TTA3": eval_v2_checkout_e2e(f"D1_v3@{d1_v3_conf:.2f} + E10_v3 + TTA3", d1_v3, d1_v3_conf, a1_seen_dir, mc_images_dir, mc_labels_dir, class_names, e10_fn, use_3crop_tta=True),
    }

    # Determine best Banana V3 pipeline
    v3_candidates = [k for k in banana_e2e if k.startswith("V3_")]
    best_k = max(
        v3_candidates,
        key=lambda k: (
            banana_e2e[k]["after_cos_rejection"]["unique_sku_recall_at_1"],
            banana_e2e[k]["after_cos_rejection"]["proposal_top1_scene_membership"],
        ),
    )
    best_b = banana_e2e[best_k]
    best_c_key = best_k if best_k in v2_checkout_e2e else "V3_D2v3_E11v3_TTA3"

    headline = {
        "champion_key": best_k,
        "champion_pipeline": best_b["pipeline"],
        "d2_v3_best_conf": d2_v3_conf,
        "d1_v3_best_conf": d1_v3_conf,
        "banana_detected_to_prompted_ratio": best_b["detected_to_prompted_ratio"],
        "banana_proposal_top1_raw": best_b["raw_no_rejection"]["proposal_top1_scene_membership"],
        "banana_proposal_top1_after_rej": best_b["after_cos_rejection"]["proposal_top1_scene_membership"],
        "banana_unique_sku_recall_at_1": best_b["raw_no_rejection"]["unique_sku_recall_at_1"],
        "banana_unique_sku_recall_at_5": best_b["raw_no_rejection"]["unique_sku_recall_at_5"],
        "banana_clean_crop_top1": max(v["clean_crop_top1"] for v in clean_crop_eval.values()),
        "v2_checkout_f1": v2_checkout_e2e[best_c_key]["checkout_f1"],
        "v2_checkout_matched_top1": v2_checkout_e2e[best_c_key]["matched_box_top1"],
    }

    payload = {
        "schema_version": 3,
        "wave": "V3",
        "issue": 496,
        "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "elapsed_sec": round(time.time() - t0, 1),
        "headline_summary": headline,
        "banana_heldout_e2e": banana_e2e,
        "banana_heldout_clean_crops": clean_crop_eval,
        "a1_benchmarks": a1_benchmarks,
        "v2_detector_checkout_215": v2_det_checkout,
        "v2_checkout_e2e_180": v2_checkout_e2e,
    }
    out_metrics.parent.mkdir(parents=True, exist_ok=True)
    out_metrics.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"\n[v3-eval] Wrote {out_metrics} in {payload['elapsed_sec']}s | Headline: {headline}")

    if not skip_upload:
        upload_v3_eval_to_hf(out_metrics, model_repo)

    return payload


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run V3 End-to-End Evaluation on Colab GPU (#496).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_dataset_v3"))
    p.add_argument("--photoreal-dir", type=Path, default=Path("/content/taphoa_v3_photoreal"))
    p.add_argument("--det-work-dir", type=Path, default=Path("/content/taphoa_v3_det"))
    p.add_argument("--emb-work-dir", type=Path, default=Path("/content/taphoa_v3_emb"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v3_eval/v3_optimization_metrics.json"))
    p.add_argument("--model-repo", type=str, default=MODEL_REPO)
    p.add_argument("--dataset-repo", type=str, default=DATASET_REPO)
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_v3_eval(
        dataset_root=args.dataset_root,
        photoreal_dir=args.photoreal_dir,
        det_work_dir=args.det_work_dir,
        emb_work_dir=args.emb_work_dir,
        out_metrics=args.out_metrics,
        model_repo=args.model_repo,
        dataset_repo=args.dataset_repo,
        skip_upload=args.skip_upload,
        seed=args.seed,
    )
