#!/usr/bin/env python3
"""Generate publication-quality V1 vs V2 comparison charts under ml/reports/charts/v2/ (#490)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
METRICS_DIR = REPO_ROOT / "ml/reports/metrics"
OUT_DIR = REPO_ROOT / "ml/reports/charts/v2"


def _load(name: str) -> dict[str, Any]:
    return json.loads((METRICS_DIR / name).read_text(encoding="utf-8"))


def make_detector_chart(v1_det: dict[str, Any], v2_det: dict[str, Any]) -> None:
    v1_runs = v1_det.get("runs", {})
    v2_runs = v2_det.get("runs", {})

    entries: list[tuple[str, float, float, float, float]] = []
    # (label, checkout_map50, openset_prec, openset_rec, small_rec)
    def _add_v1(key: str, label: str) -> None:
        r = v1_runs.get(key)
        if not r:
            return
        entries.append((
            label,
            100.0 * float(r["checkout_test"]["mAP50"]),
            100.0 * float(r["openset_test"]["precision_at_50"]),
            100.0 * float(r["openset_test"]["recall_at_50"]),
            100.0 * float(r["in_domain_test"]["small_item_recall_at_50"]),
        ))

    def _add_v2(key: str, label: str) -> None:
        r = v2_runs.get(key)
        if not r:
            return
        m = r["metrics"]
        entries.append((
            label,
            100.0 * float(m["checkout_mAP50"]),
            100.0 * float(m["openset_precision"]),
            100.0 * float(m["openset_recall"]),
            100.0 * float(m["in_domain_small_recall"]),
        ))

    _add_v1("D0_yolo11s_coco_pretrained", "D0\nCOCO")
    _add_v1("D1_yolo11n_nc1_tuned", "D1_v1\nYOLO11n")
    _add_v1("D2_yolo11s_nc1_tuned", "D2_v1\nYOLO11s")
    _add_v2("D1_v2_yolo11n_nc1", "D1_v2\nYOLO11n")
    _add_v2("D2_v2_yolo11s_nc1", "D2_v2\nYOLO11s")
    _add_v2("D3_v2_rtdetr_l_nc1", "D3_v2\nRT-DETR-L")

    labels = [e[0] for e in entries]
    x = np.arange(len(labels))
    w = 0.20

    fig, ax = plt.subplots(figsize=(13, 5.6), dpi=160)
    b1 = ax.bar(x - 1.5 * w, [e[1] for e in entries], w, label="Checkout mAP@50", color="#1f77b4")
    b2 = ax.bar(x - 0.5 * w, [e[2] for e in entries], w, label="Open-Set Precision@50", color="#ff7f0e")
    b3 = ax.bar(x + 0.5 * w, [e[3] for e in entries], w, label="Open-Set Recall@50", color="#2ca02c")
    b4 = ax.bar(x + 1.5 * w, [e[4] for e in entries], w, label="In-Domain <32px Recall", color="#d62728")

    for bars in (b1, b2, b3, b4):
        for bar in bars:
            h = bar.get_height()
            ax.annotate(f"{h:.1f}", xy=(bar.get_x() + bar.get_width() / 2, h), xytext=(0, 2),
                        textcoords="offset points", ha="center", va="bottom", fontsize=7.5, fontweight="bold")

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=9.5, fontweight="bold")
    ax.set_ylabel("Percentage (%)", fontsize=10.5)
    ax.set_ylim(0, 112)
    ax.set_title("V1 vs V2 Detector Benchmarks", fontsize=12.5, fontweight="bold", pad=12)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper left", ncol=4, frameon=True, fontsize=9)
    plt.tight_layout()
    plt.savefig(OUT_DIR / "v2_detector_comparison.png", dpi=160)
    plt.close(fig)


def make_embedder_pareto_chart(v1_emb: dict[str, Any], v2_emb: dict[str, Any], v1_parity: dict[str, Any]) -> None:
    v1_runs = v1_emb.get("runs", {})
    v2_runs = v2_emb.get("runs", {})

    # Only E3 has an archived V1 Colab ONNX timing for its own export.
    e3 = v1_runs["E3_siglip2_lora_arcface"]["eval"]["seen"]
    pts = [("E3", v1_parity["embedder"]["cpu_4t_mean_ms"], 100 * e3["top1"], 100 * e3["lookalike_top1"], "V1")]

    v2_short = {
        "E6_v2_convnext_tiny_gem": "E6",
        "E7_v2_siglip2_dora_balanced": "E7",
        "E8_v2_fast_vit_small": "E8",
        "E9_v2_distilled_student": "E9",
    }
    for k, lbl in v2_short.items():
        if k in v2_runs:
            m = v2_runs[k]["metrics"]
            pts.append((lbl, m["cpu_4t_mean_ms"], 100 * m["seen_top1"], 100 * m["lookalike_top1"], "V2"))
            q = v2_runs[k]["onnx_parity"].get("int8_dynamic", {})
            if "a1_seen_top1" in q:
                pts.append((lbl + " INT8", q["cpu_4t_mean_ms"], 100 * q["a1_seen_top1"], 100 * q["a1_lookalike_top1"], "INT8"))

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14.5, 5.8), dpi=160)
    for ax, y_idx, title in [(ax1, 2, "Seen SKU Top-1"), (ax2, 3, "Look-Alike SKU Top-1")]:
        ax.axhline(90, color="#888888", linestyle=":", linewidth=1)
        for wave, color, marker, label in [
            ("V1", "#777777", "o", "V1 (FP32 timing)"),
            ("V2", "#1f77b4", "D", "V2 (FP32 timing)"),
            ("INT8", "#9467bd", "^", "V2 INT8 (1-view gallery)"),
        ]:
            group = sorted((p for p in pts if p[4] == wave), key=lambda p: p[1])
            ax.scatter([p[1] for p in group], [p[y_idx] for p in group], color=color, marker=marker, s=65, label=label, zorder=4)
            offsets = {"E6": (-11, 12), "E7": (0, 12), "E8": (14, 12), "E9": (12, -19),
                       "E6 INT8": (0, -18), "E8 INT8": (-42, -26), "E9 INT8": (17, 12)}
            for p in group:
                ax.annotate(p[0], (p[1], p[y_idx]), xytext=offsets.get(p[0], (0, 12)),
                            textcoords="offset points", fontsize=8, ha="center", color=color,
                            arrowprops={"arrowstyle": "-", "color": color, "alpha": 0.45})

        fp32 = sorted((p for p in pts if p[4] != "INT8"), key=lambda p: (p[1], -p[y_idx]))
        frontier = []
        for p in fp32:
            if not frontier or p[y_idx] > frontier[-1][y_idx]:
                frontier.append(p)
        ax.scatter([p[1] for p in frontier], [p[y_idx] for p in frontier], marker="o",
                   s=165, facecolors="none", edgecolors="#1f77b4", label="FP32 Pareto frontier", zorder=5)
        if len(frontier) > 1:
            ax.step([p[1] for p in frontier], [p[y_idx] for p in frontier], where="post",
                    color="#1f77b4", alpha=0.5)
        ax.set_xlabel("Colab CPU ONNX Runtime (ms per crop, 4 threads configured)")
        ax.set_ylabel("Top-1 accuracy (%)")
        ax.set_title(title, fontweight="bold")
        ax.set_xlim(0, max(p[1] for p in pts) * 1.14)
        ax.set_ylim(min(p[y_idx] for p in pts) - 4, 104)
        ax.grid(True, linestyle="--", alpha=0.25)
        ax.legend(loc="lower left", fontsize=8.5)

    fig.suptitle("Embedder Accuracy and CPU Latency", fontsize=13, fontweight="bold")
    plt.tight_layout()
    plt.savefig(OUT_DIR / "v2_embedder_pareto_frontier.png", dpi=160)
    plt.close(fig)


def make_e2e_chart(v2_e2e: dict[str, Any]) -> None:
    runs = v2_e2e["runs"]
    cases = [
        ("S2_tuned_detector_embedder", "S2 (V1)\nD2 + E3"),
        ("S3_v2_accuracy_champion", "S3 (V2)\nD2 + E7"),
        ("S3_v2_accuracy_champion_tta", "S3 + TTA"),
        ("S4_v2_speed_accuracy_champion", f"S4 (V2)\nD1 + {v2_e2e['s4_embedder'].split('_')[0]}"),
        ("S4_v2_speed_accuracy_champion_tta", "S4 + TTA"),
    ]
    labels = [label for _, label in cases]
    x = np.arange(len(labels))
    w = 0.36

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5.4), dpi=160)
    for j, (metric, label, color) in enumerate([
        ("checkout_f1", "Checkout F1", "#1f77b4"),
        ("matched_box_top1_accuracy", "Matched-box Top-1", "#27ae60"),
    ]):
        bars = ax1.bar(x + (j - 0.5) * w, [100 * runs[k][metric] for k, _ in cases], w, label=label, color=color)
        ax1.bar_label(bars, fmt="%.1f%%", padding=3, fontsize=8)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, fontsize=9, fontweight="bold")
    ax1.set_ylabel("Score (%)", fontsize=10)
    ax1.set_ylim(0, 108)
    ax1.set_title(f"Checkout Accuracy ({runs[cases[0][0]]['num_scenes']} scenes)", fontsize=11.5, fontweight="bold")
    ax1.grid(axis="y", linestyle="--", alpha=0.35)
    ax1.legend(loc="upper center", ncol=2)

    b_2 = ax2.bar(x - w / 2, [runs[k]["projected_2vcpu_5crop_scan_ms"] for k, _ in cases], w,
                  label="Sum of Colab ORT timings", color="#e67e22")
    b_4 = ax2.bar(x + w / 2, [runs[k]["projected_4vcpu_5crop_scan_ms"] for k, _ in cases], w,
                  label="4-vCPU estimate (×0.41)", color="#2980b9")
    ax2.axhline(1500.0, color="#c0392b", linestyle="--", linewidth=1.3, label="1,500 ms Latency Gate")
    for bars_g in (b_2, b_4):
        for b in bars_g:
            h = b.get_height()
            near_gate = abs(h - 1500) < 120
            ax2.annotate(f"{h:.0f}", (b.get_x() + b.get_width() / 2, h), xytext=(0, -9 if near_gate else 2),
                         textcoords="offset points", ha="center", va="bottom", fontsize=7.5,
                         fontweight="bold", color="white" if near_gate else "black")
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, fontsize=9, fontweight="bold")
    ax2.set_ylabel("5-Crop Checkout Scan Latency (ms)", fontsize=10)
    ax2.set_title("Projected 5-Crop Checkout Latency", fontsize=11.5, fontweight="bold")
    ax2.grid(axis="y", linestyle="--", alpha=0.35)
    ax2.legend(loc="upper right", fontsize=8.5)

    fig.suptitle("End-to-End Checkout on the V1 Benchmark", fontsize=13, fontweight="bold")
    plt.tight_layout()
    plt.savefig(OUT_DIR / "v2_end_to_end_v1_vs_v2.png", dpi=160)
    plt.close(fig)


def make_data_fix_impact_chart(v1_det: dict[str, Any], v2_det: dict[str, Any], v1_emb: dict[str, Any], v2_emb: dict[str, Any]) -> None:
    d1_v1 = v1_det["runs"]["D1_yolo11n_nc1_tuned"]
    d2_v1 = v1_det["runs"]["D2_yolo11s_nc1_tuned"]
    d1_v2 = v2_det["runs"]["D1_v2_yolo11n_nc1"]["metrics"]
    d2_v2 = v2_det["runs"]["D2_v2_yolo11s_nc1"]["metrics"]
    e3_v1 = v1_emb["runs"]["E3_siglip2_lora_arcface"]["eval"]["seen"]
    e7_v2 = v2_emb["runs"]["E7_v2_siglip2_dora_balanced"]["metrics"]

    metrics_labels = [
        "Embedder\nSeen Top-1",
        "Embedder\nLook-Alike Top-1",
        "YOLO11n\nOpen-Set Prec",
        "YOLO11n\n<32px Recall",
        "YOLO11s\n<32px Recall",
    ]
    v1_vals = [
        100 * e3_v1["top1"],
        100 * e3_v1["lookalike_top1"],
        100 * d1_v1["openset_test"]["precision_at_50"],
        100 * d1_v1["in_domain_test"]["small_item_recall_at_50"],
        100 * d2_v1["in_domain_test"]["small_item_recall_at_50"],
    ]
    v2_vals = [
        100 * e7_v2["seen_top1"],
        100 * e7_v2["lookalike_top1"],
        100 * d1_v2["openset_precision"],
        100 * d1_v2["in_domain_small_recall"],
        100 * d2_v2["in_domain_small_recall"],
    ]

    x = np.arange(len(metrics_labels))
    w = 0.35
    fig, ax = plt.subplots(figsize=(11.5, 5.2), dpi=160)
    b1 = ax.bar(x - w / 2, v1_vals, w, label="V1 reported benchmark", color="#95a5a6")
    b2 = ax.bar(x + w / 2, v2_vals, w, label="V2 reported benchmark", color="#2ecc71")

    for i, (r1, r2) in enumerate(zip(b1, b2)):
        h1, h2 = r1.get_height(), r2.get_height()
        delta = h2 - h1
        ax.annotate(f"{h1:.1f}%", (r1.get_x() + r1.get_width() / 2, h1), xytext=(0, 2),
                    textcoords="offset points", ha="center", va="bottom", fontsize=8.5)
        ax.annotate(f"{h2:.1f}%\n({delta:+.1f}pp)", (r2.get_x() + r2.get_width() / 2, h2), xytext=(0, 2),
                    textcoords="offset points", ha="center", va="bottom", fontsize=8.5, fontweight="bold", color="#1e8449")

    ax.set_xticks(x)
    ax.set_xticklabels(metrics_labels, fontsize=9.5, fontweight="bold")
    ax.set_ylabel("Score (%)", fontsize=10)
    ax.set_ylim(0, 114)
    ax.set_title("Changes after V2 Data and Training Recipe Updates", fontsize=12, fontweight="bold", pad=12)
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.legend(loc="upper right", fontsize=9.5)
    plt.tight_layout()
    plt.savefig(OUT_DIR / "v2_data_fix_impact.png", dpi=160)
    plt.close(fig)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    v1_det = _load("detector_metrics.json")
    v1_emb = _load("embedder_metrics.json")
    v1_par = _load("onnx_parity.json")
    v2_det = _load("v2_detector_metrics.json")
    v2_emb = _load("v2_embedder_metrics.json")
    v2_e2e = _load("v2_end_to_end_metrics.json")

    make_detector_chart(v1_det, v2_det)
    make_embedder_pareto_chart(v1_emb, v2_emb, v1_par)
    make_e2e_chart(v2_e2e)
    make_data_fix_impact_chart(v1_det, v2_det, v1_emb, v2_emb)
    print(f"[charts] Generated 4 V2 charts in {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
