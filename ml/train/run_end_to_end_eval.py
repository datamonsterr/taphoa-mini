"""Run End-to-End Detect-then-Embed Pipeline Evaluation: S0 vs S1 vs S2 (#486).

Evaluates full checkout scene recognition on the 180 held-out multi-item Vietnamese
checkout scenes (`detector/multiclass/images/test/vn_test_*.jpg`) against the 85-SKU
7-view `a1_seen` reference gallery:
  - S0: D0 (Pretrained COCO YOLO11s) + E0 (Frozen DINOv2-small 112px)
  - S1: D0 (Pretrained COCO YOLO11s) + E1 (Frozen SigLIP2-B/16 224px)
  - S2: Best Tuned Detector (D1/D2) + Best Tuned Embedder (E3/E5)
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
import yaml
from PIL import Image
from transformers import AutoModel
from ultralytics import YOLO

from common import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    crop_with_padding,
    index_augmentations,
    l2_normalize_rows,
    load_cropped_image,
    set_seed,
)
from run_detector_experiments import _box_iou_matrix
from run_embedder_experiments import (
    Dinov2ClsWrapper,
    Siglip2VisionWrapper,
    make_embed_fn,
)


def _build_gallery(
    a1_seen_dir: Path,
    embed_fn: Callable[[list[Image.Image]], np.ndarray],
    batch_size: int = 64,
) -> tuple[np.ndarray, list[str], np.ndarray]:
    meta = json.loads((a1_seen_dir / "metadata.json").read_text(encoding="utf-8"))
    imgs: list[Image.Image] = []
    skus: list[str] = []
    for ref in meta["references"]:
        im = load_cropped_image(a1_seen_dir, ref)
        for _vname, vimg in index_augmentations(im, enabled=True):
            imgs.append(vimg)
            skus.append(ref["product_id"])

    chunks = []
    for i in range(0, len(imgs), batch_size):
        chunks.append(l2_normalize_rows(embed_fn(imgs[i : i + batch_size])))
    embs = np.concatenate(chunks, axis=0)
    unique_skus = sorted(set(skus))
    sku_to_idx = {s: idx for idx, s in enumerate(unique_skus)}
    sku_indices = np.array([sku_to_idx[s] for s in skus], dtype=np.int64)
    return embs, unique_skus, sku_indices


def _predict_top1_skus(
    crops: list[Image.Image],
    embed_fn: Callable[[list[Image.Image]], np.ndarray],
    gallery_embs: np.ndarray,
    unique_skus: list[str],
    gallery_sku_indices: np.ndarray,
    batch_size: int = 64,
) -> list[tuple[str, float]]:
    if not crops:
        return []
    chunks = []
    for i in range(0, len(crops), batch_size):
        chunks.append(l2_normalize_rows(embed_fn(crops[i : i + batch_size])))
    q_embs = np.concatenate(chunks, axis=0)
    raw_sims = q_embs @ gallery_embs.T

    sku_sims = np.full((len(crops), len(unique_skus)), -2.0, dtype=np.float32)
    for si in range(len(unique_skus)):
        cols = np.where(gallery_sku_indices == si)[0]
        sku_sims[:, si] = raw_sims[:, cols].max(axis=1)

    best_idx = np.argmax(sku_sims, axis=1)
    best_sim = sku_sims[np.arange(len(crops)), best_idx]
    return [(unique_skus[int(bi)], float(bs)) for bi, bs in zip(best_idx, best_sim)]


def evaluate_pipeline(
    name: str,
    detector: YOLO,
    embed_fn: Callable[[list[Image.Image]], np.ndarray],
    a1_seen_dir: Path,
    mc_images_dir: Path,
    mc_labels_dir: Path,
    class_names: dict[int, str],
    det_cpu_ms: float,
    emb_cpu_ms: float,
    conf_thresh: float = 0.25,
    nms_iou: float = 0.55,
    max_det: int = 64,
    pad: float = 0.08,
) -> dict[str, Any]:
    t0 = time.time()
    gallery_embs, unique_skus, gallery_sku_indices = _build_gallery(a1_seen_dir, embed_fn)

    img_paths = sorted(
        [p for p in mc_images_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")]
    )

    total_gt = 0
    total_pred = 0
    box_tp = 0
    e2e_tp = 0
    matched_correct_sku = 0
    total_crops_per_scene: list[int] = []

    for img_path in img_paths:
        img = Image.open(img_path).convert("RGB")
        w, h = img.size

        lbl_path = mc_labels_dir / f"{img_path.stem}.txt"
        gt_boxes = []
        gt_skus = []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) < 5:
                    continue
                cls_id = int(float(parts[0]))
                cx, cy, bw, bh = map(float, parts[1:5])
                x1 = (cx - bw / 2.0) * w
                y1 = (cy - bh / 2.0) * h
                x2 = (cx + bw / 2.0) * w
                y2 = (cy + bh / 2.0) * h
                gt_boxes.append([x1, y1, x2, y2])
                gt_skus.append(class_names[cls_id])

        gt_arr = np.asarray(gt_boxes, dtype=np.float32).reshape(-1, 4)
        total_gt += len(gt_arr)

        res = detector.predict(
            source=str(img_path),
            imgsz=640,
            conf=conf_thresh,
            iou=nms_iou,
            max_det=max_det,
            agnostic_nms=True,
            verbose=False,
        )[0]
        if res.boxes is None or len(res.boxes) == 0:
            total_crops_per_scene.append(0)
            continue

        xyxy = res.boxes.xyxy.cpu().numpy().astype(np.float32)
        confs = res.boxes.conf.cpu().numpy().astype(np.float32)
        order = np.argsort(-confs)
        xyxy = xyxy[order]
        total_pred += len(xyxy)
        total_crops_per_scene.append(len(xyxy))

        crops = [
            crop_with_padding(img, [float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])], pad=pad)
            for b in xyxy
        ]
        preds = _predict_top1_skus(crops, embed_fn, gallery_embs, unique_skus, gallery_sku_indices)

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
                pred_sku, _sim = preds[pi]
                if pred_sku == gt_skus[best_g]:
                    e2e_tp += 1
                    matched_correct_sku += 1

    box_prec = box_tp / max(1, total_pred)
    box_rec = box_tp / max(1, total_gt)
    e2e_prec = e2e_tp / max(1, total_pred)
    e2e_rec = e2e_tp / max(1, total_gt)
    e2e_f1 = 2 * e2e_prec * e2e_rec / max(1e-9, e2e_prec + e2e_rec)
    matched_top1 = matched_correct_sku / max(1, box_tp)
    projected_5crop_ms = det_cpu_ms + 5.0 * emb_cpu_ms

    out = {
        "pipeline": name,
        "num_scenes": len(img_paths),
        "total_gt_items": int(total_gt),
        "total_detected_boxes": int(total_pred),
        "avg_detections_per_scene": round(float(np.mean(total_crops_per_scene)), 2),
        "detector_box_precision_at_50": round(float(box_prec), 4),
        "detector_box_recall_at_50": round(float(box_rec), 4),
        "matched_box_top1_accuracy": round(float(matched_top1), 4),
        "checkout_precision": round(float(e2e_prec), 4),
        "checkout_recall": round(float(e2e_rec), 4),
        "checkout_f1": round(float(e2e_f1), 4),
        "detector_cpu_4t_ms": round(float(det_cpu_ms), 1),
        "embedder_cpu_4t_ms": round(float(emb_cpu_ms), 1),
        "projected_4vcpu_5crop_scan_ms": round(float(projected_5crop_ms), 1),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(
        f"  [{name}] Checkout F1={out['checkout_f1']:.4f} (P={out['checkout_precision']:.4f}, R={out['checkout_recall']:.4f}) | "
        f"BoxRec={out['detector_box_recall_at_50']:.4f} | MatchedTop1={out['matched_box_top1_accuracy']:.4f} | "
        f"Proj 4-vCPU(5 crops)={out['projected_4vcpu_5crop_scan_ms']}ms"
    )
    return out


def run_end_to_end(
    dataset_root: Path,
    results_dir: Path,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    det_metrics = json.loads((results_dir / "detector_metrics.json").read_text(encoding="utf-8"))
    emb_metrics = json.loads((results_dir / "embedder_metrics.json").read_text(encoding="utf-8"))

    best_det_key = det_metrics["best_detector_key"]
    best_det_weights = Path(det_metrics["best_detector_weights"])
    best_det_cpu_ms = float(det_metrics["runs"][best_det_key]["onnx"]["cpu_4t_mean_ms"])

    best_emb_key = emb_metrics["best_embedder_key"]
    best_emb_weights = Path(emb_metrics["best_embedder_weights"])
    best_emb_cpu_ms = float(emb_metrics["best_embedder_onnx"]["cpu_4t_mean_ms"])

    # Baseline CPU latencies: D0 YOLO11s uses D2's measured YOLO11s 4-thread CPU latency
    d0_cpu_ms = float(
        det_metrics["runs"].get("D2_yolo11s_nc1_tuned", {}).get("onnx", {}).get("cpu_4t_mean_ms", best_det_cpu_ms)
    )
    # Repo-measured baseline latencies from model_techniques_research.md (54.9ms for DINOv2-112, ~best_emb_cpu_ms for SigLIP2-224)
    e0_112_cpu_ms = 54.9
    e1_siglip_cpu_ms = best_emb_cpu_ms

    mc_yaml = yaml.safe_load((dataset_root / "detector" / "data_multiclass.yaml").read_text(encoding="utf-8"))
    class_names = {int(k): str(v) for k, v in mc_yaml["names"].items()}
    mc_images_dir = dataset_root / "detector" / "multiclass" / "images" / "test"
    mc_labels_dir = dataset_root / "detector" / "multiclass" / "labels" / "test"
    a1_seen_dir = dataset_root / "embedder" / "a1_seen"

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    runs: dict[str, Any] = {}

    # S0: Pretrained YOLO11s (D0) + Frozen DINOv2 112px (E0)
    print("\n=== [S0] End-to-End Baseline: D0 (Pretrained YOLO11s) + E0 (Frozen DINOv2 112px) ===")
    d0 = YOLO("yolo11s.pt")
    e0_model = Dinov2ClsWrapper(AutoModel.from_pretrained("facebook/dinov2-small")).to(device).eval()
    runs["S0_baseline_yolo11s_dinov2_112"] = evaluate_pipeline(
        name="S0: Pretrained YOLO11s + Frozen DINOv2 (112px)",
        detector=d0,
        embed_fn=make_embed_fn(e0_model, 112, IMAGENET_MEAN, IMAGENET_STD, False, device),
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=d0_cpu_ms,
        emb_cpu_ms=e0_112_cpu_ms,
    )
    del e0_model
    torch.cuda.empty_cache()

    # S1: Pretrained YOLO11s (D0) + Frozen SigLIP2 224px (E1)
    print("\n=== [S1] End-to-End Retrieval-v2 Baseline: D0 (Pretrained YOLO11s) + E1 (Frozen SigLIP2 224px) ===")
    e1_model = Siglip2VisionWrapper(
        AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model
    ).to(device).eval()
    runs["S1_baseline_yolo11s_siglip2_224"] = evaluate_pipeline(
        name="S1: Pretrained YOLO11s + Frozen SigLIP2 (224px)",
        detector=d0,
        embed_fn=make_embed_fn(e1_model, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=d0_cpu_ms,
        emb_cpu_ms=e1_siglip_cpu_ms,
    )
    del e1_model, d0
    torch.cuda.empty_cache()

    # S2: Best Tuned Detector + Best Tuned Embedder
    print(f"\n=== [S2] End-to-End Tuned: {best_det_key} + {best_emb_key} ===")
    best_det = YOLO(str(best_det_weights))
    best_emb = Siglip2VisionWrapper(
        AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model
    )
    best_emb.load_state_dict(torch.load(best_emb_weights, map_location="cpu"))
    best_emb = best_emb.to(device).eval()
    runs["S2_tuned_detector_embedder"] = evaluate_pipeline(
        name=f"S2: Tuned ({best_det_key} + {best_emb_key})",
        detector=best_det,
        embed_fn=make_embed_fn(best_emb, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device),
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=best_det_cpu_ms,
        emb_cpu_ms=best_emb_cpu_ms,
    )

    summary = {
        "seed": seed,
        "best_detector_key": best_det_key,
        "best_embedder_key": best_emb_key,
        "runs": runs,
    }
    out_json = results_dir / "end_to_end_metrics.json"
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nSaved end-to-end metrics -> {out_json}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run end-to-end detect-then-embed eval (S0-S2)")
    parser.add_argument("--dataset-root", type=Path, required=True)
    parser.add_argument("--results-dir", type=Path, default=Path("results"))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    run_end_to_end(args.dataset_root, args.results_dir, seed=args.seed)


if __name__ == "__main__":
    main()
