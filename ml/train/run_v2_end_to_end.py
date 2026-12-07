#!/usr/bin/env python3
"""Wave 4B (#490) V2 End-to-End Evaluation + 2-Crop Multi-Pad TTA on Low-Margin Detections.

Compares:
  - S2 (V1 reference): D2_v1 + E3_v1 (archived scores on the same checkout benchmark)
  - S3 (V2 Accuracy Champion): Best V2 Detector (D2_v2 or D3_v2) + E7_v2_siglip2_dora_balanced
  - S3_TTA: S3 + 2-crop multi-pad TTA (pad=0.08 + pad=0.02) on low-margin (< 0.05) detections
  - S4 (V2 Speed+Accuracy Champion): D1_v2_yolo11n_nc1 + Best Fast/Distilled Embedder (E9_v2 or E6_v2)
  - S4_TTA: S4 + 2-crop multi-pad TTA on low-margin (< 0.05) detections
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
import yaml
from huggingface_hub import hf_hub_download
from PIL import Image
from transformers import AutoModel
from ultralytics import RTDETR, YOLO

TRAIN_DIR = Path(__file__).resolve().parent
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import (  # noqa: E402
    IMAGENET_MEAN,
    IMAGENET_STD,
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    crop_with_padding,
    l2_normalize_rows,
    set_seed,
)
from run_detector_experiments import _box_iou_matrix  # noqa: E402
from run_embedder_experiments import Siglip2VisionWrapper, make_embed_fn  # noqa: E402
from run_end_to_end_eval import _build_gallery  # noqa: E402
from run_v2_embedder import ConvNeXtTinyGeMEmbedder  # noqa: E402

DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
PROJECTION_FACTOR = 0.41  # V1 hardware estimate, applied consistently to every pipeline.


def _unpack_checkout_benchmark(root: Path) -> None:
    # Use the original V1 scenes and enrollment gallery for all V2 checkout comparisons.
    for archive, paths in (
        ("detector", ("detector/data_multiclass.yaml", "detector/multiclass/images/test/", "detector/multiclass/labels/test/")),
        ("embedder", ("embedder/a1_seen/",)),
    ):
        archive_path = hf_hub_download(DATASET_REPO, f"archives/{archive}.tar.gz", repo_type="dataset")
        with tarfile.open(archive_path, "r:gz") as tar:
            members = (m for m in tar if m.name.removeprefix("./").startswith(paths))
            tar.extractall(root, members=members, filter="data")


def _score_embs(
    q_embs: np.ndarray,
    gallery_embs: np.ndarray,
    unique_skus: list[str],
    gallery_sku_indices: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (top1_idx, top1_sim, margin_top1_minus_top2)."""
    raw_sims = q_embs @ gallery_embs.T
    sku_sims = np.full((len(q_embs), len(unique_skus)), -2.0, dtype=np.float32)
    for si in range(len(unique_skus)):
        cols = np.where(gallery_sku_indices == si)[0]
        sku_sims[:, si] = raw_sims[:, cols].max(axis=1)
    part = np.argsort(-sku_sims, axis=1)
    top1_idx = part[:, 0]
    top2_idx = part[:, 1]
    rows = np.arange(len(q_embs))
    top1_sim = sku_sims[rows, top1_idx]
    top2_sim = sku_sims[rows, top2_idx]
    return top1_idx, top1_sim, (top1_sim - top2_sim)


def evaluate_v2_pipeline(
    name: str,
    detector: Any,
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
    use_low_margin_tta: bool = False,
    tta_margin_thresh: float = 0.05,
    tta_tight_pad: float = 0.02,
) -> dict[str, Any]:
    t0 = time.time()
    gallery_embs, unique_skus, gallery_sku_indices = _build_gallery(a1_seen_dir, embed_fn)

    img_paths = sorted(
        [p for p in mc_images_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")]
    )

    total_gt = total_pred = box_tp = e2e_tp = matched_correct_sku = 0
    tta_triggered = 0
    total_crops_per_scene: list[int] = []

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
        xyxy = xyxy[np.argsort(-confs)]
        total_pred += len(xyxy)
        total_crops_per_scene.append(len(xyxy))

        crops = [
            crop_with_padding(img, [float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])], pad=pad)
            for b in xyxy
        ]
        q_embs = l2_normalize_rows(embed_fn(crops))
        top1_idx, top1_sim, margins = _score_embs(q_embs, gallery_embs, unique_skus, gallery_sku_indices)

        if use_low_margin_tta:
            low_idx = [i for i, m in enumerate(margins) if float(m) < tta_margin_thresh]
            if low_idx:
                tta_triggered += len(low_idx)
                tight_crops = [
                    crop_with_padding(
                        img,
                        [
                            float(xyxy[i][0]),
                            float(xyxy[i][1]),
                            float(xyxy[i][2] - xyxy[i][0]),
                            float(xyxy[i][3] - xyxy[i][1]),
                        ],
                        pad=tta_tight_pad,
                    )
                    for i in low_idx
                ]
                tight_embs = l2_normalize_rows(embed_fn(tight_crops))
                fused = l2_normalize_rows(0.5 * q_embs[low_idx] + 0.5 * tight_embs)
                f_top1, f_sim, _ = _score_embs(fused, gallery_embs, unique_skus, gallery_sku_indices)
                for k, orig_i in enumerate(low_idx):
                    top1_idx[orig_i] = f_top1[k]
                    top1_sim[orig_i] = f_sim[k]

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
                    matched_correct_sku += 1

    box_prec = box_tp / max(1, total_pred)
    box_rec = box_tp / max(1, total_gt)
    e2e_prec = e2e_tp / max(1, total_pred)
    e2e_rec = e2e_tp / max(1, total_gt)
    e2e_f1 = 2 * e2e_prec * e2e_rec / max(1e-9, e2e_prec + e2e_rec)
    matched_top1 = matched_correct_sku / max(1, box_tp)
    tta_rate = tta_triggered / max(1, total_pred)
    eff_crops = 5.0 * (1.0 + (tta_rate if use_low_margin_tta else 0.0))
    projected_2vcpu_5crop_ms = det_cpu_ms + eff_crops * emb_cpu_ms
    projected_4vcpu_5crop_ms = PROJECTION_FACTOR * projected_2vcpu_5crop_ms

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
        "use_low_margin_tta": use_low_margin_tta,
        "tta_trigger_count": tta_triggered,
        "tta_trigger_rate": round(float(tta_rate), 4),
        "detector_cpu_4t_ms": round(float(det_cpu_ms), 1),
        "embedder_cpu_4t_ms": round(float(emb_cpu_ms), 1),
        "projected_2vcpu_5crop_scan_ms": round(float(projected_2vcpu_5crop_ms), 1),
        "projected_4vcpu_5crop_scan_ms": round(float(projected_4vcpu_5crop_ms), 1),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(
        f"  [{name}] Checkout F1={out['checkout_f1']:.4f} (P={out['checkout_precision']:.4f}, R={out['checkout_recall']:.4f}) | "
        f"BoxRec={out['detector_box_recall_at_50']:.4f} | MatchedTop1={out['matched_box_top1_accuracy']:.4f} | "
        f"TTA={tta_rate*100:.1f}% | 2vCPU={out['projected_2vcpu_5crop_scan_ms']}ms | 4vCPU~={out['projected_4vcpu_5crop_scan_ms']}ms"
    )
    return out


def _fetch_artifact(local_cand: Path, model_repo: str, repo_rel: str) -> Path:
    if local_cand.exists():
        return local_cand
    return Path(hf_hub_download(repo_id=model_repo, filename=repo_rel, repo_type="model"))


def main() -> int:
    p = argparse.ArgumentParser(description="Run V2 End-to-End Evaluation (#490).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_v1_checkout"))
    p.add_argument("--det-work-dir", type=Path, default=Path("/content/taphoa_v2_det"))
    p.add_argument("--emb-work-dir", type=Path, default=Path("/content/taphoa_v2_emb"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v2_e2e/v2_end_to_end_metrics.json"))
    p.add_argument("--model-repo", type=str, default="datamonsterr/taphoa-vn-recognition-models")
    p.add_argument("--s3-detector", type=str, default="D2_v2_yolo11s_nc1")
    p.add_argument("--s4-detector", type=str, default="D1_v2_yolo11n_nc1")
    p.add_argument("--s4-embedder", type=str, default="E9_v2_distilled_student")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    set_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    _unpack_checkout_benchmark(args.dataset_root)
    det_dir = args.dataset_root / "detector"
    emb_dir = args.dataset_root / "embedder"

    mc_yaml = yaml.safe_load((det_dir / "data_multiclass.yaml").read_text(encoding="utf-8"))
    class_names = {int(k): str(v) for k, v in mc_yaml["names"].items()}
    mc_images_dir = det_dir / "multiclass" / "images" / "test"
    mc_labels_dir = det_dir / "multiclass" / "labels" / "test"
    a1_seen_dir = emb_dir / "a1_seen"

    def _load_metrics(run_id: str, local_dir: Path) -> dict[str, Any]:
        p_m = _fetch_artifact(local_dir / "exports" / run_id / "metrics.json", args.model_repo, f"experiments/{run_id}/metrics.json")
        return json.loads(p_m.read_text(encoding="utf-8"))

    # Load S3 Detector + E7 Teacher
    s3_det_m = _load_metrics(args.s3_detector, args.det_work_dir)
    s3_det_pt = _fetch_artifact(args.det_work_dir / "exports" / args.s3_detector / "best.pt", args.model_repo, f"experiments/{args.s3_detector}/best.pt")
    s3_det = RTDETR(str(s3_det_pt)) if "rtdetr" in args.s3_detector.lower() else YOLO(str(s3_det_pt))
    s3_det_ms = float(s3_det_m["onnx_parity"]["cpu_4t_mean_ms"])

    e7_m = _load_metrics("E7_v2_siglip2_dora_balanced", args.emb_work_dir)
    e7_pt = _fetch_artifact(
        args.emb_work_dir / "exports" / "E7_v2_siglip2_dora_balanced" / "model_merged.pt",
        args.model_repo,
        "experiments/E7_v2_siglip2_dora_balanced/model_merged.pt",
    )
    e7_model = Siglip2VisionWrapper(AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model)
    e7_model.load_state_dict(torch.load(e7_pt, map_location="cpu", weights_only=True))
    e7_model = e7_model.to(device).eval()
    e7_ms = float(e7_m["onnx_parity"]["cpu_4t_mean_ms"])
    e7_fn = make_embed_fn(e7_model, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device)

    v1_path = hf_hub_download(args.model_repo, "experiments/v1_metrics/end_to_end_metrics.json")
    v1_runs = json.loads(Path(v1_path).read_text(encoding="utf-8"))["runs"]
    s2 = v1_runs["S2_tuned_detector_embedder"].copy()
    s2_raw_ms = s2["detector_cpu_4t_ms"] + 5 * s2["embedder_cpu_4t_ms"]
    s2["projected_2vcpu_5crop_scan_ms"] = round(s2_raw_ms, 1)
    s2["projected_4vcpu_5crop_scan_ms"] = round(PROJECTION_FACTOR * s2_raw_ms, 1)
    s2["source"] = "archived_v1"
    runs = {"S2_tuned_detector_embedder": s2}
    print(f"\n=== [S3] V2 Accuracy Champion: {args.s3_detector} + E7_v2_siglip2_dora_balanced ===")
    runs["S3_v2_accuracy_champion"] = evaluate_v2_pipeline(
        name=f"S3: {args.s3_detector} + E7 SigLIP2 V2",
        detector=s3_det,
        embed_fn=e7_fn,
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=s3_det_ms,
        emb_cpu_ms=e7_ms,
        use_low_margin_tta=False,
    )
    runs["S3_v2_accuracy_champion_tta"] = evaluate_v2_pipeline(
        name=f"S3+TTA: {args.s3_detector} + E7 SigLIP2 V2 (2-crop TTA)",
        detector=s3_det,
        embed_fn=e7_fn,
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=s3_det_ms,
        emb_cpu_ms=e7_ms,
        use_low_margin_tta=True,
    )
    del e7_model, s3_det
    torch.cuda.empty_cache()

    # Load S4 Fast Detector + Fast/Distilled Student Embedder
    s4_det_m = _load_metrics(args.s4_detector, args.det_work_dir)
    s4_det_pt = _fetch_artifact(args.det_work_dir / "exports" / args.s4_detector / "best.pt", args.model_repo, f"experiments/{args.s4_detector}/best.pt")
    s4_det = YOLO(str(s4_det_pt))
    s4_det_ms = float(s4_det_m["onnx_parity"]["cpu_4t_mean_ms"])

    s4_emb_m = _load_metrics(args.s4_embedder, args.emb_work_dir)
    s4_emb_pt = _fetch_artifact(
        args.emb_work_dir / "exports" / args.s4_embedder / "model.pt",
        args.model_repo,
        f"experiments/{args.s4_embedder}/model.pt",
    )
    s4_emb = ConvNeXtTinyGeMEmbedder(out_dim=768, pretrained=False)
    s4_emb.load_state_dict(torch.load(s4_emb_pt, map_location="cpu", weights_only=True))
    s4_emb = s4_emb.to(device).eval()
    s4_emb_ms = float(s4_emb_m["onnx_parity"]["cpu_4t_mean_ms"])
    s4_fn = make_embed_fn(s4_emb, 224, IMAGENET_MEAN, IMAGENET_STD, True, device)

    print(f"\n=== [S4] V2 Speed+Accuracy Champion: {args.s4_detector} + {args.s4_embedder} ===")
    runs["S4_v2_speed_accuracy_champion"] = evaluate_v2_pipeline(
        name=f"S4: {args.s4_detector} + {args.s4_embedder}",
        detector=s4_det,
        embed_fn=s4_fn,
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=s4_det_ms,
        emb_cpu_ms=s4_emb_ms,
        use_low_margin_tta=False,
    )
    runs["S4_v2_speed_accuracy_champion_tta"] = evaluate_v2_pipeline(
        name=f"S4+TTA: {args.s4_detector} + {args.s4_embedder} (2-crop TTA)",
        detector=s4_det,
        embed_fn=s4_fn,
        a1_seen_dir=a1_seen_dir,
        mc_images_dir=mc_images_dir,
        mc_labels_dir=mc_labels_dir,
        class_names=class_names,
        det_cpu_ms=s4_det_ms,
        emb_cpu_ms=s4_emb_ms,
        use_low_margin_tta=True,
    )

    for key, run in runs.items():
        if (run["num_scenes"], run["total_gt_items"]) != (s2["num_scenes"], s2["total_gt_items"]):
            raise ValueError(f"{key} did not use the same checkout benchmark as S2")

    out_payload = {
        "schema_version": 2,
        "wave": "V2",
        "benchmark_dataset": DATASET_REPO,
        "evaluation_device": torch.cuda.get_device_name(0) if device.type == "cuda" else "cpu",
        "evaluation_cpu_count": len(os.sched_getaffinity(0)),
        "latency_projection_factor": PROJECTION_FACTOR,
        "s3_detector": args.s3_detector,
        "s4_detector": args.s4_detector,
        "s4_embedder": args.s4_embedder,
        "runs": runs,
    }
    args.out_metrics.parent.mkdir(parents=True, exist_ok=True)
    args.out_metrics.write_text(json.dumps(out_payload, indent=2) + "\n", encoding="utf-8")
    print(f"\n[v2-e2e] Wrote {args.out_metrics}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
