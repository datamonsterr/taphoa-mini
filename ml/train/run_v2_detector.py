#!/usr/bin/env python3
"""Wave 4B (#490) V2 Detector Training, Tiled Small-Item Eval & Architecture Exploration.

Trains & archives all 3 V2 detectors directly to HuggingFace (`datamonsterr/taphoa-vn-recognition-models`):
  - D1_v2_yolo11n_nc1: Fast YOLO11n (nc=1) on V2 data (12% SKU-110K + 150 hard-neg scenes in Stage 2)
  - D2_v2_yolo11s_nc1: Primary YOLO11s (nc=1) on V2 data + imgsz=800 & 2x2 tiled shelf eval (<32px recall)
  - D3_v2_rtdetr_l_nc1: RT-DETR-L (nc=1, NMS-free transformer) on V2 data
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
import torch
from huggingface_hub import HfApi, hf_hub_download
from PIL import Image
from ultralytics import RTDETR, YOLO

TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRAIN_DIR.parents[1]
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import set_seed, verify_detector_onnx  # noqa: E402
from run_detector_experiments import (  # noqa: E402
    _box_iou_matrix,
    _compute_ap,
    _resolve_detector_yamls,
    evaluate_class_agnostic_detector,
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_v2_dataset_on_colab(
    dataset_root: Path,
    dataset_repo: str = "datamonsterr/taphoa-vn-100sku-dataset",
) -> Path:
    """Download & unpack v2/detector_v2.tar.gz from HF if not already present."""
    det_dir = dataset_root / "detector"
    if (det_dir / "stage2_train.txt").exists():
        print(f"[v2-det] Using existing V2 detector dataset at {det_dir}")
        return det_dir
    dataset_root.mkdir(parents=True, exist_ok=True)
    print(f"[v2-det] Downloading v2/detector_v2.tar.gz from {dataset_repo}...")
    t0 = time.time()
    tar_path = hf_hub_download(
        repo_id=dataset_repo,
        filename="v2/detector_v2.tar.gz",
        repo_type="dataset",
    )
    with tarfile.open(tar_path, "r:gz") as tf:
        tf.extractall(dataset_root)
    print(f"[v2-det] Unpacked detector_v2 in {time.time() - t0:.1f}s -> {det_dir}")
    return det_dir


def _nms_xyxy(boxes: np.ndarray, scores: np.ndarray, iou_thr: float = 0.50) -> np.ndarray:
    if len(boxes) == 0:
        return np.zeros((0,), dtype=np.int64)
    order = np.argsort(-scores)
    keep: list[int] = []
    while len(order) > 0:
        i = int(order[0])
        keep.append(i)
        if len(order) == 1:
            break
        rest = order[1:]
        ious = _box_iou_matrix(boxes[i : i + 1], boxes[rest])[0]
        order = rest[ious <= iou_thr]
    return np.asarray(keep, dtype=np.int64)


def evaluate_tiled_detector(
    model: Any,
    images_dir: Path,
    labels_dir: Path,
    imgsz: int = 640,
    op_conf: float = 0.25,
    nms_iou: float = 0.50,
    tile_overlap: float = 0.20,
    only_prefix: str | None = None,
) -> dict[str, Any]:
    """2x2 tiled + full-frame fused evaluation for lifting <32px dense shelf small-item recall."""
    img_paths = sorted(
        [
            p
            for p in images_dir.iterdir()
            if p.suffix.lower() in (".jpg", ".jpeg", ".png")
            and (only_prefix is None or p.name.startswith(only_prefix))
        ]
    )
    iou_thresholds = np.linspace(0.50, 0.95, 10)
    all_preds: list[tuple[float, int, np.ndarray]] = []
    gt_per_img: list[np.ndarray] = []
    op_tp = op_fp = op_fn = op_small_tp = op_small_total = 0

    for idx, img_path in enumerate(img_paths):
        im = Image.open(img_path).convert("RGB")
        w, h = im.size
        lbl_path = labels_dir / f"{img_path.stem}.txt"
        gt_boxes, gt_small = [], []
        if lbl_path.exists():
            for line in lbl_path.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) < 5:
                    continue
                cx, cy, bw, bh = map(float, parts[1:5])
                gt_boxes.append([(cx - bw / 2) * w, (cy - bh / 2) * h, (cx + bw / 2) * w, (cy + bh / 2) * h])
                gt_small.append((bw * bh) < (32.0 / 640.0) ** 2)
        gt_arr = np.asarray(gt_boxes, dtype=np.float32).reshape(-1, 4)
        small_arr = np.asarray(gt_small, dtype=bool)
        gt_per_img.append(gt_arr)
        op_small_total += int(small_arr.sum())

        # Full image + 2x2 overlapping tiles
        tile_w = int(round(w * (0.5 + tile_overlap / 2.0)))
        tile_h = int(round(h * (0.5 + tile_overlap / 2.0)))
        tiles = [
            (0, 0, w, h),
            (0, 0, tile_w, tile_h),
            (max(0, w - tile_w), 0, w, tile_h),
            (0, max(0, h - tile_h), tile_w, h),
            (max(0, w - tile_w), max(0, h - tile_h), w, h),
        ]
        cand_boxes, cand_scores = [], []
        for tx0, ty0, tx1, ty1 in tiles:
            crop = im.crop((tx0, ty0, tx1, ty1))
            res = model.predict(
                source=crop,
                imgsz=imgsz,
                conf=0.05,
                iou=0.55,
                max_det=300,
                agnostic_nms=True,
                verbose=False,
            )[0]
            if res.boxes is not None and len(res.boxes) > 0:
                b = res.boxes.xyxy.cpu().numpy().astype(np.float32)
                c = res.boxes.conf.cpu().numpy().astype(np.float32)
                b[:, [0, 2]] += tx0
                b[:, [1, 3]] += ty0
                cand_boxes.append(b)
                cand_scores.append(c)

        if cand_boxes:
            boxes_all = np.concatenate(cand_boxes, axis=0)
            scores_all = np.concatenate(cand_scores, axis=0)
            keep_nms = _nms_xyxy(boxes_all, scores_all, iou_thr=nms_iou)
            xyxy = boxes_all[keep_nms]
            confs = scores_all[keep_nms]
            for box, conf in zip(xyxy, confs):
                all_preds.append((float(conf), idx, box))
            keep = confs >= op_conf
            op_boxes = xyxy[keep]
            op_confs = confs[keep]
            op_boxes = op_boxes[np.argsort(-op_confs)]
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
        aps.append(_compute_ap(cum_tp / max(1, total_gt), cum_tp / np.maximum(1e-9, cum_tp + cum_fp)))

    prec = op_tp / max(1, op_tp + op_fp)
    rec = op_tp / max(1, op_tp + op_fn)
    f1 = 2 * prec * rec / max(1e-9, prec + rec)
    small_rec = op_small_tp / max(1, op_small_total) if op_small_total > 0 else None
    return {
        "num_images": len(img_paths),
        "total_gt": total_gt,
        "mAP50": round(aps[0], 4),
        "mAP50_95": round(float(np.mean(aps)), 4),
        "precision_at_50": round(prec, 4),
        "recall_at_50": round(rec, 4),
        "f1_at_50": round(f1, 4),
        "small_item_count": op_small_total,
        "small_item_recall_at_50": round(small_rec, 4) if small_rec is not None else None,
        "op_tp": op_tp,
        "op_fp": op_fp,
        "op_fn": op_fn,
    }


def benchmark_generic_onnx(onnx_path: Path, imgsz: int = 640, num_threads: int = 4) -> dict[str, Any]:
    """Benchmark ORT CPU latency and verify output shapes for any detector ONNX (YOLO or RT-DETR)."""
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = num_threads
    opts.inter_op_num_threads = 1
    sess = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
    inp = sess.get_inputs()[0]
    out_names = [o.name for o in sess.get_outputs()]
    dummy = np.random.rand(1, 3, imgsz, imgsz).astype(np.float32)
    for _ in range(2):
        outs = sess.run(out_names, {inp.name: dummy})
    times = []
    for _ in range(10):
        t0 = time.perf_counter()
        outs = sess.run(out_names, {inp.name: dummy})
        times.append((time.perf_counter() - t0) * 1000.0)
    return {
        "onnx_path": str(onnx_path.name),
        "onnx_size_mb": round(onnx_path.stat().st_size / (1024 * 1024), 2),
        "input_name": inp.name,
        "input_shape": list(inp.shape),
        "output_names": out_names,
        "output_shapes": [list(o.shape) for o in outs],
        "cpu_4t_mean_ms": round(float(np.mean(times)), 2),
        "cpu_4t_median_ms": round(float(np.median(times)), 2),
        "cpu_4t_p95_ms": round(float(np.percentile(times, 95)), 2),
        "ort_threads": num_threads,
    }


def upload_run_checkpoint(
    run_dir: Path,
    run_id: str,
    architecture: str,
    notes: str,
    model_repo: str = "datamonsterr/taphoa-vn-recognition-models",
    skip_upload: bool = False,
) -> None:
    """Compute SHA-256 manifest and immediately push run_dir to HuggingFace."""
    checksums = {}
    for p in sorted(run_dir.rglob("*")):
        if p.is_file() and p.name != "sha256.json":
            checksums[p.relative_to(run_dir).as_posix()] = {
                "sha256": sha256_file(p),
                "size_bytes": p.stat().st_size,
            }
    (run_dir / "sha256.json").write_text(json.dumps(checksums, indent=2) + "\n", encoding="utf-8")

    if skip_upload:
        print(f"[v2-det] --skip-upload set; kept {run_id} locally in {run_dir}")
        return

    cmd = [
        sys.executable,
        str(REPO_ROOT / "ml/scripts/upload_to_hf.py"),
        "--upload-checkpoint",
        str(run_dir),
        "--run-id",
        run_id,
        "--track",
        "detector",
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


def run_v2_detectors(
    dataset_root: Path,
    work_dir: Path,
    out_metrics: Path,
    model_repo: str,
    selected_runs: list[str],
    stage1_epochs: int = 8,
    stage2_epochs: int = 8,
    rtdetr_s1_epochs: int = 8,
    rtdetr_s2_epochs: int = 6,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    device = 0 if torch.cuda.is_available() else "cpu"
    det_dir = ensure_v2_dataset_on_colab(dataset_root)
    work_dir.mkdir(parents=True, exist_ok=True)
    yamls = _resolve_detector_yamls(det_dir, work_dir)

    test_img_dir = det_dir / "images" / "test"
    test_lbl_dir = det_dir / "labels" / "test"
    os_img_dir = det_dir / "images" / "openset_test"
    os_lbl_dir = det_dir / "labels" / "openset_test"
    sample_test_imgs = sorted([p for p in test_img_dir.glob("*.jpg") if p.name.startswith("vn_test")])[:10]

    results: dict[str, Any] = {
        "schema_version": 2,
        "wave": "V2",
        "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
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

    # 1) D1_v2_yolo11n_nc1 and D2_v2_yolo11s_nc1
    yolo_specs = [
        ("D1_v2_yolo11n_nc1", "yolo11n.pt", 32, "YOLO11n (nc=1) V2 w/ 12% SKU-110K + 150 hard-neg"),
        ("D2_v2_yolo11s_nc1", "yolo11s.pt", 32, "YOLO11s (nc=1) V2 w/ 12% SKU-110K + 150 hard-neg + tiled eval"),
    ]
    for run_id, base_pt, batch_sz, desc in yolo_specs:
        if selected_runs and run_id not in selected_runs:
            continue
        print(f"\n=== [{run_id}] Training Stage 1 ({stage1_epochs} ep) + Stage 2 ({stage2_epochs} ep) ===")
        t0 = time.time()
        best_pt_path = work_dir / "runs" / f"{run_id}_s2" / "weights" / "best.pt"
        if best_pt_path.exists():
            print(f"[{run_id}] Reusing existing trained checkpoint {best_pt_path}")
            train_sec = 0.0
        else:
            m1 = YOLO(base_pt)
            m1.train(
                data=str(yamls["stage1"]),
                epochs=stage1_epochs,
                imgsz=640,
                batch=batch_sz,
                device=device,
                project=str(work_dir / "runs"),
                name=f"{run_id}_s1",
                exist_ok=True,
                seed=seed,
                workers=2,
                verbose=False,
                plots=False,
            )
            s1_best = work_dir / "runs" / f"{run_id}_s1" / "weights" / "best.pt"
            m2 = YOLO(str(s1_best))
            m2.train(
                data=str(yamls["stage2"]),
                epochs=stage2_epochs,
                imgsz=640,
                batch=batch_sz,
                lr0=0.002,
                device=device,
                project=str(work_dir / "runs"),
                name=f"{run_id}_s2",
                exist_ok=True,
                seed=seed,
                workers=2,
                verbose=False,
                plots=False,
            )
            train_sec = round(time.time() - t0, 1)
        best_model = YOLO(str(best_pt_path))

        checkout_ev = evaluate_class_agnostic_detector(
            best_model, test_img_dir, test_lbl_dir, imgsz=640, exclude_prefix="sku110k_"
        )
        indomain_ev = evaluate_class_agnostic_detector(
            best_model, test_img_dir, test_lbl_dir, imgsz=640
        )
        openset_ev = evaluate_class_agnostic_detector(
            best_model, os_img_dir, os_lbl_dir, imgsz=640
        )

        extra_evals: dict[str, Any] = {}
        if run_id == "D2_v2_yolo11s_nc1":
            print(f"[{run_id}] Evaluating imgsz=800 and 2x2 tiled inference on SKU-110K dense shelves...")
            extra_evals["in_domain_imgsz800"] = evaluate_class_agnostic_detector(
                best_model, test_img_dir, test_lbl_dir, imgsz=800
            )
            extra_evals["sku110k_tiled_2x2"] = evaluate_tiled_detector(
                best_model, test_img_dir, test_lbl_dir, imgsz=640, only_prefix="sku110k_"
            )

        # Export ONNX opset 17 & verify parity
        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(best_pt_path, run_export_dir / "best.pt")
        exported = Path(best_model.export(format="onnx", imgsz=640, opset=17, simplify=False, dynamic=False))
        onnx_dst = run_export_dir / f"{run_id}.onnx"
        shutil.copy2(exported, onnx_dst)
        parity = verify_detector_onnx(onnx_path=onnx_dst, pytorch_raw_fn=None, imgsz=640, num_threads=4)

        run_payload = {
            "run_id": run_id,
            "architecture": base_pt,
            "mode": "class_agnostic_nc1_v2",
            "train_seconds": train_sec,
            "config": {
                "base_model": base_pt,
                "stage1_epochs": stage1_epochs,
                "stage2_epochs": stage2_epochs,
                "imgsz": 640,
                "batch": batch_sz,
                "stage2_sku110k_ratio": 0.12,
                "hard_neg_scenes": 150,
            },
            "metrics": {
                "checkout_mAP50": checkout_ev["mAP50"],
                "checkout_mAP50_95": checkout_ev["mAP50_95"],
                "checkout_precision": checkout_ev["precision_at_50"],
                "checkout_recall": checkout_ev["recall_at_50"],
                "in_domain_mAP50": indomain_ev["mAP50"],
                "in_domain_small_recall": indomain_ev["small_item_recall_at_50"],
                "openset_mAP50": openset_ev["mAP50"],
                "openset_precision": openset_ev["precision_at_50"],
                "openset_recall": openset_ev["recall_at_50"],
            },
            "checkout_test": checkout_ev,
            "in_domain_test": indomain_ev,
            "openset_test": openset_ev,
            "extra_evals": extra_evals,
            "onnx_parity": parity,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(run_payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(run_payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = run_payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Checkout mAP50={checkout_ev['mAP50']:.4f} | "
            f"OpenSet P={openset_ev['precision_at_50']:.4f} R={openset_ev['recall_at_50']:.4f} | "
            f"SmallRec={indomain_ev['small_item_recall_at_50']} | ORT={parity['cpu_4t_mean_ms']}ms"
        )
        if extra_evals:
            print(
                f"  [{run_id}] imgsz=800 SmallRec={extra_evals['in_domain_imgsz800']['small_item_recall_at_50']} | "
                f"2x2 Tiled SKU110K SmallRec={extra_evals['sku110k_tiled_2x2']['small_item_recall_at_50']}"
            )
        upload_run_checkpoint(run_export_dir, run_id, base_pt, desc, model_repo, skip_upload)

    # 2) D3_v2_rtdetr_l_nc1 (New NMS-free Transformer Architecture)
    run_id = "D3_v2_rtdetr_l_nc1"
    if not selected_runs or run_id in selected_runs:
        print(f"\n=== [{run_id}] Training RT-DETR-L (nc=1, NMS-free Transformer) ===")
        t0 = time.time()
        rt1 = RTDETR("rtdetr-l.pt")
        rt1.train(
            data=str(yamls["stage1"]),
            epochs=rtdetr_s1_epochs,
            imgsz=640,
            batch=16,
            device=device,
            project=str(work_dir / "runs"),
            name=f"{run_id}_s1",
            exist_ok=True,
            seed=seed,
            workers=2,
            verbose=False,
            plots=False,
        )
        s1_best = work_dir / "runs" / f"{run_id}_s1" / "weights" / "best.pt"
        rt2 = RTDETR(str(s1_best))
        rt2.train(
            data=str(yamls["stage2"]),
            epochs=rtdetr_s2_epochs,
            imgsz=640,
            batch=16,
            lr0=1e-4,
            device=device,
            project=str(work_dir / "runs"),
            name=f"{run_id}_s2",
            exist_ok=True,
            seed=seed,
            workers=2,
            verbose=False,
            plots=False,
        )
        best_pt_path = work_dir / "runs" / f"{run_id}_s2" / "weights" / "best.pt"
        best_rt = RTDETR(str(best_pt_path))
        train_sec = round(time.time() - t0, 1)

        checkout_ev = evaluate_class_agnostic_detector(
            best_rt, test_img_dir, test_lbl_dir, imgsz=640, exclude_prefix="sku110k_"
        )
        indomain_ev = evaluate_class_agnostic_detector(
            best_rt, test_img_dir, test_lbl_dir, imgsz=640
        )
        openset_ev = evaluate_class_agnostic_detector(
            best_rt, os_img_dir, os_lbl_dir, imgsz=640
        )

        run_export_dir = work_dir / "exports" / run_id
        run_export_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(best_pt_path, run_export_dir / "best.pt")

        onnx_bench: dict[str, Any] = {}
        try:
            exported = Path(best_rt.export(format="onnx", imgsz=640, opset=17, simplify=False, dynamic=False))
            onnx_dst = run_export_dir / f"{run_id}.onnx"
            shutil.copy2(exported, onnx_dst)
            onnx_bench = benchmark_generic_onnx(onnx_dst, imgsz=640, num_threads=4)
            onnx_bench["passed"] = True
        except Exception as exc:
            onnx_bench = {"passed": False, "error": str(exc)}

        run_payload = {
            "run_id": run_id,
            "architecture": "rtdetr-l.pt",
            "mode": "class_agnostic_nc1_rtdetr_v2",
            "train_seconds": train_sec,
            "config": {
                "base_model": "rtdetr-l.pt",
                "stage1_epochs": rtdetr_s1_epochs,
                "stage2_epochs": rtdetr_s2_epochs,
                "imgsz": 640,
                "batch": 16,
                "stage2_sku110k_ratio": 0.12,
                "hard_neg_scenes": 150,
            },
            "metrics": {
                "checkout_mAP50": checkout_ev["mAP50"],
                "checkout_mAP50_95": checkout_ev["mAP50_95"],
                "checkout_precision": checkout_ev["precision_at_50"],
                "checkout_recall": checkout_ev["recall_at_50"],
                "in_domain_mAP50": indomain_ev["mAP50"],
                "in_domain_small_recall": indomain_ev["small_item_recall_at_50"],
                "openset_mAP50": openset_ev["mAP50"],
                "openset_precision": openset_ev["precision_at_50"],
                "openset_recall": openset_ev["recall_at_50"],
            },
            "checkout_test": checkout_ev,
            "in_domain_test": indomain_ev,
            "openset_test": openset_ev,
            "onnx_parity": onnx_bench,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(run_payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(run_payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = run_payload
        _save_all()
        print(
            f"[{run_id}] Done in {train_sec}s | Checkout mAP50={checkout_ev['mAP50']:.4f} | "
            f"OpenSet P={openset_ev['precision_at_50']:.4f} R={openset_ev['recall_at_50']:.4f} | "
            f"SmallRec={indomain_ev['small_item_recall_at_50']} | ORT={onnx_bench.get('cpu_4t_mean_ms')}ms"
        )
        upload_run_checkpoint(
            run_export_dir,
            run_id,
            "rtdetr-l.pt",
            "RT-DETR-L (nc=1, NMS-free transformer) trained on V2 data",
            model_repo,
            skip_upload,
        )

    return results


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run V2 Detector Experiments on Colab GPU (#490).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_dataset_v2"))
    p.add_argument("--work-dir", type=Path, default=Path("/content/taphoa_v2_det"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v2_det/v2_detector_metrics.json"))
    p.add_argument("--model-repo", type=str, default="datamonsterr/taphoa-vn-recognition-models")
    p.add_argument("--runs", nargs="*", default=[], help="Optional subset of run_ids to execute.")
    p.add_argument("--stage1-epochs", type=int, default=8)
    p.add_argument("--stage2-epochs", type=int, default=8)
    p.add_argument("--rtdetr-s1-epochs", type=int, default=8)
    p.add_argument("--rtdetr-s2-epochs", type=int, default=6)
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_v2_detectors(
        dataset_root=args.dataset_root,
        work_dir=args.work_dir,
        out_metrics=args.out_metrics,
        model_repo=args.model_repo,
        selected_runs=args.runs,
        stage1_epochs=args.stage1_epochs,
        stage2_epochs=args.stage2_epochs,
        rtdetr_s1_epochs=args.rtdetr_s1_epochs,
        rtdetr_s2_epochs=args.rtdetr_s2_epochs,
        skip_upload=args.skip_upload,
        seed=args.seed,
    )
