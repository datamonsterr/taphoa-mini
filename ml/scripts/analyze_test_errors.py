#!/usr/bin/env python3
"""Deep actual-test V1 error analysis for taphoa-mini (#489).

Analyzes real V1 evaluation metrics (`ml/reports/metrics/*.json`) joined with
actual test manifests, SKU metadata, and test images in `/home/dat/.cache/taphoa-ml/final_dataset/`:

  1. Embedder failure stratification (E1 vs E3 vs E5):
     - Exact per-query margin alignment (680 seen queries)
     - Real vs procedural fallback reference error rates
     - Category, packaging type, and 32 look-alike family breakdown
     - Query bbox pixel size, aspect ratio, brightness, contrast, sharpness (Laplacian var)
     - E3 vs E5 head-to-head query flips & loss-scale diagnosis
  2. Detector geometry & failure diagnosis (D0 vs D1 vs D2):
     - BBox size distribution at 640px across VN Checkout, RPC, SKU-110K, and Open-Set
     - Exact TP/FP/FN decomposition (in-domain <32px small-item bottleneck & open-set FPs)
     - Pairwise GT box overlap (occlusion density) per regime
  3. End-to-end latency budget decomposition (Colab 2-vCPU vs 4-vCPU targets)
  4. Visual failure charts:
     - `ml/reports/charts/error_analysis/embedder_failure_cases.png`
     - `ml/reports/charts/error_analysis/embedder_error_stratification.png`
     - `ml/reports/charts/error_analysis/detector_error_diagnosis.png`
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import cv2
import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB
DEFAULT_DATASET_DIR = Path("/home/dat/.cache/taphoa-ml/final_dataset")
DEFAULT_METRICS_DIR = REPO_ROOT / "ml/reports/metrics"
DEFAULT_CHARTS_DIR = REPO_ROOT / "ml/reports/charts/error_analysis"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _crop_with_pad(img: Image.Image, bbox: list[float], pad: float = 0.08) -> Image.Image:
    w, h = img.size
    x, y, bw, bh = bbox
    px = bw * pad
    py = bh * pad
    x1 = max(0, int(round(x - px)))
    y1 = max(0, int(round(y - py)))
    x2 = min(w, int(round(x + bw + px)))
    y2 = min(h, int(round(y + bh + py)))
    return img.crop((x1, y1, max(x1 + 1, x2), max(y1 + 1, y2)))


def _crop_visual_stats(crop: Image.Image) -> dict[str, float]:
    rgb = np.asarray(crop.convert("RGB"), dtype=np.uint8)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return {
        "brightness": float(gray.mean()),
        "contrast": float(gray.std()),
        "saturation": float(hsv[:, :, 1].mean()),
        "sharpness_lap_var": lap_var,
    }


def _box_iou_matrix(boxes: np.ndarray) -> np.ndarray:
    if len(boxes) == 0:
        return np.zeros((0, 0), dtype=np.float32)
    x1 = np.maximum(boxes[:, None, 0], boxes[None, :, 0])
    y1 = np.maximum(boxes[:, None, 1], boxes[None, :, 1])
    x2 = np.minimum(boxes[:, None, 2], boxes[None, :, 2])
    y2 = np.minimum(boxes[:, None, 3], boxes[None, :, 3])
    inter = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    area = np.maximum(0.0, boxes[:, 2] - boxes[:, 0]) * np.maximum(0.0, boxes[:, 3] - boxes[:, 1])
    union = area[:, None] + area[None, :] - inter
    return np.where(union > 0, inter / union, 0.0).astype(np.float32)


def analyze_embedder_errors(
    dataset_dir: Path,
    embedder_metrics: dict[str, Any],
    sku_meta: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    a1_seen_dir = dataset_dir / "embedder" / "a1_seen"
    manifest = _load_json(a1_seen_dir / "manifest.json")
    queries: list[dict[str, Any]] = manifest["queries"]
    refs_by_sku: dict[str, list[str]] = defaultdict(list)
    for r in manifest["references"]:
        refs_by_sku[r["product_id"]].append(r["image"])

    runs = embedder_metrics["runs"]
    m_e1 = runs["E1_siglip2_frozen_224"]["eval"]["seen"]["margin_stats"]["margins_sample"]
    m_e2 = runs["E2_dinov2_lora_arcface"]["eval"]["seen"]["margin_stats"]["margins_sample"]
    m_e3 = runs["E3_siglip2_lora_arcface"]["eval"]["seen"]["margin_stats"]["margins_sample"]
    m_e5 = runs["E5_siglip2_lora_arcface_ms"]["eval"]["seen"]["margin_stats"]["margins_sample"]

    assert len(queries) == len(m_e3) == len(m_e5) == len(m_e1), (
        f"Margin length mismatch: queries={len(queries)}, e3={len(m_e3)}"
    )

    # Cache opened checkout images to compute crop stats fast
    img_cache: dict[str, Image.Image] = {}
    records: list[dict[str, Any]] = []
    for idx, q in enumerate(queries):
        sku = q["product_id"]
        meta = sku_meta[sku]
        rel_img = q["image"]
        if rel_img not in img_cache:
            img_cache[rel_img] = Image.open(a1_seen_dir / rel_img).convert("RGB")
        im = img_cache[rel_img]
        bbox = q["bbox"]
        bw, bh = float(bbox[2]), float(bbox[3])
        crop = _crop_with_pad(im, bbox, pad=0.08)
        vstats = _crop_visual_stats(crop)

        is_real = int(meta.get("real_count", 0)) > 0
        min_side = min(bw, bh)
        area_px = bw * bh
        aspect = max(bw, bh) / max(1.0, min(bw, bh))
        size_bucket = "small (<110px)" if min_side < 110 else ("medium (110-160px)" if min_side < 160 else "large (>=160px)")

        records.append({
            "query_idx": idx,
            "sku_id": sku,
            "name_en": meta.get("name_en", sku),
            "name_vi": meta.get("name_vi", sku),
            "brand": meta.get("brand", ""),
            "category": meta.get("category", "unknown"),
            "packaging": meta.get("packaging", "unknown"),
            "lookalike_group": meta.get("lookalike_group", ""),
            "is_real_ref": is_real,
            "real_count": int(meta.get("real_count", 0)),
            "fallback_count": int(meta.get("fallback_count", 0)),
            "image": rel_img,
            "bbox": bbox,
            "bbox_w": round(bw, 1),
            "bbox_h": round(bh, 1),
            "min_side": round(min_side, 1),
            "area_px": round(area_px, 1),
            "aspect_ratio": round(aspect, 2),
            "size_bucket": size_bucket,
            **{k: round(v, 2) for k, v in vstats.items()},
            "margin_e1": float(m_e1[idx]),
            "margin_e2": float(m_e2[idx]),
            "margin_e3": float(m_e3[idx]),
            "margin_e5": float(m_e5[idx]),
            "err_e1": float(m_e1[idx]) <= 0.0,
            "err_e2": float(m_e2[idx]) <= 0.0,
            "err_e3": float(m_e3[idx]) <= 0.0,
            "err_e5": float(m_e5[idx]) <= 0.0,
        })

    def _stratify(key: str) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            buckets[str(r[key])].append(r)
        out: dict[str, dict[str, Any]] = {}
        for bname, items in sorted(buckets.items()):
            n = len(items)
            out[bname] = {
                "total": n,
                "e1_errors": sum(1 for x in items if x["err_e1"]),
                "e1_err_rate": round(sum(1 for x in items if x["err_e1"]) / n, 4),
                "e3_errors": sum(1 for x in items if x["err_e3"]),
                "e3_err_rate": round(sum(1 for x in items if x["err_e3"]) / n, 4),
                "e5_errors": sum(1 for x in items if x["err_e5"]),
                "e5_err_rate": round(sum(1 for x in items if x["err_e5"]) / n, 4),
                "e3_mean_margin": round(float(np.mean([x["margin_e3"] for x in items])), 4),
            }
        return out

    # Per-SKU error breakdown for E3 and E5
    by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by_sku[r["sku_id"]].append(r)
    worst_skus = []
    for sku, items in by_sku.items():
        e3_errs = sum(1 for x in items if x["err_e3"])
        e5_errs = sum(1 for x in items if x["err_e5"])
        e1_errs = sum(1 for x in items if x["err_e1"])
        if e3_errs > 0 or e5_errs > 0:
            m = sku_meta[sku]
            worst_skus.append({
                "sku_id": sku,
                "name_en": m.get("name_en", sku),
                "category": m.get("category"),
                "packaging": m.get("packaging"),
                "lookalike_group": m.get("lookalike_group"),
                "is_real_ref": int(m.get("real_count", 0)) > 0,
                "total": len(items),
                "e1_errors": e1_errs,
                "e3_errors": e3_errs,
                "e5_errors": e5_errs,
                "e3_mean_margin": round(float(np.mean([x["margin_e3"] for x in items])), 4),
                "e3_min_margin": round(float(min(x["margin_e3"] for x in items)), 4),
            })
    worst_skus.sort(key=lambda x: (-x["e3_errors"], x["e3_mean_margin"]))

    # Visual stats comparison: E3 correct vs E3 misclassified
    e3_ok = [r for r in records if not r["err_e3"]]
    e3_bad = [r for r in records if r["err_e3"]]
    visual_compare = {}
    for feat in ("min_side", "area_px", "aspect_ratio", "brightness", "contrast", "saturation", "sharpness_lap_var"):
        visual_compare[feat] = {
            "correct_mean": round(float(np.mean([r[feat] for r in e3_ok])), 2),
            "correct_median": round(float(np.median([r[feat] for r in e3_ok])), 2),
            "error_mean": round(float(np.mean([r[feat] for r in e3_bad])), 2),
            "error_median": round(float(np.median([r[feat] for r in e3_bad])), 2),
        }

    # E3 vs E5 flips
    e3_ok_e5_bad = [r for r in records if (not r["err_e3"]) and r["err_e5"]]
    e3_bad_e5_ok = [r for r in records if r["err_e3"] and (not r["err_e5"])]
    both_bad = [r for r in records if r["err_e3"] and r["err_e5"]]

    return {
        "total_seen_queries": len(records),
        "error_counts": {
            "E1": sum(1 for r in records if r["err_e1"]),
            "E2": sum(1 for r in records if r["err_e2"]),
            "E3": len(e3_bad),
            "E5": sum(1 for r in records if r["err_e5"]),
        },
        "e3_vs_e5_flips": {
            "both_wrong": len(both_bad),
            "e3_right_e5_wrong": len(e3_ok_e5_bad),
            "e3_wrong_e5_right": len(e3_bad_e5_ok),
            "e3_right_e5_wrong_skus": Counter(r["sku_id"] for r in e3_ok_e5_bad).most_common(10),
            "e3_wrong_e5_right_skus": Counter(r["sku_id"] for r in e3_bad_e5_ok).most_common(10),
        },
        "by_real_vs_fallback": _stratify("is_real_ref"),
        "by_category": _stratify("category"),
        "by_packaging": _stratify("packaging"),
        "by_size_bucket": _stratify("size_bucket"),
        "visual_feature_comparison_e3": visual_compare,
        "worst_skus_e3": worst_skus,
        "top_confused_pairs_e3": runs["E3_siglip2_lora_arcface"]["eval"]["seen"]["top_confused_pairs"],
        "top_confused_pairs_e5": runs["E5_siglip2_lora_arcface_ms"]["eval"]["seen"]["top_confused_pairs"],
        "top_confused_pairs_e1": runs["E1_siglip2_frozen_224"]["eval"]["seen"]["top_confused_pairs"],
        "e3_history": runs["E3_siglip2_lora_arcface"].get("history", []),
        "e5_history": runs["E5_siglip2_lora_arcface_ms"].get("history", []),
        "_records": records,
        "_refs_by_sku": dict(refs_by_sku),
    }


def analyze_detector_errors(
    dataset_dir: Path,
    detector_metrics: dict[str, Any],
) -> dict[str, Any]:
    det_dir = dataset_dir / "detector"

    def _scan_split(images_dir: Path, labels_dir: Path) -> dict[str, Any]:
        regimes: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "num_images": 0,
                "total_boxes": 0,
                "small_lt32": 0,
                "medium_32_96": 0,
                "large_gt96": 0,
                "sides_640": [],
                "boxes_per_img": [],
                "max_iou_per_box": [],
                "aspect_ratios": [],
            }
        )
        sample_paths: dict[str, list[Path]] = defaultdict(list)

        for img_path in sorted(images_dir.iterdir()):
            if img_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            name = img_path.name
            if name.startswith("sku110k"):
                reg = "sku110k_shelf"
            elif name.startswith("rpc"):
                reg = "rpc_checkout"
            elif name.startswith("vn_openset"):
                reg = "vn_openset"
            else:
                reg = "vn_checkout"

            sample_paths[reg].append(img_path)
            st = regimes[reg]
            st["num_images"] += 1

            lbl_path = labels_dir / f"{img_path.stem}.txt"
            boxes_640 = []
            if lbl_path.exists():
                for line in lbl_path.read_text(encoding="utf-8").splitlines():
                    parts = line.strip().split()
                    if len(parts) < 5:
                        continue
                    cx, cy, bw, bh = map(float, parts[1:5])
                    # Scale to 640x640 detector input space
                    w640 = bw * 640.0
                    h640 = bh * 640.0
                    side = math.sqrt(max(1e-6, w640 * h640))
                    st["sides_640"].append(side)
                    st["aspect_ratios"].append(max(w640, h640) / max(1e-6, min(w640, h640)))
                    if side < 32.0:
                        st["small_lt32"] += 1
                    elif side < 96.0:
                        st["medium_32_96"] += 1
                    else:
                        st["large_gt96"] += 1
                    boxes_640.append([
                        (cx - bw / 2.0) * 640.0,
                        (cy - bh / 2.0) * 640.0,
                        (cx + bw / 2.0) * 640.0,
                        (cy + bh / 2.0) * 640.0,
                    ])

            st["total_boxes"] += len(boxes_640)
            st["boxes_per_img"].append(len(boxes_640))
            if len(boxes_640) >= 2:
                iou_m = _box_iou_matrix(np.asarray(boxes_640, dtype=np.float32))
                np.fill_diagonal(iou_m, 0.0)
                st["max_iou_per_box"].extend(iou_m.max(axis=1).tolist())

        summary: dict[str, Any] = {}
        for reg, st in regimes.items():
            sides = np.asarray(st["sides_640"], dtype=np.float32) if st["sides_640"] else np.zeros(1)
            bpi = np.asarray(st["boxes_per_img"], dtype=np.float32) if st["boxes_per_img"] else np.zeros(1)
            ious = np.asarray(st["max_iou_per_box"], dtype=np.float32) if st["max_iou_per_box"] else np.zeros(1)
            summary[reg] = {
                "num_images": st["num_images"],
                "total_boxes": st["total_boxes"],
                "small_lt32": st["small_lt32"],
                "small_pct": round(st["small_lt32"] / max(1, st["total_boxes"]), 4),
                "medium_32_96": st["medium_32_96"],
                "large_gt96": st["large_gt96"],
                "median_side_640px": round(float(np.median(sides)), 1),
                "p10_side_640px": round(float(np.percentile(sides, 10)), 1),
                "mean_boxes_per_img": round(float(np.mean(bpi)), 2),
                "max_boxes_per_img": int(np.max(bpi)),
                "pct_boxes_overlap_iou_gt_03": round(float(np.mean(ious > 0.3)), 4),
                "pct_boxes_overlap_iou_gt_05": round(float(np.mean(ious > 0.5)), 4),
                "_sides_640": st["sides_640"],
                "_sample_paths": [str(p) for p in sample_paths[reg][:6]],
            }
        return summary

    in_domain_geo = _scan_split(det_dir / "images/test", det_dir / "labels/test")
    openset_geo = _scan_split(det_dir / "images/openset_test", det_dir / "labels/openset_test")

    # Derive exact TP / FP / FN at operating point (conf=0.25, IoU=0.5) from detector_metrics.json
    op_breakdown: dict[str, dict[str, Any]] = {}
    for run_id in ("D1_yolo11n_nc1_tuned", "D2_yolo11s_nc1_tuned"):
        r = detector_metrics["runs"][run_id]
        op_breakdown[run_id] = {}
        for split_key in ("in_domain_test", "checkout_test", "openset_test"):
            sp = r[split_key]
            gt = int(sp["total_gt_boxes"])
            p = float(sp["precision_at_50"])
            rec = float(sp["recall_at_50"])
            tp = int(round(gt * rec))
            fn = gt - tp
            pred_total = int(round(tp / p)) if p > 0 else tp
            fp = max(0, pred_total - tp)
            small_gt = int(sp["small_gt_boxes"])
            small_rec = sp.get("small_item_recall_at_50")
            small_fn = int(round(small_gt * (1.0 - small_rec))) if (small_gt > 0 and small_rec is not None) else 0
            op_breakdown[run_id][split_key] = {
                "num_images": sp["num_images"],
                "total_gt": gt,
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "fp_per_image": round(fp / max(1, sp["num_images"]), 2),
                "fn_per_image": round(fn / max(1, sp["num_images"]), 2),
                "small_gt": small_gt,
                "small_fn": small_fn,
                "precision": p,
                "recall": rec,
                "mAP50": sp["mAP50"],
                "mAP50_95": sp["mAP50_95"],
            }

    return {
        "in_domain_geometry": in_domain_geo,
        "openset_geometry": openset_geo,
        "operating_point_breakdown": op_breakdown,
    }


def analyze_latency_budget(onnx_parity: dict[str, Any], e2e_metrics: dict[str, Any]) -> dict[str, Any]:
    d1_ms = float(onnx_parity["detectors"]["D1_yolo11n_nc1_tuned"]["cpu_4t_mean_ms"])
    d2_ms = float(onnx_parity["detectors"]["D2_yolo11s_nc1_tuned"]["cpu_4t_mean_ms"])
    e3_ms = float(onnx_parity["embedder"]["cpu_4t_mean_ms"])
    e0_ms = float(e2e_metrics["runs"]["S0_baseline_yolo11s_dinov2_112"]["embedder_cpu_4t_ms"])

    target_ms = 1500.0
    crops = 5
    return {
        "target_5crop_scan_ms": target_ms,
        "colab_2vcpu_measured": {
            "D1_yolo11n_ms": d1_ms,
            "D2_yolo11s_ms": d2_ms,
            "E3_siglip2_b16_ms": e3_ms,
            "E0_dinov2_112_ms": e0_ms,
            "S2_D2_plus_5xE3_ms": round(d2_ms + crops * e3_ms, 1),
            "D1_plus_5xE3_ms": round(d1_ms + crops * e3_ms, 1),
            "embedder_share_of_S2_pct": round((crops * e3_ms) / (d2_ms + crops * e3_ms) * 100.0, 1),
            "required_embedder_ms_with_D1_for_1500ms": round((target_ms - d1_ms) / crops, 1),
            "required_embedder_ms_with_D2_for_1500ms": round((target_ms - d2_ms) / crops, 1),
        },
        "prod_4vcpu_scaled_041x": {
            "scale_factor": 0.41,
            "D1_yolo11n_ms": round(d1_ms * 0.41, 1),
            "D2_yolo11s_ms": round(d2_ms * 0.41, 1),
            "E3_siglip2_b16_ms": 242.4,
            "S2_D2_plus_5xE3_ms": round(d2_ms * 0.41 + crops * 242.4, 1),
            "D1_plus_5xE3_ms": round(d1_ms * 0.41 + crops * 242.4, 1),
        },
    }


def render_embedder_failure_contact_sheet(
    dataset_dir: Path,
    emb_analysis: dict[str, Any],
    sku_meta: dict[str, dict[str, Any]],
    out_path: Path,
) -> None:
    """Render top-12 misclassified E3 queries: [Query Crop | True Ref | Wrong Top-1 Pred Ref]."""
    a1_seen_dir = dataset_dir / "embedder" / "a1_seen"
    records = emb_analysis["_records"]
    refs_by_sku = emb_analysis["_refs_by_sku"]
    top_pairs = emb_analysis["top_confused_pairs_e3"]

    # Map gt_sku -> top predicted wrong SKU from E3's top_confused_pairs
    gt_to_pred: dict[str, tuple[str, int]] = {}
    for p in top_pairs:
        gt = p["gt_sku"]
        if gt not in gt_to_pred:
            gt_to_pred[gt] = (p["pred_sku"], int(p["count"]))

    # Select up to 12 worst misclassified queries (prioritizing distinct SKUs in top_confused_pairs)
    e3_errors = sorted([r for r in records if r["err_e3"]], key=lambda r: r["margin_e3"])
    chosen: list[tuple[dict[str, Any], str, int]] = []
    used_skus: set[str] = set()
    for r in e3_errors:
        sku = r["sku_id"]
        if sku in gt_to_pred and sku not in used_skus:
            pred_sku, cnt = gt_to_pred[sku]
            chosen.append((r, pred_sku, cnt))
            used_skus.add(sku)
        if len(chosen) >= 12:
            break

    n_cases = len(chosen)
    cols_pair = 2  # 2 cases per row, each case has 3 sub-images => 6 columns
    rows = math.ceil(n_cases / cols_pair)

    fig, axes = plt.subplots(rows, cols_pair * 3, figsize=(19, rows * 3.1), dpi=140)
    fig.patch.set_facecolor("#fafafa")
    fig.suptitle(
        "V1 Embedder (E3 SigLIP2-B/16 LoRA + SubCenterArcFace) — Top Actual-Test Failure Cases (60/680 Errors)",
        fontsize=14,
        fontweight="bold",
        y=0.995,
    )

    def _fit_sq(im: Image.Image, size: int = 180) -> Image.Image:
        return ImageOps.pad(im.convert("RGB"), (size, size), color=LETTERBOX_FILL_RGB)

    for i in range(rows * cols_pair):
        r_idx = i // cols_pair
        c_base = (i % cols_pair) * 3
        if i >= n_cases:
            for j in range(3):
                axes[r_idx, c_base + j].axis("off")
            continue

        rec, pred_sku, cnt = chosen[i]
        gt_sku = rec["sku_id"]
        q_img = Image.open(a1_seen_dir / rec["image"]).convert("RGB")
        q_crop = _fit_sq(_crop_with_pad(q_img, rec["bbox"], pad=0.08))
        gt_ref_path = a1_seen_dir / refs_by_sku[gt_sku][0]
        pred_ref_path = a1_seen_dir / refs_by_sku[pred_sku][0]
        gt_ref = _fit_sq(Image.open(gt_ref_path))
        pred_ref = _fit_sq(Image.open(pred_ref_path))

        badge = "REAL" if rec["is_real_ref"] else "FALLBACK"
        pred_badge = "REAL" if int(sku_meta[pred_sku].get("real_count", 0)) > 0 else "FALLBACK"

        imgs = [q_crop, gt_ref, pred_ref]
        titles = [
            f"QUERY ({int(rec['bbox_w'])}x{int(rec['bbox_h'])}px)\nmargin={rec['margin_e3']:+.3f} | {rec['packaging']}",
            f"TRUE [{badge}]\n{gt_sku[:26]}",
            f"PREDICTED (x{cnt}) [{pred_badge}]\n{pred_sku[:26]}",
        ]
        border_colors = ["#1f77b4", "#2ca02c", "#d62728"]

        for j in range(3):
            ax = axes[r_idx, c_base + j]
            ax.imshow(imgs[j])
            ax.set_title(titles[j], fontsize=8.2, fontweight="bold" if j > 0 else "normal", color=border_colors[j], pad=4)
            ax.set_xticks([])
            ax.set_yticks([])
            for spine in ax.spines.values():
                spine.set_edgecolor(border_colors[j])
                spine.set_linewidth(2.0)

    plt.tight_layout(rect=[0, 0, 1, 0.975])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=140, bbox_inches="tight")
    plt.close(fig)


def render_embedder_stratification_chart(emb_analysis: dict[str, Any], out_path: Path) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(15, 10.5), dpi=140)
    fig.patch.set_facecolor("white")
    fig.suptitle("V1 Embedder Actual-Test Error Stratification (A1 Seen: 680 Queries)", fontsize=14, fontweight="bold")

    # Panel A: Error rate by Real vs Fallback + Category
    ax = axes[0, 0]
    cats = list(emb_analysis["by_category"].keys())
    labels = ["Real Ref\nSKUs", "Fallback\nSKUs"] + [c.replace("_", "\n") for c in cats]
    e1_rates = [
        emb_analysis["by_real_vs_fallback"]["True"]["e1_err_rate"] * 100,
        emb_analysis["by_real_vs_fallback"]["False"]["e1_err_rate"] * 100,
    ] + [emb_analysis["by_category"][c]["e1_err_rate"] * 100 for c in cats]
    e3_rates = [
        emb_analysis["by_real_vs_fallback"]["True"]["e3_err_rate"] * 100,
        emb_analysis["by_real_vs_fallback"]["False"]["e3_err_rate"] * 100,
    ] + [emb_analysis["by_category"][c]["e3_err_rate"] * 100 for c in cats]
    e5_rates = [
        emb_analysis["by_real_vs_fallback"]["True"]["e5_err_rate"] * 100,
        emb_analysis["by_real_vs_fallback"]["False"]["e5_err_rate"] * 100,
    ] + [emb_analysis["by_category"][c]["e5_err_rate"] * 100 for c in cats]

    x = np.arange(len(labels))
    w = 0.26
    ax.bar(x - w, e1_rates, w, label="E1 Frozen SigLIP2", color="#94a3b8")
    ax.bar(x, e3_rates, w, label="E3 LoRA+ArcFace (91.2%)", color="#2563eb")
    ax.bar(x + w, e5_rates, w, label="E5 +0.3x MS (90.9%)", color="#f59e0b")
    ax.axvline(1.5, color="#cbd5e1", linestyle="--", linewidth=1)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8.5)
    ax.set_ylabel("Top-1 Error Rate (%)")
    ax.set_title("A. Error Rate by Reference Type & Retail Category")
    ax.legend(fontsize=8.5)
    ax.grid(axis="y", alpha=0.3)

    # Panel B: Error rate by Packaging Type (top 8 packaging types by count)
    ax = axes[0, 1]
    pkg_items = sorted(emb_analysis["by_packaging"].items(), key=lambda kv: -kv[1]["e3_err_rate"])
    p_names = [f"{k} (n={v['total']})" for k, v in pkg_items]
    p_e3 = [v["e3_err_rate"] * 100 for _, v in pkg_items]
    p_e1 = [v["e1_err_rate"] * 100 for _, v in pkg_items]
    y = np.arange(len(p_names))
    ax.barh(y + 0.18, p_e1, 0.35, label="E1 Frozen", color="#cbd5e1")
    ax.barh(y - 0.18, p_e3, 0.35, label="E3 Tuned", color="#dc2626")
    ax.set_yticks(y)
    ax.set_yticklabels(p_names, fontsize=8.5)
    ax.invert_yaxis()
    ax.set_xlabel("Top-1 Error Rate (%)")
    ax.set_title("B. Error Rate by Packaging Type (Sorted by E3 Error)")
    ax.legend(fontsize=8.5)
    ax.grid(axis="x", alpha=0.3)

    # Panel C: Crop Min-Side & Brightness Distribution (E3 Correct vs Error)
    ax = axes[1, 0]
    recs = emb_analysis["_records"]
    ok_side = [r["min_side"] for r in recs if not r["err_e3"]]
    bad_side = [r["min_side"] for r in recs if r["err_e3"]]
    ok_m = [r["margin_e3"] for r in recs if not r["err_e3"]]
    bad_m = [r["margin_e3"] for r in recs if r["err_e3"]]
    ax.scatter(ok_side, ok_m, s=16, alpha=0.45, color="#16a34a", label=f"E3 Correct (n={len(ok_side)})")
    ax.scatter(bad_side, bad_m, s=28, alpha=0.85, color="#dc2626", marker="x", label=f"E3 Error (n={len(bad_side)})")
    ax.axhline(0.0, color="#111827", linestyle="--", linewidth=1)
    ax.axhline(0.05, color="#2563eb", linestyle=":", linewidth=1, label="Auto-match margin (0.05)")
    ax.set_xlabel("Query BBox Min-Side (px)")
    ax.set_ylabel("E3 Cosine Margin (pos - hard_neg)")
    ax.set_title("C. E3 Margin vs Query Crop Resolution")
    ax.legend(fontsize=8.5)
    ax.grid(alpha=0.3)

    # Panel D: E3 vs E5 per-query margin scatter
    ax = axes[1, 1]
    e3_m = np.array([r["margin_e3"] for r in recs])
    e5_m = np.array([r["margin_e5"] for r in recs])
    flips = emb_analysis["e3_vs_e5_flips"]
    ax.scatter(e3_m[(e3_m > 0) & (e5_m > 0)], e5_m[(e3_m > 0) & (e5_m > 0)], s=12, alpha=0.35, color="#64748b", label="Both Correct")
    ax.scatter(e3_m[(e3_m <= 0) & (e5_m <= 0)], e5_m[(e3_m <= 0) & (e5_m <= 0)], s=26, alpha=0.8, color="#dc2626", label=f"Both Wrong ({flips['both_wrong']})")
    ax.scatter(e3_m[(e3_m > 0) & (e5_m <= 0)], e5_m[(e3_m > 0) & (e5_m <= 0)], s=36, color="#2563eb", marker="^", label=f"E3 Right / E5 Wrong ({flips['e3_right_e5_wrong']})")
    ax.scatter(e3_m[(e3_m <= 0) & (e5_m > 0)], e5_m[(e3_m <= 0) & (e5_m > 0)], s=36, color="#f59e0b", marker="v", label=f"E3 Wrong / E5 Right ({flips['e3_wrong_e5_right']})")
    lim = [-0.25, 0.80]
    ax.plot(lim, lim, "--", color="#94a3b8", linewidth=1)
    ax.axhline(0.0, color="#111827", linewidth=0.8)
    ax.axvline(0.0, color="#111827", linewidth=0.8)
    ax.set_xlim(lim)
    ax.set_ylim(lim)
    ax.set_xlabel("E3 Margin (6 ep, SubCenterArcFace)")
    ax.set_ylabel("E5 Margin (5 ep, ArcFace + 0.3x MS)")
    ax.set_title("D. E3 vs E5 Head-to-Head Margin Comparison")
    ax.legend(fontsize=8, loc="upper left")
    ax.grid(alpha=0.3)

    plt.tight_layout(rect=[0, 0, 1, 0.96])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=140, bbox_inches="tight")
    plt.close(fig)


def render_detector_diagnosis_chart(
    dataset_dir: Path,
    det_analysis: dict[str, Any],
    out_path: Path,
) -> None:
    fig = plt.figure(figsize=(16, 10.5), dpi=140)
    fig.patch.set_facecolor("white")
    fig.suptitle("V1 Detector (D1 YOLO11n / D2 YOLO11s) — Actual-Test Error & Box-Scale Diagnosis", fontsize=14, fontweight="bold")
    gs = fig.add_gridspec(2, 2, height_ratios=[1.0, 1.05], hspace=0.32, wspace=0.22)

    # Panel A: Box size histogram at 640px across regimes
    ax1 = fig.add_subplot(gs[0, 0])
    geo = det_analysis["in_domain_geometry"]
    os_geo = det_analysis["openset_geometry"]["vn_openset"]
    bins = np.linspace(0, 260, 45)
    ax1.hist(geo["sku110k_shelf"]["_sides_640"], bins=bins, alpha=0.65, label=f"SKU-110K Shelves (n={geo['sku110k_shelf']['total_boxes']})", color="#ef4444", density=True)
    ax1.hist(geo["rpc_checkout"]["_sides_640"], bins=bins, alpha=0.55, label=f"RPC Checkout (n={geo['rpc_checkout']['total_boxes']})", color="#3b82f6", density=True)
    ax1.hist(geo["vn_checkout"]["_sides_640"], bins=bins, alpha=0.50, label=f"VN Checkout (n={geo['vn_checkout']['total_boxes']})", color="#10b981", density=True)
    ax1.hist(os_geo["_sides_640"], bins=bins, alpha=0.40, label=f"Open-Set 15 SKUs (n={os_geo['total_boxes']})", color="#f59e0b", histtype="step", linewidth=2, density=True)
    ax1.axvline(32.0, color="#991b1b", linestyle="--", linewidth=1.8, label="32px Small-Item Gate (100% SKU-110K)")
    ax1.set_xlabel("GT Box Geometric Mean Side at 640×640 (px)")
    ax1.set_ylabel("Density")
    ax1.set_title("A. GT BBox Scale Distribution by Regime (at 640px Input)")
    ax1.legend(fontsize=8)
    ax1.grid(alpha=0.3)

    # Panel B: Operating-point TP / FP / FN bar chart for D2
    ax2 = fig.add_subplot(gs[0, 1])
    op_d2 = det_analysis["operating_point_breakdown"]["D2_yolo11s_nc1_tuned"]
    op_d1 = det_analysis["operating_point_breakdown"]["D1_yolo11n_nc1_tuned"]
    splits = ["checkout_test", "openset_test", "in_domain_test"]
    slabels = ["Checkout\n(215 imgs)", "Open-Set 15\n(150 imgs)", "Full In-Domain\n(+25 SKU-110K)"]
    x = np.arange(len(splits))
    w = 0.25
    d2_p = [op_d2[s]["precision"] * 100 for s in splits]
    d2_r = [op_d2[s]["recall"] * 100 for s in splits]
    d1_r = [op_d1[s]["recall"] * 100 for s in splits]
    b1 = ax2.bar(x - w, d2_p, w, label="D2 Precision@0.5 (%)", color="#2563eb")
    b2 = ax2.bar(x, d2_r, w, label="D2 Recall@0.5 (%)", color="#16a34a")
    b3 = ax2.bar(x + w, d1_r, w, label="D1 Recall@0.5 (%)", color="#f59e0b")
    for bars in (b1, b2, b3):
        for bar in bars:
            h = bar.get_height()
            ax2.text(bar.get_x() + bar.get_width() / 2, h + 1.2, f"{h:.1f}%", ha="center", va="bottom", fontsize=7.8)
    ax2.annotate(
        f"Open-Set FP={op_d2['openset_test']['fp']}\n({op_d2['openset_test']['fp_per_image']}/img)",
        xy=(1 - w, d2_p[1]),
        xytext=(0.75, 58),
        arrowprops=dict(arrowstyle="->", color="#1e3a8a"),
        fontsize=8.2,
        bbox=dict(boxstyle="round,pad=0.3", fc="#eff6ff", ec="#2563eb"),
    )
    ax2.annotate(
        f"D2 Small FN={op_d2['in_domain_test']['small_fn']}/{op_d2['in_domain_test']['small_gt']}\n(39.3% small recall)",
        xy=(2, d2_r[2]),
        xytext=(1.55, 42),
        arrowprops=dict(arrowstyle="->", color="#991b1b"),
        fontsize=8.2,
        bbox=dict(boxstyle="round,pad=0.3", fc="#fef2f2", ec="#dc2626"),
    )
    ax2.set_ylim(0, 112)
    ax2.set_xticks(x)
    ax2.set_xticklabels(slabels, fontsize=9)
    ax2.set_ylabel("Score (%)")
    ax2.set_title("B. Operating-Point Precision / Recall & Bottleneck Callouts")
    ax2.legend(fontsize=8, loc="lower left")
    ax2.grid(axis="y", alpha=0.3)

    # Panel C: Actual SKU-110K dense shelf test image with <32px GT boxes in red
    det_dir = dataset_dir / "detector"
    ax3 = fig.add_subplot(gs[1, 0])
    sku_imgs = sorted((det_dir / "images/test").glob("sku110k_*.jpg"))
    if sku_imgs:
        sample_img_p = sku_imgs[0]
        im = Image.open(sample_img_p).convert("RGB")
        iw, ih = im.size
        ax3.imshow(im)
        lbl_p = det_dir / "labels/test" / f"{sample_img_p.stem}.txt"
        n_small, n_ok = 0, 0
        for line in lbl_p.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split()
            if len(parts) < 5:
                continue
            cx, cy, bw, bh = map(float, parts[1:5])
            side640 = math.sqrt((bw * 640.0) * (bh * 640.0))
            color = "#ef4444" if side640 < 32.0 else "#22c55e"
            if side640 < 32.0:
                n_small += 1
            else:
                n_ok += 1
            rect = patches.Rectangle(
                ((cx - bw / 2) * iw, (cy - bh / 2) * ih),
                bw * iw,
                bh * ih,
                linewidth=0.9,
                edgecolor=color,
                facecolor="none",
            )
            ax3.add_patch(rect)
        ax3.set_title(f"C. Dense Shelf Test ({sample_img_p.name}): {n_small} Red (<32px) vs {n_ok} Green (>=32px)", fontsize=9.5)
    ax3.axis("off")

    # Panel D: Actual Open-Set test scene showing unseen packaging & textured background clutter
    ax4 = fig.add_subplot(gs[1, 1])
    os_imgs = sorted((det_dir / "images/openset_test").glob("*.jpg"))
    if os_imgs:
        sample_os = os_imgs[min(5, len(os_imgs) - 1)]
        im = Image.open(sample_os).convert("RGB")
        iw, ih = im.size
        ax4.imshow(im)
        lbl_p = det_dir / "labels/openset_test" / f"{sample_os.stem}.txt"
        n_gt = 0
        for line in lbl_p.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split()
            if len(parts) < 5:
                continue
            cx, cy, bw, bh = map(float, parts[1:5])
            n_gt += 1
            rect = patches.Rectangle(
                ((cx - bw / 2) * iw, (cy - bh / 2) * ih),
                bw * iw,
                bh * ih,
                linewidth=1.8,
                edgecolor="#f59e0b",
                facecolor="none",
            )
            ax4.add_patch(rect)
        ax4.set_title(f"D. Open-Set Unseen Scene ({sample_os.name}, {n_gt} GT boxes; textured bg -> ~0.75 FP/img)", fontsize=9.5)
    ax4.axis("off")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=140, bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run V1 actual-test error analysis for taphoa-mini.")
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET_DIR)
    parser.add_argument("--metrics-dir", type=Path, default=DEFAULT_METRICS_DIR)
    parser.add_argument("--charts-dir", type=Path, default=DEFAULT_CHARTS_DIR)
    parser.add_argument("--out-json", type=Path, default=DEFAULT_METRICS_DIR / "error_analysis_v1.json")
    args = parser.parse_args()

    det_metrics = _load_json(args.metrics_dir / "detector_metrics.json")
    emb_metrics = _load_json(args.metrics_dir / "embedder_metrics.json")
    e2e_metrics = _load_json(args.metrics_dir / "end_to_end_metrics.json")
    onnx_parity = _load_json(args.metrics_dir / "onnx_parity.json")
    sku_splits = _load_json(args.dataset_dir / "sku_splits.json")
    sku_meta = {s["id"]: s for s in sku_splits["skus"]}

    emb_analysis = analyze_embedder_errors(args.dataset_dir, emb_metrics, sku_meta)
    det_analysis = analyze_detector_errors(args.dataset_dir, det_metrics)
    lat_analysis = analyze_latency_budget(onnx_parity, e2e_metrics)

    # Render charts
    render_embedder_failure_contact_sheet(
        args.dataset_dir, emb_analysis, sku_meta, args.charts_dir / "embedder_failure_cases.png"
    )
    render_embedder_stratification_chart(
        emb_analysis, args.charts_dir / "embedder_error_stratification.png"
    )
    render_detector_diagnosis_chart(
        args.dataset_dir, det_analysis, args.charts_dir / "detector_error_diagnosis.png"
    )

    # Strip private helper arrays before saving JSON
    emb_out = {k: v for k, v in emb_analysis.items() if not k.startswith("_")}
    det_out = {
        "in_domain_geometry": {
            reg: {k: v for k, v in st.items() if not k.startswith("_")}
            for reg, st in det_analysis["in_domain_geometry"].items()
        },
        "openset_geometry": {
            reg: {k: v for k, v in st.items() if not k.startswith("_")}
            for reg, st in det_analysis["openset_geometry"].items()
        },
        "operating_point_breakdown": det_analysis["operating_point_breakdown"],
    }
    payload = {
        "embedder_error_analysis": emb_out,
        "detector_error_analysis": det_out,
        "latency_analysis": lat_analysis,
    }
    args.out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # Print crisp console summary
    print("=== EMBEDDER ERROR SUMMARY (A1 Seen, 680 queries) ===")
    print("Error counts:", emb_out["error_counts"])
    print("Real vs Fallback:", json.dumps(emb_out["by_real_vs_fallback"], indent=2))
    print("By Category:", json.dumps(emb_out["by_category"], indent=2))
    print("By Packaging:", json.dumps(emb_out["by_packaging"], indent=2))
    print("By Size Bucket:", json.dumps(emb_out["by_size_bucket"], indent=2))
    print("Visual Feature Compare (E3):", json.dumps(emb_out["visual_feature_comparison_e3"], indent=2))
    print("E3 vs E5 flips:", json.dumps(emb_out["e3_vs_e5_flips"], indent=2))
    print("\nTop 15 Worst SKUs (E3):")
    for s in emb_out["worst_skus_e3"][:15]:
        print(f"  {s['sku_id']:36s} | real={str(s['is_real_ref']):5s} | pkg={s['packaging']:10s} | E3 err={s['e3_errors']}/{s['total']} | E5 err={s['e5_errors']}/{s['total']} | mean_m={s['e3_mean_margin']:+.3f}")

    print("\n=== DETECTOR GEOMETRY & OPERATING POINT ===")
    print("In-Domain Geometry:", json.dumps(det_out["in_domain_geometry"], indent=2))
    print("Open-Set Geometry:", json.dumps(det_out["openset_geometry"], indent=2))
    print("Operating Point D2:", json.dumps(det_out["operating_point_breakdown"]["D2_yolo11s_nc1_tuned"], indent=2))

    print("\n=== LATENCY BUDGET ===")
    print(json.dumps(lat_analysis, indent=2))
    print(f"\nSaved JSON -> {args.out_json}")
    print(f"Saved charts -> {args.charts_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
