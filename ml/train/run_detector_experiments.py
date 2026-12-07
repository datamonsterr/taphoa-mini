"""Run Detector Experiments D0, D1, D2, D4 + ONNX Export & Parity Verification (#486).

Experiments:
  - D0 (Baseline): Pretrained COCO yolo11s.pt (all classes collapsed to `product`)
  - D1 (Tuned Fast): yolo11n.pt class-agnostic (nc=1), Stage 1 + Stage 2 checkout refinement
  - D2 (Tuned Primary): yolo11s.pt class-agnostic (nc=1), Stage 1 + Stage 2 checkout refinement
  - D4 (Ablation): yolo11s.pt trained on 85-class VN SKUs, collapsed to nc=1 for open-set recall
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import yaml
from PIL import Image
from ultralytics import YOLO

from common import set_seed, verify_detector_onnx


def _resolve_detector_yamls(detector_dir: Path, work_dir: Path) -> dict[str, Path]:
    """Create absolute-path copies of detector YAML & txt lists so Ultralytics resolves reliably."""
    yaml_dir = work_dir / "resolved_yamls"
    yaml_dir.mkdir(parents=True, exist_ok=True)
    det_abs = detector_dir.resolve()

    # Stage 1 YAML
    s1 = {
        "path": str(det_abs),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "nc": 1,
        "names": {0: "product"},
    }
    s1_path = yaml_dir / "data_stage1.yaml"
    s1_path.write_text(yaml.safe_dump(s1, sort_keys=False), encoding="utf-8")

    # Stage 2 txt lists with absolute paths
    for split in ("train", "val", "test"):
        src_txt = det_abs / f"stage2_{split}.txt"
        lines = [line.strip() for line in src_txt.read_text(encoding="utf-8").splitlines() if line.strip()]
        abs_lines = [str((det_abs / l.lstrip("./")).resolve()) for l in lines]
        (yaml_dir / f"stage2_{split}.txt").write_text("\n".join(abs_lines) + "\n", encoding="utf-8")

    s2 = {
        "path": str(det_abs),
        "train": str((yaml_dir / "stage2_train.txt").resolve()),
        "val": str((yaml_dir / "stage2_val.txt").resolve()),
        "test": str((yaml_dir / "stage2_test.txt").resolve()),
        "nc": 1,
        "names": {0: "product"},
    }
    s2_path = yaml_dir / "data_stage2.yaml"
    s2_path.write_text(yaml.safe_dump(s2, sort_keys=False), encoding="utf-8")

    # Open-set test YAML
    os_yaml = {
        "path": str(det_abs),
        "train": "images/openset_test",
        "val": "images/openset_test",
        "test": "images/openset_test",
        "nc": 1,
        "names": {0: "product"},
    }
    os_path = yaml_dir / "data_openset_test.yaml"
    os_path.write_text(yaml.safe_dump(os_yaml, sort_keys=False), encoding="utf-8")

    # Multiclass YAML
    mc_raw = yaml.safe_load((det_abs / "data_multiclass.yaml").read_text(encoding="utf-8"))
    mc_raw["path"] = str((det_abs / "multiclass").resolve())
    mc_path = yaml_dir / "data_multiclass.yaml"
    mc_path.write_text(yaml.safe_dump(mc_raw, sort_keys=False), encoding="utf-8")

    return {
        "stage1": s1_path,
        "stage2": s2_path,
        "openset": os_path,
        "multiclass": mc_path,
    }


def _box_iou_matrix(boxes1: np.ndarray, boxes2: np.ndarray) -> np.ndarray:
    """Compute IoU matrix between [N, 4] and [M, 4] xyxy boxes."""
    if len(boxes1) == 0 or len(boxes2) == 0:
        return np.zeros((len(boxes1), len(boxes2)), dtype=np.float32)
    x1 = np.maximum(boxes1[:, None, 0], boxes2[None, :, 0])
    y1 = np.maximum(boxes1[:, None, 1], boxes2[None, :, 1])
    x2 = np.minimum(boxes1[:, None, 2], boxes2[None, :, 2])
    y2 = np.minimum(boxes1[:, None, 3], boxes2[None, :, 3])
    inter = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    area1 = np.maximum(0.0, boxes1[:, 2] - boxes1[:, 0]) * np.maximum(0.0, boxes1[:, 3] - boxes1[:, 1])
    area2 = np.maximum(0.0, boxes2[:, 2] - boxes2[:, 0]) * np.maximum(0.0, boxes2[:, 3] - boxes2[:, 1])
    union = area1[:, None] + area2[None, :] - inter
    return np.where(union > 0, inter / union, 0.0).astype(np.float32)


def _compute_ap(recalls: np.ndarray, precisions: np.ndarray) -> float:
    """COCO 101-point interpolated AP."""
    mrec = np.concatenate(([0.0], recalls, [1.0]))
    mpre = np.concatenate(([1.0], precisions, [0.0]))
    for i in range(len(mpre) - 2, -1, -1):
        mpre[i] = max(mpre[i], mpre[i + 1])
    x = np.linspace(0.0, 1.0, 101)
    ap = float(np.mean(np.interp(x, mrec, mpre)))
    return ap


def evaluate_class_agnostic_detector(
    model: YOLO,
    images_dir: Path,
    labels_dir: Path,
    imgsz: int = 640,
    op_conf: float = 0.25,
    nms_iou: float = 0.55,
    max_det: int = 300,
    exclude_prefix: str | None = None,
) -> dict[str, Any]:
    """Unified class-agnostic evaluator computing mAP@50, mAP@50-95, Recall@0.5, Small-Item Recall."""
    img_paths = sorted(
        [
            p
            for p in images_dir.iterdir()
            if p.suffix.lower() in (".jpg", ".jpeg", ".png")
            and (exclude_prefix is None or not p.name.startswith(exclude_prefix))
        ]
    )
    iou_thresholds = np.linspace(0.50, 0.95, 10)
    all_preds: list[tuple[float, int, np.ndarray]] = []  # (conf, img_idx, xyxy)
    gt_per_img: list[np.ndarray] = []
    gt_small_mask_per_img: list[np.ndarray] = []

    # Operating point stats (conf >= op_conf)
    op_tp = 0
    op_fp = 0
    op_fn = 0
    op_small_tp = 0
    op_small_total = 0

    for idx, img_path in enumerate(img_paths):
        with Image.open(img_path) as im:
            w, h = im.size

        lbl_path = labels_dir / f"{img_path.stem}.txt"
        gt_boxes = []
        gt_small = []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) < 5:
                    continue
                cx, cy, bw, bh = map(float, parts[1:5])
                x1 = (cx - bw / 2.0) * w
                y1 = (cy - bh / 2.0) * h
                x2 = (cx + bw / 2.0) * w
                y2 = (cy + bh / 2.0) * h
                gt_boxes.append([x1, y1, x2, y2])
                # Small item: < 32x32 px at 640px (norm area < 0.0025)
                gt_small.append((bw * bh) < (32.0 / 640.0) ** 2)

        gt_arr = np.asarray(gt_boxes, dtype=np.float32).reshape(-1, 4)
        small_arr = np.asarray(gt_small, dtype=bool)
        gt_per_img.append(gt_arr)
        gt_small_mask_per_img.append(small_arr)
        op_small_total += int(small_arr.sum())

        # Run YOLO with low conf for AP curve, agnostic_nms=True so multiclass collapses cleanly
        preds = model.predict(
            source=str(img_path),
            imgsz=imgsz,
            conf=0.01,
            iou=nms_iou,
            max_det=max_det,
            agnostic_nms=True,
            verbose=False,
        )[0]
        if preds.boxes is not None and len(preds.boxes) > 0:
            xyxy = preds.boxes.xyxy.cpu().numpy().astype(np.float32)
            confs = preds.boxes.conf.cpu().numpy().astype(np.float32)
            for box, conf in zip(xyxy, confs):
                all_preds.append((float(conf), idx, box))

            # Operating point matching at conf >= op_conf
            keep = confs >= op_conf
            op_boxes = xyxy[keep]
            op_confs = confs[keep]
            order = np.argsort(-op_confs)
            op_boxes = op_boxes[order]

            matched_gt = np.zeros(len(gt_arr), dtype=bool)
            if len(op_boxes) > 0 and len(gt_arr) > 0:
                iou_mat = _box_iou_matrix(op_boxes, gt_arr)
                for pi in range(len(op_boxes)):
                    ious = iou_mat[pi].copy()
                    ious[matched_gt] = -1.0
                    best_g = int(np.argmax(ious))
                    if ious[best_g] >= 0.50:
                        matched_gt[best_g] = True
                        op_tp += 1
                        if small_arr[best_g]:
                            op_small_tp += 1
                    else:
                        op_fp += 1
                op_fn += int((~matched_gt).sum())
            else:
                op_fp += len(op_boxes)
                op_fn += len(gt_arr)
        else:
            op_fn += len(gt_arr)

    total_gt = sum(len(g) for g in gt_per_img)
    all_preds.sort(key=lambda x: -x[0])

    aps = []
    for thr in iou_thresholds:
        matched_flags = [np.zeros(len(g), dtype=bool) for g in gt_per_img]
        tps = np.zeros(len(all_preds), dtype=np.float32)
        fps = np.zeros(len(all_preds), dtype=np.float32)
        for pi, (_conf, img_idx, pbox) in enumerate(all_preds):
            gboxes = gt_per_img[img_idx]
            if len(gboxes) == 0:
                fps[pi] = 1.0
                continue
            ious = _box_iou_matrix(pbox.reshape(1, 4), gboxes)[0]
            ious[matched_flags[img_idx]] = -1.0
            best_g = int(np.argmax(ious))
            if ious[best_g] >= thr:
                matched_flags[img_idx][best_g] = True
                tps[pi] = 1.0
            else:
                fps[pi] = 1.0
        cum_tp = np.cumsum(tps)
        cum_fp = np.cumsum(fps)
        recalls = cum_tp / max(1, total_gt)
        precisions = cum_tp / np.maximum(1e-9, cum_tp + cum_fp)
        aps.append(_compute_ap(recalls, precisions))

    prec = op_tp / max(1, op_tp + op_fp)
    rec = op_tp / max(1, op_tp + op_fn)
    f1 = 2 * prec * rec / max(1e-9, prec + rec)
    small_rec = op_small_tp / max(1, op_small_total) if op_small_total > 0 else None

    return {
        "num_images": len(img_paths),
        "total_gt_boxes": int(total_gt),
        "small_gt_boxes": int(op_small_total),
        "mAP50": round(float(aps[0]), 4),
        "mAP50_95": round(float(np.mean(aps)), 4),
        "precision_at_50": round(float(prec), 4),
        "recall_at_50": round(float(rec), 4),
        "f1_at_50": round(float(f1), 4),
        "small_item_recall_at_50": round(float(small_rec), 4) if small_rec is not None else None,
    }


def export_and_verify_yolo(model_pt: Path, out_onnx: Path, imgsz: int = 640) -> dict[str, Any]:
    """Export YOLO11 nc=1 to ONNX opset 17, simplify, and verify ORT parity + CPU latency."""
    model = YOLO(str(model_pt))
    exported = Path(
        model.export(
            format="onnx",
            imgsz=imgsz,
            opset=17,
            simplify=True,
            dynamic=False,
        )
    )
    out_onnx.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exported, out_onnx)

    # Raw PyTorch parity closure
    pt_net = YOLO(str(model_pt)).model.eval().cpu()

    def pt_raw_fn(arr: np.ndarray) -> np.ndarray:
        with torch.no_grad():
            t = torch.from_numpy(arr)
            y = pt_net(t)
            if isinstance(y, (tuple, list)):
                y = y[0]
            return y.cpu().numpy()

    return verify_detector_onnx(out_onnx, pt_raw_fn, imgsz=imgsz, num_threads=4)


def run_experiments(
    dataset_root: Path,
    work_dir: Path,
    results_dir: Path,
    epochs_stage1: int = 20,
    epochs_stage2: int = 10,
    epochs_d4: int = 20,
    batch_size: int = 32,
    run_d4: bool = True,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    detector_dir = dataset_root / "detector"
    work_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)
    yamls = _resolve_detector_yamls(detector_dir, work_dir)

    in_domain_imgs = detector_dir / "images" / "test"
    in_domain_lbls = detector_dir / "labels" / "test"
    openset_imgs = detector_dir / "images" / "openset_test"
    openset_lbls = detector_dir / "labels" / "openset_test"
    # Also evaluate VN checkout subset (vn_test_*.jpg) separately inside in-domain test
    device = 0 if torch.cuda.is_available() else "cpu"
    runs: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # D0: Pretrained COCO YOLO11s (Zero-Shot, all classes -> product)
    # ------------------------------------------------------------------
    print("\n=== [D0] Pretrained YOLO11s (COCO Zero-Shot, class-agnostic collapse) ===")
    t0 = time.time()
    d0_model = YOLO("yolo11s.pt")
    d0_in = evaluate_class_agnostic_detector(d0_model, in_domain_imgs, in_domain_lbls)
    d0_ck = evaluate_class_agnostic_detector(d0_model, in_domain_imgs, in_domain_lbls, exclude_prefix="sku110k")
    d0_os = evaluate_class_agnostic_detector(d0_model, openset_imgs, openset_lbls)
    runs["D0_yolo11s_coco_pretrained"] = {
        "model": "yolo11s.pt (COCO pretrained, zero-shot)",
        "mode": "pretrained_zero_shot_collapsed",
        "in_domain_test": d0_in,
        "checkout_test": d0_ck,
        "openset_test": d0_os,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(f"  D0 Checkout: mAP50={d0_ck['mAP50']} Recall={d0_ck['recall_at_50']} | In-Domain mAP50={d0_in['mAP50']} | Open-Set Recall={d0_os['recall_at_50']}")

    # Common Stage 1 & Stage 2 training hyperparams matching model_techniques_research.md
    s1_kwargs = dict(
        imgsz=640,
        batch=batch_size,
        epochs=epochs_stage1,
        optimizer="AdamW",
        lr0=1e-3,
        lrf=0.05,
        weight_decay=5e-4,
        mosaic=1.0,
        close_mosaic=min(5, max(1, epochs_stage1 // 4)),
        copy_paste=0.3,
        mixup=0.05,
        fliplr=0.5,
        flipud=0.1,
        degrees=15.0,
        scale=0.5,
        translate=0.1,
        seed=seed,
        device=device,
        workers=4,
        exist_ok=True,
        verbose=False,
    )
    s2_kwargs = dict(
        imgsz=640,
        batch=batch_size,
        epochs=epochs_stage2,
        optimizer="AdamW",
        lr0=3e-4,
        lrf=0.05,
        weight_decay=5e-4,
        mosaic=0.5,
        close_mosaic=min(4, max(1, epochs_stage2 // 2)),
        copy_paste=0.2,
        mixup=0.0,
        fliplr=0.5,
        flipud=0.1,
        degrees=15.0,
        scale=0.4,
        translate=0.1,
        seed=seed,
        device=device,
        workers=4,
        exist_ok=True,
        verbose=False,
    )

    # ------------------------------------------------------------------
    # D1: YOLO11n (nc=1) Stage 1 + Stage 2
    # ------------------------------------------------------------------
    print("\n=== [D1] YOLO11n (nc=1) Stage 1 + Stage 2 Fine-Tuning ===")
    t0 = time.time()
    d1_s1 = YOLO("yolo11n.pt")
    d1_s1.train(data=str(yamls["stage1"]), project=str(work_dir / "runs"), name="d1_stage1", **s1_kwargs)
    d1_s1_best = work_dir / "runs" / "d1_stage1" / "weights" / "best.pt"

    d1_s2 = YOLO(str(d1_s1_best))
    d1_s2.train(data=str(yamls["stage2"]), project=str(work_dir / "runs"), name="d1_stage2", **s2_kwargs)
    d1_best = work_dir / "runs" / "d1_stage2" / "weights" / "best.pt"

    d1_eval = YOLO(str(d1_best))
    d1_in = evaluate_class_agnostic_detector(d1_eval, in_domain_imgs, in_domain_lbls)
    d1_ck = evaluate_class_agnostic_detector(d1_eval, in_domain_imgs, in_domain_lbls, exclude_prefix="sku110k")
    d1_os = evaluate_class_agnostic_detector(d1_eval, openset_imgs, openset_lbls)
    d1_onnx_info = export_and_verify_yolo(d1_best, work_dir / "exported" / "yolo11n_taphoa_nc1.onnx")
    runs["D1_yolo11n_nc1_tuned"] = {
        "model": "yolo11n.pt (nc=1, Stage 1 + Stage 2)",
        "mode": "class_agnostic_two_stage",
        "epochs": {"stage1": epochs_stage1, "stage2": epochs_stage2},
        "in_domain_test": d1_in,
        "checkout_test": d1_ck,
        "openset_test": d1_os,
        "onnx": d1_onnx_info,
        "best_weights": str(d1_best),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(f"  D1 Checkout: mAP50={d1_ck['mAP50']} mAP50-95={d1_ck['mAP50_95']} Recall={d1_ck['recall_at_50']} | Open-Set Recall={d1_os['recall_at_50']} | CPU={d1_onnx_info['cpu_4t_mean_ms']}ms")

    # ------------------------------------------------------------------
    # D2: YOLO11s (nc=1) Stage 1 + Stage 2
    # ------------------------------------------------------------------
    print("\n=== [D2] YOLO11s (nc=1) Stage 1 + Stage 2 Fine-Tuning ===")
    t0 = time.time()
    d2_s1 = YOLO("yolo11s.pt")
    d2_s1.train(data=str(yamls["stage1"]), project=str(work_dir / "runs"), name="d2_stage1", **s1_kwargs)
    d2_s1_best = work_dir / "runs" / "d2_stage1" / "weights" / "best.pt"

    d2_s2 = YOLO(str(d2_s1_best))
    d2_s2.train(data=str(yamls["stage2"]), project=str(work_dir / "runs"), name="d2_stage2", **s2_kwargs)
    d2_best = work_dir / "runs" / "d2_stage2" / "weights" / "best.pt"

    d2_eval = YOLO(str(d2_best))
    d2_in = evaluate_class_agnostic_detector(d2_eval, in_domain_imgs, in_domain_lbls)
    d2_ck = evaluate_class_agnostic_detector(d2_eval, in_domain_imgs, in_domain_lbls, exclude_prefix="sku110k")
    d2_os = evaluate_class_agnostic_detector(d2_eval, openset_imgs, openset_lbls)
    d2_onnx_info = export_and_verify_yolo(d2_best, work_dir / "exported" / "yolo11s_taphoa_nc1.onnx")
    runs["D2_yolo11s_nc1_tuned"] = {
        "model": "yolo11s.pt (nc=1, Stage 1 + Stage 2)",
        "mode": "class_agnostic_two_stage",
        "epochs": {"stage1": epochs_stage1, "stage2": epochs_stage2},
        "in_domain_test": d2_in,
        "checkout_test": d2_ck,
        "openset_test": d2_os,
        "onnx": d2_onnx_info,
        "best_weights": str(d2_best),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(f"  D2 Checkout: mAP50={d2_ck['mAP50']} mAP50-95={d2_ck['mAP50_95']} Recall={d2_ck['recall_at_50']} | Open-Set Recall={d2_os['recall_at_50']} | CPU={d2_onnx_info['cpu_4t_mean_ms']}ms")

    # ------------------------------------------------------------------
    # D4: YOLO11s (nc=85) Multiclass Ablation -> collapsed to nc=1
    # ------------------------------------------------------------------
    if run_d4:
        print("\n=== [D4] YOLO11s (nc=85) Multiclass Ablation (collapsed to nc=1) ===")
        t0 = time.time()
        d4_kwargs = dict(s1_kwargs)
        d4_kwargs["epochs"] = epochs_d4
        d4_model = YOLO("yolo11s.pt")
        d4_model.train(data=str(yamls["multiclass"]), project=str(work_dir / "runs"), name="d4_multiclass", **d4_kwargs)
        d4_best = work_dir / "runs" / "d4_multiclass" / "weights" / "best.pt"
        d4_eval = YOLO(str(d4_best))
        d4_in = evaluate_class_agnostic_detector(d4_eval, in_domain_imgs, in_domain_lbls)
        d4_ck = evaluate_class_agnostic_detector(d4_eval, in_domain_imgs, in_domain_lbls, exclude_prefix="sku110k")
        d4_os = evaluate_class_agnostic_detector(d4_eval, openset_imgs, openset_lbls)
        runs["D4_yolo11s_nc85_collapsed"] = {
            "model": "yolo11s.pt (nc=85 multiclass -> collapsed nc=1)",
            "mode": "multiclass_ablation_collapsed",
            "epochs": {"multiclass": epochs_d4},
            "in_domain_test": d4_in,
            "checkout_test": d4_ck,
            "openset_test": d4_os,
            "best_weights": str(d4_best),
            "elapsed_sec": round(time.time() - t0, 1),
        }
        print(f"  D4 Checkout: mAP50={d4_ck['mAP50']} Recall={d4_ck['recall_at_50']} | Open-Set Recall={d4_os['recall_at_50']}")

    # Pick best tuned class-agnostic detector between D1 and D2 by mAP50-95 + Open-Set Recall
    best_key = max(
        ["D1_yolo11n_nc1_tuned", "D2_yolo11s_nc1_tuned"],
        key=lambda k: runs[k]["in_domain_test"]["mAP50_95"] + 0.5 * runs[k]["openset_test"]["recall_at_50"],
    )
    shutil.copy2(runs[best_key]["best_weights"], work_dir / "best_detector.pt")

    summary = {
        "seed": seed,
        "best_detector_key": best_key,
        "best_detector_weights": str(work_dir / "best_detector.pt"),
        "runs": runs,
    }
    out_json = results_dir / "detector_metrics.json"
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nSaved detector metrics -> {out_json} (best: {best_key})")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run taphoa-mini detector experiments (D0-D4)")
    parser.add_argument("--dataset-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=Path("work/detector"))
    parser.add_argument("--results-dir", type=Path, default=Path("results"))
    parser.add_argument("--epochs-stage1", type=int, default=20)
    parser.add_argument("--epochs-stage2", type=int, default=10)
    parser.add_argument("--epochs-d4", type=int, default=20)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--skip-d4", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    run_experiments(
        dataset_root=args.dataset_root,
        work_dir=args.work_dir,
        results_dir=args.results_dir,
        epochs_stage1=args.epochs_stage1,
        epochs_stage2=args.epochs_stage2,
        epochs_d4=args.epochs_d4,
        batch_size=args.batch_size,
        run_d4=not args.skip_d4,
        seed=args.seed,
    )


if __name__ == "__main__":
    main()
