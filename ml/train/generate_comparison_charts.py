"""Generate publication-quality baseline vs tuned comparison charts (#486).

Outputs four PNG charts into `out_dir`:
  1. detector_baseline_vs_tuned.png
  2. embedder_baseline_vs_tuned.png
  3. end_to_end_pipeline_comparison.png
  4. lookalike_and_embedding_analysis.png
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def _style() -> None:
    plt.rcParams.update({
        "figure.facecolor": "white",
        "axes.facecolor": "#fafafa",
        "axes.grid": True,
        "grid.alpha": 0.35,
        "grid.linestyle": "--",
        "axes.spines.top": False,
        "axes.spines.right": False,
        "font.size": 10,
        "axes.titlesize": 12,
        "axes.titleweight": "bold",
    })


def plot_detector(det_data: dict, out_path: Path) -> None:
    runs = det_data["runs"]
    order = [
        ("D0_yolo11s_coco_pretrained", "D0\nYOLO11s\n(COCO Base)"),
        ("D1_yolo11n_nc1_tuned", "D1\nYOLO11n\n(nc=1 Tuned)"),
        ("D2_yolo11s_nc1_tuned", "D2\nYOLO11s\n(nc=1 Tuned)"),
        ("D4_yolo11s_nc85_collapsed", "D4\nYOLO11s\n(nc=85 Abl.)"),
    ]
    present = [(k, lbl) for k, lbl in order if k in runs]
    labels = [lbl for _, lbl in present]

    def _det_split(k: str) -> dict:
        return runs[k].get("checkout_test", runs[k]["in_domain_test"])

    metrics = {
        "Checkout mAP@50": [_det_split(k)["mAP50"] * 100 for k, _ in present],
        "Checkout mAP@50-95": [_det_split(k)["mAP50_95"] * 100 for k, _ in present],
        "Checkout Recall@0.5": [_det_split(k)["recall_at_50"] * 100 for k, _ in present],
        "Open-Set Recall (15 Unseen)": [runs[k]["openset_test"]["recall_at_50"] * 100 for k, _ in present],
    }

    fig, ax = plt.subplots(figsize=(11, 5.5))
    x = np.arange(len(labels))
    width = 0.19
    colors = ["#2563eb", "#0891b2", "#16a34a", "#f59e0b"]

    for i, (mname, vals) in enumerate(metrics.items()):
        bars = ax.bar(x + (i - 1.5) * width, vals, width, label=mname, color=colors[i], edgecolor="white")
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v + 1.2, f"{v:.1f}%", ha="center", va="bottom", fontsize=8, fontweight="bold")

    ax.axhline(90.0, color="#dc2626", linestyle="--", linewidth=1.2, alpha=0.8, label="mAP@50 Gate (90%)")
    ax.axhline(88.0, color="#b45309", linestyle=":", linewidth=1.2, alpha=0.8, label="Open-Set Recall Gate (88%)")

    # Annotate CPU latency if available
    for idx, (k, _) in enumerate(present):
        if "onnx" in runs[k]:
            ms = runs[k]["onnx"]["cpu_4t_mean_ms"]
            ax.text(idx, 4.0, f"ORT 4t CPU: {ms:.0f} ms", ha="center", va="bottom", fontsize=8,
                    bbox=dict(boxstyle="round,pad=0.25", facecolor="white", edgecolor="#cbd5e1", alpha=0.9))

    ax.set_ylabel("Score (%)")
    ax.set_ylim(0, 112)
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_title("Product Detector Benchmark: Pretrained Baseline (D0) vs Fine-Tuned Class-Agnostic (D1, D2, D4)")
    ax.legend(loc="upper left", ncol=3, frameon=True, fontsize=8.5)
    fig.tight_layout()
    fig.savefig(out_path, dpi=180)
    plt.close(fig)


def plot_embedder(emb_data: dict, out_path: Path) -> None:
    runs = emb_data["runs"]
    order = [
        ("E0_dinov2_frozen_112", "E0 (112px)\nDINOv2\nFrozen"),
        ("E0_dinov2_frozen_224", "E0 (224px)\nDINOv2\nFrozen"),
        ("E1_siglip2_frozen_224", "E1\nSigLIP2\nFrozen"),
        ("E2_dinov2_lora_arcface", "E2\nDINOv2\nLoRA+Arc"),
        ("E3_siglip2_lora_arcface", "E3\nSigLIP2\nLoRA+Arc"),
        ("E5_siglip2_lora_arcface_ms", "E5\nSigLIP2\nLoRA+Arc+MS"),
    ]
    present = [(k, lbl) for k, lbl in order if k in runs]
    labels = [lbl for _, lbl in present]

    metrics = {
        "Seen Top-1 (85 SKUs)": [runs[k]["eval"]["seen"]["top1"] * 100 for k, _ in present],
        "Look-Alike Top-1": [(runs[k]["eval"]["seen"]["lookalike_top1"] or 0.0) * 100 for k, _ in present],
        "Open-Set Top-1 (15 Unseen)": [runs[k]["eval"]["openset"]["top1"] * 100 for k, _ in present],
        "Unknown AUROC": [(runs[k]["eval"]["openset"].get("unknown_auroc") or 0.0) * 100 for k, _ in present],
    }

    fig, ax = plt.subplots(figsize=(12.5, 5.8))
    x = np.arange(len(labels))
    width = 0.20
    colors = ["#2563eb", "#dc2626", "#16a34a", "#7c3aed"]

    for i, (mname, vals) in enumerate(metrics.items()):
        bars = ax.bar(x + (i - 1.5) * width, vals, width, label=mname, color=colors[i], edgecolor="white")
        for b, v in zip(bars, vals):
            ax.text(b.get_x() + b.get_width() / 2, v + 1.1, f"{v:.1f}", ha="center", va="bottom", fontsize=7.5, fontweight="bold")

    ax.axhline(90.0, color="#1d4ed8", linestyle="--", linewidth=1.2, alpha=0.85, label="A1 Seen Top-1 Target (90%)")
    ax.axhline(85.0, color="#b91c1c", linestyle=":", linewidth=1.2, alpha=0.85, label="Look-Alike Gate (85%)")

    ax.set_ylabel("Score (%) / AUROC × 100")
    ax.set_ylim(0, 114)
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_title("Product Embedder Benchmark: Frozen Baselines (E0, E1) vs LoRA Metric-Learning Tuned (E2, E3, E5)")
    ax.legend(loc="upper left", ncol=3, frameon=True, fontsize=8.5)
    fig.tight_layout()
    fig.savefig(out_path, dpi=180)
    plt.close(fig)


def plot_end_to_end(e2e_data: dict, out_path: Path) -> None:
    runs = e2e_data["runs"]
    order = [
        ("S0_baseline_yolo11s_dinov2_112", "S0\nD0 + Frozen\nDINOv2 (112px)"),
        ("S1_baseline_yolo11s_siglip2_224", "S1\nD0 + Frozen\nSigLIP2 (224px)"),
        ("S2_tuned_detector_embedder", "S2\nTuned Detector\n+ Tuned SigLIP2"),
    ]
    present = [(k, lbl) for k, lbl in order if k in runs]
    labels = [lbl for _, lbl in present]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5.2), gridspec_kw={"width_ratios": [1.35, 1.0]})

    # Left: Quality metrics
    x = np.arange(len(labels))
    w = 0.25
    q_metrics = {
        "Checkout F1 (IoU≥0.5 + Top-1)": [runs[k]["checkout_f1"] * 100 for k, _ in present],
        "Detector Box Recall@0.5": [runs[k]["detector_box_recall_at_50"] * 100 for k, _ in present],
        "Matched-Box Top-1 Acc": [runs[k]["matched_box_top1_accuracy"] * 100 for k, _ in present],
    }
    colors = ["#2563eb", "#16a34a", "#f59e0b"]
    for i, (mname, vals) in enumerate(q_metrics.items()):
        bars = ax1.bar(x + (i - 1) * w, vals, w, label=mname, color=colors[i], edgecolor="white")
        for b, v in zip(bars, vals):
            ax1.text(b.get_x() + b.get_width() / 2, v + 1.2, f"{v:.1f}%", ha="center", va="bottom", fontsize=8.5, fontweight="bold")
    ax1.axhline(88.0, color="#dc2626", linestyle="--", linewidth=1.2, label="Checkout F1 Gate (88%)")
    ax1.set_ylim(0, 112)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels)
    ax1.set_ylabel("Score (%)")
    ax1.set_title("End-to-End Multi-Item Checkout Quality (180 Scenes)")
    ax1.legend(loc="upper left", fontsize=8, frameon=True)

    # Right: Projected 4-vCPU scan latency (1 detector + 5 crops) vs MobileSAM legacy
    lat_labels = ["Legacy\nMobileSAM+\nSigLIP2"] + [lbl.split("\n")[0] for _, lbl in present]
    det_ms = [1600.0] + [runs[k]["detector_cpu_4t_ms"] for k, _ in present]
    emb_ms = [5 * runs[present[-1][0]]["embedder_cpu_4t_ms"]] + [5 * runs[k]["embedder_cpu_4t_ms"] for k, _ in present]

    xl = np.arange(len(lat_labels))
    ax2.bar(xl, det_ms, width=0.52, label="Detector (1x, 4-thread CPU)", color="#0ea5e9")
    ax2.bar(xl, emb_ms, width=0.52, bottom=det_ms, label="Embedder (5 crops, 4-thread CPU)", color="#6366f1")
    for idx, (d, e) in enumerate(zip(det_ms, emb_ms)):
        tot = d + e
        ax2.text(idx, tot + 40, f"{tot / 1000:.2f}s", ha="center", va="bottom", fontsize=9, fontweight="bold")
    ax2.axhline(1500.0, color="#16a34a", linestyle="--", linewidth=1.2, label="Inference Gate (1.5s)")
    ax2.axhline(3000.0, color="#dc2626", linestyle=":", linewidth=1.2, label="Total Scan Budget (3.0s)")
    ax2.set_xticks(xl)
    ax2.set_xticklabels(lat_labels)
    ax2.set_ylabel("Projected 4-vCPU Latency (ms)")
    ax2.set_ylim(0, max(3300, max(d + e for d, e in zip(det_ms, emb_ms)) * 1.15))
    ax2.set_title("Projected 4-vCPU Scan Latency (5-Item Checkout)")
    ax2.legend(loc="upper right", fontsize=8, frameon=True)

    fig.tight_layout()
    fig.savefig(out_path, dpi=180)
    plt.close(fig)


def plot_lookalike_and_embeddings(emb_data: dict, out_path: Path) -> None:
    runs = emb_data["runs"]
    best_key = emb_data["best_embedder_key"]
    e1_groups = runs["E1_siglip2_frozen_224"]["eval"]["seen"]["lookalike_group_accuracy"]
    best_groups = runs[best_key]["eval"]["seen"]["lookalike_group_accuracy"]

    common_groups = sorted(
        set(e1_groups.keys()) & set(best_groups.keys()),
        key=lambda g: best_groups[g]["top1"] - e1_groups[g]["top1"],
        reverse=True,
    )[:12]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.5), gridspec_kw={"width_ratios": [1.25, 1.0]})

    # Left: Per-Lookalike-Family Top-1 before (E1) vs after (Best Tuned)
    y = np.arange(len(common_groups))
    h = 0.36
    before_vals = [e1_groups[g]["top1"] * 100 for g in common_groups]
    after_vals = [best_groups[g]["top1"] * 100 for g in common_groups]

    ax1.barh(y + h / 2, before_vals, h, label="E1: Frozen SigLIP2", color="#94a3b8")
    ax1.barh(y - h / 2, after_vals, h, label=f"Best Tuned ({best_key.split('_')[0]})", color="#2563eb")
    for idx, (bv, av) in enumerate(zip(before_vals, after_vals)):
        ax1.text(av + 1.0, idx - h / 2, f"{av:.0f}%", va="center", fontsize=8, fontweight="bold", color="#1e3a8a")
        ax1.text(bv + 1.0, idx + h / 2, f"{bv:.0f}%", va="center", fontsize=7.5, color="#475569")

    ax1.set_yticks(y)
    ax1.set_yticklabels([g.replace("_", " ") for g in common_groups], fontsize=8.5)
    ax1.invert_yaxis()
    ax1.set_xlim(0, 114)
    ax1.set_xlabel("Top-1 Accuracy (%)")
    ax1.set_title("Vietnamese Look-Alike Family Top-1: Frozen vs Tuned")
    ax1.legend(loc="lower right", fontsize=8.5, frameon=True)

    # Right: Cosine similarity margin distribution (Positive - Hardest Negative)
    m_before = np.asarray(runs["E1_siglip2_frozen_224"]["eval"]["seen"]["margin_stats"]["margins_sample"])
    m_after = np.asarray(runs[best_key]["eval"]["seen"]["margin_stats"]["margins_sample"])
    bins = np.linspace(-0.25, 0.75, 36)
    ax2.hist(m_before, bins=bins, alpha=0.55, color="#94a3b8", edgecolor="white",
             label=f"E1 Frozen (mean={m_before.mean():+.3f})")
    ax2.hist(m_after, bins=bins, alpha=0.65, color="#2563eb", edgecolor="white",
             label=f"Best Tuned (mean={m_after.mean():+.3f})")
    ax2.axvline(0.0, color="#dc2626", linestyle="--", linewidth=1.2, label="Decision Boundary (0.0)")
    ax2.axvline(0.05, color="#16a34a", linestyle=":", linewidth=1.2, label="Auto-Match Margin (0.05)")
    ax2.set_xlabel("Cosine Margin: sim(query, GT) − max sim(query, non-GT)")
    ax2.set_ylabel("Query Count (A1 Seen, N=680)")
    ax2.set_title("Cosine Margin Separation: Frozen SigLIP2 vs Tuned")
    ax2.legend(loc="upper left", fontsize=8, frameon=True)

    fig.tight_layout()
    fig.savefig(out_path, dpi=180)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate baseline vs tuned comparison charts")
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()

    _style()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    det_data = json.loads((args.results_dir / "detector_metrics.json").read_text(encoding="utf-8"))
    emb_data = json.loads((args.results_dir / "embedder_metrics.json").read_text(encoding="utf-8"))
    e2e_data = json.loads((args.results_dir / "end_to_end_metrics.json").read_text(encoding="utf-8"))

    plot_detector(det_data, args.out_dir / "detector_baseline_vs_tuned.png")
    plot_embedder(emb_data, args.out_dir / "embedder_baseline_vs_tuned.png")
    plot_end_to_end(e2e_data, args.out_dir / "end_to_end_pipeline_comparison.png")
    plot_lookalike_and_embeddings(emb_data, args.out_dir / "lookalike_and_embedding_analysis.png")
    print(f"Generated 4 comparison charts in {args.out_dir}")


if __name__ == "__main__":
    main()
