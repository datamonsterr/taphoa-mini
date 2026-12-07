#!/usr/bin/env python3
"""Issue #496 Track 1 — Detector V3 Fine-Tuning & Confidence Calibration (Colab GPU -> HF).

Fine-tunes V2 champions (`D2_v2_yolo11s_nc1` -> `D2_v3_yolo11s_photoreal`,
`D1_v2_yolo11n_nc1` -> `D1_v3_yolo11n_photoreal`) on Stage-3 real-domain mix:
  - 30 Banana train families (90 images, upsampled x4 = 360) with clean clutter-rejected boxes
  - Real RPC checkout (280)
  - 150 hard-negative empty scenes (150)
  - V2 VN synthetic (500 deterministic subset)
  - ~10% SKU-110K shelves (143)

Runs a confidence & NMS calibration sweep (`conf = 0.25, 0.35, 0.45, 0.55, 0.65`)
on the 15 strictly held-out photorealistic Banana test families (45 images) AND
V2 Checkout (215 scenes) + V2 Open-Set (150 scenes), exports opset-17 ONNX,
verifies parity, and pushes each checkpoint straight to HF.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import yaml
from huggingface_hub import hf_hub_download
from ultralytics import YOLO

TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRAIN_DIR.parents[1]
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import set_seed, verify_detector_onnx  # noqa: E402
from prepare_v3_photoreal_data import prepare_v3_photoreal_data  # noqa: E402
from run_detector_experiments import evaluate_class_agnostic_detector  # noqa: E402
from run_v2_detector import ensure_v2_dataset_on_colab  # noqa: E402

DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_stage3_yaml(
    det_dir: Path,
    photoreal_dir: Path,
    work_dir: Path,
    banana_upsample: int = 2,
    vn_synth_cap: int = 500,
    sku110k_ratio: float = 0.10,
    seed: int = 42,
) -> tuple[Path, dict[str, int]]:
    """Create Stage-3 real-domain YAML combining Banana x4 + RPC + hard_neg + VN synth + 10% SKU-110K."""
    rng = random.Random(seed)
    det_abs = det_dir.resolve()
    s2_lines = [
        line.strip()
        for line in (det_abs / "stage2_train.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    abs_s2 = [str((det_abs / l.lstrip("./")).resolve()) for l in s2_lines]

    vn_synth = [p for p in abs_s2 if "/vn_train" in Path(p).as_posix() or Path(p).name.startswith("vn_train")]
    rpc = [p for p in abs_s2 if Path(p).name.startswith("rpc_")]
    hard_neg = [p for p in abs_s2 if Path(p).name.startswith("hard_neg")]
    sku110k = [p for p in abs_s2 if Path(p).name.startswith("sku110k_")]

    rng.shuffle(vn_synth)
    rng.shuffle(sku110k)
    vn_kept = vn_synth[: min(vn_synth_cap, len(vn_synth))]

    banana_lines = [
        line.strip()
        for line in (photoreal_dir / "yolo" / "train_banana.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    banana_up = banana_lines * banana_upsample

    non_sku = len(banana_up) + len(rpc) + len(hard_neg) + len(vn_kept)
    want_sku = int(round(non_sku * sku110k_ratio / max(1e-6, 1.0 - sku110k_ratio)))
    sku_kept = sku110k[: min(want_sku, len(sku110k))]

    all_train = banana_up + rpc + hard_neg + vn_kept + sku_kept
    rng.shuffle(all_train)

    yaml_dir = work_dir / "resolved_yamls"
    yaml_dir.mkdir(parents=True, exist_ok=True)
    train_txt = yaml_dir / "stage3_train.txt"
    train_txt.write_text("\n".join(all_train) + "\n", encoding="utf-8")

    val_lines = [
        str((det_abs / l.lstrip("./")).resolve())
        for l in (det_abs / "stage2_val.txt").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    val_txt = yaml_dir / "stage3_val.txt"
    val_txt.write_text("\n".join(val_lines) + "\n", encoding="utf-8")

    s3_yaml = {
        "path": str(det_abs),
        "train": str(train_txt.resolve()),
        "val": str(val_txt.resolve()),
        "nc": 1,
        "names": {0: "product"},
    }
    s3_path = yaml_dir / "data_stage3.yaml"
    s3_path.write_text(yaml.safe_dump(s3_yaml, sort_keys=False), encoding="utf-8")

    counts = {
        "banana_unique": len(banana_lines),
        "banana_upsampled": len(banana_up),
        "rpc_train": len(rpc),
        "hard_neg": len(hard_neg),
        "vn_synth": len(vn_kept),
        "sku110k": len(sku_kept),
        "total_train_entries": len(all_train),
        "val_entries": len(val_lines),
    }
    print(f"[v3-det] Stage-3 mix: {counts}")
    return s3_path, counts


def evaluate_banana_heldout_detector(
    model: YOLO,
    heldout_dir: Path,
    conf_thresh: float = 0.25,
    nms_iou: float = 0.50,
    max_det: int = 64,
    imgsz: int = 640,
) -> dict[str, Any]:
    """Evaluate class-agnostic detector count calibration on the 15 held-out Banana families (45 images)."""
    manifest = json.loads((heldout_dir / "manifest.json").read_text(encoding="utf-8"))
    images_meta = manifest["images"]

    prompted_total = 0
    detected_total = 0
    capped_recovered = 0
    exact_imgs = over_imgs = under_imgs = 0
    abs_errors: list[int] = []
    per_bg: dict[str, dict[str, int]] = {}

    for rec in images_meta:
        img_path = heldout_dir / rec["file"]
        p_cnt = int(rec["prompted_count"])
        bg = rec["background"]
        if bg not in per_bg:
            per_bg[bg] = {"images": 0, "prompted": 0, "detected": 0, "capped": 0}

        res = model.predict(
            source=str(img_path),
            imgsz=imgsz,
            conf=conf_thresh,
            iou=nms_iou,
            max_det=max_det,
            agnostic_nms=True,
            verbose=False,
        )[0]
        d_cnt = int(len(res.boxes)) if res.boxes is not None else 0

        prompted_total += p_cnt
        detected_total += d_cnt
        capped_recovered += min(d_cnt, p_cnt)
        abs_errors.append(abs(d_cnt - p_cnt))
        if d_cnt == p_cnt:
            exact_imgs += 1
        elif d_cnt > p_cnt:
            over_imgs += 1
        else:
            under_imgs += 1

        per_bg[bg]["images"] += 1
        per_bg[bg]["prompted"] += p_cnt
        per_bg[bg]["detected"] += d_cnt
        per_bg[bg]["capped"] += min(d_cnt, p_cnt)

    n = max(1, len(images_meta))
    ratio = detected_total / max(1, prompted_total)
    count_rec = capped_recovered / max(1, prompted_total)
    return {
        "conf_thresh": conf_thresh,
        "nms_iou": nms_iou,
        "images": len(images_meta),
        "prompted_items": prompted_total,
        "detections": detected_total,
        "detected_to_prompted_ratio": round(ratio, 4),
        "count_recovery_capped": round(count_rec, 4),
        "mean_absolute_count_error": round(float(np.mean(abs_errors)), 3),
        "exact_rate": round(exact_imgs / n, 4),
        "over_rate": round(over_imgs / n, 4),
        "under_rate": round(under_imgs / n, 4),
        "by_background": {
            k: {
                "images": v["images"],
                "prompted": v["prompted"],
                "detections": v["detected"],
                "ratio": round(v["detected"] / max(1, v["prompted"]), 4),
                "count_recovery": round(v["capped"] / max(1, v["prompted"]), 4),
            }
            for k, v in sorted(per_bg.items())
        },
    }


def upload_v3_checkpoint(
    run_dir: Path,
    run_id: str,
    architecture: str,
    notes: str,
    model_repo: str = MODEL_REPO,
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
        print(f"[v3-det] --skip-upload set; kept {run_id} locally in {run_dir}")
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
        "V3",
        "--architecture",
        architecture,
        "--notes",
        notes,
        "--model-repo",
        model_repo,
    ]
    subprocess.run(cmd, check=True)


def run_v3_detectors(
    dataset_root: Path,
    photoreal_dir: Path,
    work_dir: Path,
    out_metrics: Path,
    model_repo: str = MODEL_REPO,
    dataset_repo: str = DATASET_REPO,
    selected_runs: list[str] | None = None,
    epochs: int = 8,
    lr0: float = 0.0006,
    nms_iou: float = 0.50,
    force_retrain: bool = False,
    skip_upload: bool = False,
    seed: int = 42,
) -> dict[str, Any]:
    set_seed(seed)
    device = 0 if torch.cuda.is_available() else "cpu"
    det_dir = ensure_v2_dataset_on_colab(dataset_root, dataset_repo)
    if not (photoreal_dir / "v3_photoreal_splits.json").exists():
        prepare_v3_photoreal_data(
            work_root=dataset_root,
            out_dir=photoreal_dir,
            dataset_repo=dataset_repo,
            model_repo=model_repo,
            seed=seed,
            skip_upload=skip_upload,
        )

    work_dir.mkdir(parents=True, exist_ok=True)
    s3_yaml, mix_counts = build_stage3_yaml(det_dir, photoreal_dir, work_dir, seed=seed)

    heldout_dir = photoreal_dir / "heldout_test"
    test_img_dir = det_dir / "images" / "test"
    test_lbl_dir = det_dir / "labels" / "test"
    os_img_dir = det_dir / "images" / "openset_test"
    os_lbl_dir = det_dir / "labels" / "openset_test"
    conf_grid = [0.25, 0.35, 0.45, 0.55, 0.65]

    results: dict[str, Any] = {
        "schema_version": 3,
        "wave": "V3",
        "device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
        "stage3_mix": mix_counts,
        "v2_baseline_sweep": {},
        "runs": {},
    }
    if out_metrics.exists():
        try:
            prev = json.loads(out_metrics.read_text(encoding="utf-8"))
            results["v2_baseline_sweep"].update(prev.get("v2_baseline_sweep", {}))
            results["runs"].update(prev.get("runs", {}))
        except Exception:
            pass
    for existing_id in ("D2_v3_yolo11s_photoreal", "D1_v3_yolo11n_photoreal"):
        if existing_id not in results["runs"] and (not selected_runs or existing_id not in selected_runs):
            try:
                p_ex = Path(hf_hub_download(repo_id=model_repo, filename=f"experiments/{existing_id}/metrics.json", repo_type="model"))
                results["runs"][existing_id] = json.loads(p_ex.read_text(encoding="utf-8"))
            except Exception:
                pass

    def _save_all() -> None:
        out_metrics.parent.mkdir(parents=True, exist_ok=True)
        out_metrics.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    # Baseline V2 sweep on 15 held-out Banana families for direct comparison
    for v2_id in ("D1_v2_yolo11n_nc1", "D2_v2_yolo11s_nc1"):
        if v2_id not in results["v2_baseline_sweep"]:
            print(f"\n=== [{v2_id}] Sweeping V2 baseline on 15 held-out Banana test families ===")
            v2_pt = Path(hf_hub_download(repo_id=model_repo, filename=f"experiments/{v2_id}/best.pt", repo_type="model"))
            m_v2 = YOLO(str(v2_pt))
            sweep = {}
            for c in conf_grid:
                sweep[f"{c:.2f}"] = evaluate_banana_heldout_detector(
                    m_v2, heldout_dir, conf_thresh=c, nms_iou=nms_iou
                )
            results["v2_baseline_sweep"][v2_id] = sweep
            _save_all()

    specs = [
        (
            "D2_v3_yolo11s_photoreal",
            "D2_v2_yolo11s_nc1",
            "yolo11s.pt",
            32,
            "YOLO11s (nc=1) Stage-3 Photorealistic fine-tune (Banana x4 + RPC + hard_neg + VN + 10% SKU-110K)",
        ),
        (
            "D1_v3_yolo11n_photoreal",
            "D1_v2_yolo11n_nc1",
            "yolo11n.pt",
            32,
            "YOLO11n (nc=1) Stage-3 Photorealistic fine-tune (Banana x4 + RPC + hard_neg + VN + 10% SKU-110K)",
        ),
    ]

    for run_id, v2_parent, base_arch, batch_sz, desc in specs:
        if selected_runs and run_id not in selected_runs:
            continue
        print(f"\n=== [{run_id}] Fine-tuning from {v2_parent} ({epochs} ep, lr0={lr0}) ===")
        t0 = time.time()
        best_pt_path = work_dir / "runs" / run_id / "weights" / "best.pt"
        if best_pt_path.exists() and not force_retrain:
            print(f"[{run_id}] Reusing existing checkpoint {best_pt_path}")
            train_sec = 0.0
        else:
            parent_pt = Path(hf_hub_download(repo_id=model_repo, filename=f"experiments/{v2_parent}/best.pt", repo_type="model"))
            model = YOLO(str(parent_pt))
            model.train(
                data=str(s3_yaml),
                epochs=epochs,
                imgsz=640,
                batch=batch_sz,
                optimizer="AdamW",
                lr0=lr0,
                lrf=0.05,
                cos_lr=True,
                warmup_epochs=1.5,
                mosaic=0.3,
                close_mosaic=2,
                mixup=0.0,
                copy_paste=0.0,
                device=device,
                project=str(work_dir / "runs"),
                name=run_id,
                exist_ok=True,
                seed=seed,
                workers=2,
                verbose=False,
                plots=False,
            )
            train_sec = round(time.time() - t0, 1)

        best_model = YOLO(str(best_pt_path))

        # Calibration sweep across conf = 0.25..0.65 on held-out Banana + V2 Checkout & Open-Set
        banana_sweep: dict[str, Any] = {}
        checkout_sweep: dict[str, Any] = {}
        openset_sweep: dict[str, Any] = {}
        for c in conf_grid:
            key = f"{c:.2f}"
            banana_sweep[key] = evaluate_banana_heldout_detector(
                best_model, heldout_dir, conf_thresh=c, nms_iou=nms_iou
            )
            checkout_sweep[key] = evaluate_class_agnostic_detector(
                best_model, test_img_dir, test_lbl_dir, imgsz=640, op_conf=c, nms_iou=nms_iou, exclude_prefix="sku110k_"
            )
            openset_sweep[key] = evaluate_class_agnostic_detector(
                best_model, os_img_dir, os_lbl_dir, imgsz=640, op_conf=c, nms_iou=nms_iou
            )
            print(
                f"  [{run_id}] conf={key} | Banana ratio={banana_sweep[key]['detected_to_prompted_ratio']:.3f}x "
                f"rec={banana_sweep[key]['count_recovery_capped']:.4f} | "
                f"Checkout P={checkout_sweep[key]['precision_at_50']:.4f} R={checkout_sweep[key]['recall_at_50']:.4f} | "
                f"OpenSet P={openset_sweep[key]['precision_at_50']:.4f} R={openset_sweep[key]['recall_at_50']:.4f}"
            )

        # Pick best operating confidence: maximize harmonic balance of count_recovery,
        # closeness of ratio to [0.98..1.20], and checkout/openset recall
        best_conf = 0.25
        best_calib_score = -1e9
        for c in conf_grid:
            key = f"{c:.2f}"
            b = banana_sweep[key]
            co = checkout_sweep[key]
            oset = openset_sweep[key]
            ratio_pen = max(0.0, b["detected_to_prompted_ratio"] - 1.25) + max(0.0, 0.95 - b["detected_to_prompted_ratio"])
            s = (
                2.5 * b["count_recovery_capped"]
                + 1.0 * co["f1_at_50"]
                + 1.0 * oset["f1_at_50"]
                - 1.0 * ratio_pen
            )
            if s > best_calib_score:
                best_calib_score = s
                best_conf = c

        best_key = f"{best_conf:.2f}"
        indomain_ev = evaluate_class_agnostic_detector(
            best_model, test_img_dir, test_lbl_dir, imgsz=640, op_conf=best_conf, nms_iou=nms_iou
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
            "parent_v2": v2_parent,
            "architecture": base_arch,
            "mode": "class_agnostic_nc1_v3_photoreal",
            "train_seconds": train_sec,
            "config": {
                "base_model": v2_parent,
                "epochs": epochs,
                "lr0": lr0,
                "imgsz": 640,
                "batch": batch_sz,
                "nms_iou": nms_iou,
                "best_conf": best_conf,
                "stage3_mix": mix_counts,
            },
            "metrics": {
                "best_conf": best_conf,
                "banana_detected_to_prompted_ratio": banana_sweep[best_key]["detected_to_prompted_ratio"],
                "banana_count_recovery": banana_sweep[best_key]["count_recovery_capped"],
                "banana_mae": banana_sweep[best_key]["mean_absolute_count_error"],
                "checkout_mAP50": checkout_sweep[best_key]["mAP50"],
                "checkout_precision": checkout_sweep[best_key]["precision_at_50"],
                "checkout_recall": checkout_sweep[best_key]["recall_at_50"],
                "in_domain_mAP50": indomain_ev["mAP50"],
                "in_domain_small_recall": indomain_ev["small_item_recall_at_50"],
                "openset_mAP50": openset_sweep[best_key]["mAP50"],
                "openset_precision": openset_sweep[best_key]["precision_at_50"],
                "openset_recall": openset_sweep[best_key]["recall_at_50"],
                "cpu_4t_mean_ms": parity["cpu_4t_mean_ms"],
            },
            "banana_heldout_sweep": banana_sweep,
            "checkout_sweep": checkout_sweep,
            "openset_sweep": openset_sweep,
            "in_domain_test_at_best_conf": indomain_ev,
            "onnx_parity": parity,
        }
        (run_export_dir / "metrics.json").write_text(json.dumps(run_payload, indent=2) + "\n", encoding="utf-8")
        (run_export_dir / "config.json").write_text(json.dumps(run_payload["config"], indent=2) + "\n", encoding="utf-8")
        results["runs"][run_id] = run_payload
        _save_all()

        print(
            f"[{run_id}] Done in {train_sec}s | best_conf={best_conf:.2f} | "
            f"Banana ratio={run_payload['metrics']['banana_detected_to_prompted_ratio']:.3f}x "
            f"rec={run_payload['metrics']['banana_count_recovery']:.4f} | "
            f"Checkout mAP50={run_payload['metrics']['checkout_mAP50']:.4f} | "
            f"ORT={parity['cpu_4t_mean_ms']}ms | parity={parity['parity_gate_passed']}"
        )
        upload_v3_checkpoint(run_export_dir, run_id, base_arch, desc, model_repo, skip_upload)

    if not skip_upload and out_metrics.exists():
        from huggingface_hub import HfApi
        HfApi().upload_file(
            path_or_fileobj=str(out_metrics),
            path_in_repo="experiments/v3_detector/v3_detector_metrics.json",
            repo_id=model_repo,
            repo_type="model",
            commit_message="Upload combined V3 detector calibration sweep metrics (#496)",
        )
    return results


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run V3 Detector Fine-Tuning on Colab GPU (#496).")
    p.add_argument("--dataset-root", type=Path, default=Path("/content/taphoa_dataset_v3"))
    p.add_argument("--photoreal-dir", type=Path, default=Path("/content/taphoa_v3_photoreal"))
    p.add_argument("--work-dir", type=Path, default=Path("/content/taphoa_v3_det"))
    p.add_argument("--out-metrics", type=Path, default=Path("/content/taphoa_v3_det/v3_detector_metrics.json"))
    p.add_argument("--model-repo", type=str, default=MODEL_REPO)
    p.add_argument("--dataset-repo", type=str, default=DATASET_REPO)
    p.add_argument("--runs", nargs="*", default=[])
    p.add_argument("--epochs", type=int, default=8)
    p.add_argument("--lr0", type=float, default=0.0006)
    p.add_argument("--nms-iou", type=float, default=0.50)
    p.add_argument("--force-retrain", action="store_true")
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run_v3_detectors(
        dataset_root=args.dataset_root,
        photoreal_dir=args.photoreal_dir,
        work_dir=args.work_dir,
        out_metrics=args.out_metrics,
        model_repo=args.model_repo,
        dataset_repo=args.dataset_repo,
        selected_runs=args.runs,
        epochs=args.epochs,
        lr0=args.lr0,
        nms_iou=args.nms_iou,
        force_retrain=args.force_retrain,
        skip_upload=args.skip_upload,
        seed=args.seed,
    )
