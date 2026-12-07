#!/usr/bin/env python3
"""Generate V3 photorealistic optimization charts under ml/reports/charts/v3/ (#496).

Produces:
  1. v3_photoreal_detector_overdetection_fix.png
  2. v3_photoreal_accuracy_progression.png
  3. v3_heldout_photoreal_qualitative.png
"""

from __future__ import annotations

import argparse
import json
import tarfile
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
from huggingface_hub import hf_hub_download
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
METRICS_DIR = REPO_ROOT / "ml/reports/metrics"
OUT_DIR = REPO_ROOT / "ml/reports/charts/v3"


def make_detector_overdetection_chart(det_m: dict[str, Any], out_path: Path) -> None:
    confs = ["0.25", "0.35", "0.45", "0.55", "0.65"]
    x_vals = [float(c) for c in confs]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.2, 5.6), dpi=160)

    # Panel 1: Detected / Prompted ratio sweep (V2 vs V3)
    ax1.axhspan(0.95, 1.25, color="#2ca02c", alpha=0.12, label="Target Band (0.95x–1.25x)")
    ax1.axhline(1.0, color="#2ca02c", linestyle="--", linewidth=1.2, alpha=0.8)

    series = [
        ("D2_v2 (V2 YOLO11s)", det_m["v2_baseline_sweep"]["D2_v2_yolo11s_nc1"], "#d62728", "--", "o"),
        ("D1_v2 (V2 YOLO11n)", det_m["v2_baseline_sweep"]["D1_v2_yolo11n_nc1"], "#ff7f0e", "--", "s"),
        ("D2_v3 (V3 YOLO11s)", det_m["runs"]["D2_v3_yolo11s_photoreal"]["banana_heldout_sweep"], "#1f77b4", "-", "D"),
        ("D1_v3 (V3 YOLO11n)", det_m["runs"]["D1_v3_yolo11n_photoreal"]["banana_heldout_sweep"], "#17becf", "-", "^"),
    ]
    for label, sweep, color, ls, marker in series:
        ys = [sweep[c]["detected_to_prompted_ratio"] for c in confs]
        ax1.plot(x_vals, ys, label=label, color=color, linestyle=ls, marker=marker, linewidth=2.2, markersize=7)
        y_off = 7 if "D2_" in label else -12
        for xv, yv in zip(x_vals, ys):
            ax1.annotate(f"{yv:.2f}x", (xv, yv), xytext=(0, y_off), textcoords="offset points", ha="center", fontsize=8, color=color, fontweight="bold")

    ax1.set_title("Held-Out Banana Over-Detection Fix (15 Families, 45 Imgs)", fontsize=11.5, fontweight="bold")
    ax1.set_xlabel("Detector Confidence Threshold", fontsize=10)
    ax1.set_ylabel("Detected / Prompted Box Ratio", fontsize=10)
    ax1.set_xticks(x_vals)
    ax1.set_ylim(0.5, max(3.9, max(det_m["v2_baseline_sweep"]["D2_v2_yolo11s_nc1"]["0.25"]["detected_to_prompted_ratio"], 3.5) * 1.12))
    ax1.grid(True, linestyle="--", alpha=0.3)
    ax1.legend(loc="upper right", fontsize=8.5)

    # Panel 2: D2_v3 calibration trade-off (Banana count recovery vs V2 Checkout mAP50 vs OpenSet F1)
    d2v3 = det_m["runs"]["D2_v3_yolo11s_photoreal"]
    best_conf = float(d2v3["metrics"]["best_conf"])
    rec_y = [100 * d2v3["banana_heldout_sweep"][c]["count_recovery_capped"] for c in confs]
    chk_y = [100 * d2v3["checkout_sweep"][c]["mAP50"] for c in confs]
    chk_f1 = [100 * d2v3["checkout_sweep"][c]["f1_at_50"] for c in confs]
    os_f1 = [100 * d2v3["openset_sweep"][c]["f1_at_50"] for c in confs]

    ax2.plot(x_vals, rec_y, label="Banana Count Recovery (%)", color="#2ca02c", marker="o", linewidth=2.2)
    ax2.plot(x_vals, chk_y, label="V2 Checkout mAP@50 (%)", color="#1f77b4", marker="D", linewidth=2.2)
    ax2.plot(x_vals, chk_f1, label="V2 Checkout F1@50 (%)", color="#9467bd", marker="s", linewidth=2.0)
    ax2.plot(x_vals, os_f1, label="V2 Open-Set F1@50 (%)", color="#ff7f0e", marker="^", linewidth=2.0)
    ax2.axvline(best_conf, color="#333333", linestyle=":", linewidth=1.8, label=f"Calibrated Best Conf ({best_conf:.2f})")
    ax2.axhline(95.0, color="#888888", linestyle="--", linewidth=1.0, alpha=0.7)

    ax2.set_title("D2_v3 Confidence Calibration Sweep", fontsize=11.5, fontweight="bold")
    ax2.set_xlabel("Detector Confidence Threshold", fontsize=10)
    ax2.set_ylabel("Score (%)", fontsize=10)
    ax2.set_xticks(x_vals)
    ax2.set_ylim(60, 103)
    ax2.grid(True, linestyle="--", alpha=0.3)
    ax2.legend(loc="lower left", fontsize=8.5)

    fig.suptitle("Track 1: V3 Photorealistic Detector Calibration & Clutter Suppression", fontsize=13, fontweight="bold")
    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_path, dpi=160)
    plt.close(fig)


def make_accuracy_progression_chart(eval_m: dict[str, Any], out_path: Path) -> None:
    b_e2e = eval_m["banana_heldout_e2e"]
    b_clean = eval_m["banana_heldout_clean_crops"]
    a1 = eval_m["a1_benchmarks"]
    v2_chk = eval_m["v2_checkout_e2e_180"]

    stages = [
        ("V2 Baseline\nD2_v2+E7_v2", "V2_D2v2_conf25_E7v2", "E7_v2"),
        ("V3 Det Fix\nD2_v3+E7_v2", "V3_D2v3_E7v2", "E7_v2"),
        ("V3 Emb 224\nD2_v3+E10_v3", "V3_D2v3_E10v3", "E10_v3_224"),
        ("V3 Emb 384+TTA\nD2_v3+E11+TTA", "V3_D2v3_E11v3_TTA3", "E11_v3_384"),
        ("V3 Fast+TTA\nD1_v3+E10+TTA", "V3_D1v3_E10v3_TTA3", "E10_v3_224"),
        ("V3 Ens+CosRej\nD2@0.25+Ens+TTA", "V3_D2v3_conf25_E10_E11_Ensemble_TTA3", "E10_E11_Ensemble"),
    ]

    labels = [s[0] for s in stages]
    prop_raw = [100 * b_e2e[s[1]]["raw_no_rejection"]["proposal_top1_scene_membership"] for s in stages]
    prop_rej = [100 * b_e2e[s[1]]["after_cos_rejection"]["proposal_top1_scene_membership"] for s in stages]
    u_r1 = [100 * b_e2e[s[1]]["raw_no_rejection"]["unique_sku_recall_at_1"] for s in stages]
    clean_t1 = [100 * b_clean[s[2]]["clean_crop_top1"] for s in stages]
    a1_seen = [100 * a1[s[2]]["seen"]["top1"] for s in stages]

    x = np.arange(len(stages))
    w = 0.17

    fig, ax = plt.subplots(figsize=(14.8, 6.2), dpi=160)
    b1 = ax.bar(x - 2 * w, prop_raw, w, label="Banana Proposal Top-1 (Raw)", color="#aec7e8")
    b2 = ax.bar(x - 1 * w, prop_rej, w, label="Banana Proposal Top-1 (Cos Rej)", color="#1f77b4")
    b3 = ax.bar(x + 0 * w, u_r1, w, label="Banana Unique-SKU Recall@1", color="#ff7f0e")
    b4 = ax.bar(x + 1 * w, clean_t1, w, label="Banana Clean Crop Top-1", color="#2ca02c")
    b5 = ax.bar(x + 2 * w, a1_seen, w, label="V2 A1 Seen Top-1", color="#9467bd")

    for bars in (b1, b2, b3, b4, b5):
        for bar in bars:
            h = bar.get_height()
            ax.annotate(f"{h:.1f}", xy=(bar.get_x() + bar.get_width() / 2, h), xytext=(0, 2),
                        textcoords="offset points", ha="center", va="bottom", fontsize=7.0, fontweight="bold", rotation=90)

    ax.axhline(95.0, color="#d62728", linestyle="--", linewidth=1.6, label="95% Target Threshold")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=9.2, fontweight="bold")
    ax.set_ylabel("Accuracy / Recall (%)", fontsize=10.5)
    ax.set_ylim(0, 114)
    ax.set_title("V2 -> V3 Photorealistic Optimization Progression (15 Held-Out Families + V2 A1 Seen)", fontsize=12.5, fontweight="bold", pad=12)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper left", ncol=3, fontsize=8.5, frameon=True)

    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_path, dpi=160)
    plt.close(fig)


def make_qualitative_chart(eval_m: dict[str, Any], out_path: Path, dataset_repo: str = "datamonsterr/taphoa-vn-100sku-dataset") -> None:
    v2_samples = eval_m["banana_heldout_e2e"]["V2_D2v2_conf25_E7v2"].get("qualitative_samples", {})
    v3_samples = eval_m["banana_heldout_e2e"]["V3_D2v3_E11v3_TTA3"].get("qualitative_samples", {})
    v3_tau = float(eval_m["banana_heldout_e2e"]["V3_D2v3_E11v3_TTA3"].get("best_cos_threshold", 0.30))

    common_ids = sorted(set(v2_samples.keys()) & set(v3_samples.keys()))[:3]
    if not common_ids:
        print("[charts] Warning: no qualitative_samples found; skipping qualitative chart.")
        return

    tar_path = hf_hub_download(repo_id=dataset_repo, filename="v3_banana/banana_gemini_v3.tar.gz", repo_type="dataset")
    images_by_id: dict[str, Image.Image] = {}
    with tarfile.open(tar_path, "r:gz") as tf:
        for iid in common_ids:
            arc_name = f"augmented/{iid}.jpg" if "phone" in iid else f"raw/{iid}.jpg"
            images_by_id[iid] = Image.open(tf.extractfile(arc_name)).convert("RGB")

    fig, axes = plt.subplots(len(common_ids), 2, figsize=(15.5, 5.2 * len(common_ids)), dpi=115)
    if len(common_ids) == 1:
        axes = np.expand_dims(axes, axis=0)

    for row_i, iid in enumerate(common_ids):
        im = images_by_id[iid]
        for col_i, (title_prefix, sample, tau) in enumerate([
            ("BEFORE: V2 (D2_v2@0.25 + E7_v2)", v2_samples[iid], 0.0),
            (f"AFTER: V3 (D2_v3 + E11_v3 + TTA + cos>={tau_val:.2f})" if (tau_val := v3_tau) >= 0 else "", v3_samples[iid], v3_tau),
        ]):
            ax = axes[row_i, col_i]
            ax.imshow(im)
            dets = [d for d in sample["detections"] if d["top1_sim"] >= tau]
            hits = sum(1 for d in dets if d["in_prompt"])
            for d in dets:
                x1, y1, x2, y2 = d["bbox_xyxy"]
                color = "#00e676" if d["in_prompt"] else "#ff1744"
                rect = patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=2.2, edgecolor=color, facecolor="none")
                ax.add_patch(rect)
                short_sku = d["top1_sku"][:18]
                ax.text(
                    x1,
                    max(14, y1 - 4),
                    f"{short_sku} ({d['top1_sim']:.2f})",
                    fontsize=7.2,
                    color="white",
                    fontweight="bold",
                    bbox={"facecolor": color, "alpha": 0.78, "pad": 1.5, "edgecolor": "none"},
                )
            ax.set_title(
                f"{title_prefix}\n{iid} ({sample['background']}) | Prompted={len(sample['prompt_skus'])}, Kept={len(dets)}, SceneHits={hits}",
                fontsize=9.5,
                fontweight="bold",
            )
            ax.axis("off")

    fig.suptitle("Held-Out Photorealistic Banana Tables: V2 Over-Detection vs V3 Calibrated Recognition", fontsize=13.5, fontweight="bold", y=0.992)
    plt.tight_layout(rect=[0, 0, 1, 0.965])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_path, dpi=115)
    plt.close(fig)


def main() -> int:
    p = argparse.ArgumentParser(description="Generate V3 optimization charts (#496).")
    p.add_argument("--det-metrics", type=Path, default=METRICS_DIR / "v3_detector_metrics.json")
    p.add_argument("--eval-metrics", type=Path, default=METRICS_DIR / "v3_optimization_metrics.json")
    p.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = p.parse_args()

    det_m = json.loads(args.det_metrics.read_text(encoding="utf-8"))
    eval_m = json.loads(args.eval_metrics.read_text(encoding="utf-8"))

    make_detector_overdetection_chart(det_m, args.out_dir / "v3_photoreal_detector_overdetection_fix.png")
    make_accuracy_progression_chart(eval_m, args.out_dir / "v3_photoreal_accuracy_progression.png")
    make_qualitative_chart(eval_m, args.out_dir / "v3_heldout_photoreal_qualitative.png")
    print(f"[v3-charts] Generated 3 charts in {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
