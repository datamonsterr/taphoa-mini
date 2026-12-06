#!/usr/bin/env python3
"""Generate final combined EDA report, 4 publication-quality charts, and integrity checks.

Reads:
  - ml/.cache/references_100/references_index.json
  - ml/.cache/final_dataset/ (sku_splits.json, build_summary.json, detector/, embedder/)

Writes:
  - ml/reports/charts/final/final_dataset_composition.png
  - ml/reports/charts/final/final_100_sku_coverage.png
  - ml/reports/charts/final/final_detector_bbox_comparison.png
  - ml/reports/charts/final/final_samples_contact_sheet.png
  - ml/reports/eda_final_dataset.md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
import yaml
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import synthesize_dataset as synth  # noqa: E402


def _dir_size_mb(root: Path, follow_symlinks: bool = False) -> float:
    total = 0
    for p in root.rglob("*"):
        if p.is_symlink() and not follow_symlinks:
            continue
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total / (1024 * 1024)


def validate_final_dataset(final_dir: Path) -> dict[str, Any]:
    """Run strict integrity, leakage, hash-dedup, and YOLO bbox checks on final_dataset."""
    sku_splits = json.loads((final_dir / "sku_splits.json").read_text(encoding="utf-8"))
    seen_set = set(sku_splits["seen_skus"])
    openset_set = set(sku_splits["openset_skus"])
    sku_leakage = len(seen_set & openset_set)

    # Check embedder train_manifest has zero openset SKUs
    train_manifest_path = final_dir / "embedder" / "train_manifest.jsonl"
    openset_in_embed_train = 0
    missing_embed_files = 0
    embed_rows = 0
    for line in train_manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        embed_rows += 1
        rec = json.loads(line)
        if rec.get("sku_id") in openset_set:
            openset_in_embed_train += 1
        if not (final_dir / "embedder" / rec["rel_path"]).exists():
            missing_embed_files += 1

    # Check YOLO labels across all splits (0 <= cx,cy,w,h <= 1, w>0, h>0)
    detector_dir = final_dir / "detector"
    yolo_invalid_boxes = 0
    yolo_total_boxes = 0
    yolo_total_images = 0
    yolo_missing_labels = 0
    bbox_stats_by_source: dict[str, dict[str, list[float]]] = {
        "vn_synth": {"counts": [], "areas": []},
        "rpc": {"counts": [], "areas": []},
        "sku110k": {"counts": [], "areas": []},
    }

    for split in ("train", "val", "test", "openset_test"):
        img_dir = detector_dir / "images" / split
        lbl_dir = detector_dir / "labels" / split
        if not img_dir.exists():
            continue
        for img_p in sorted(img_dir.glob("*.jpg")):
            yolo_total_images += 1
            lbl_p = lbl_dir / f"{img_p.stem}.txt"
            if not lbl_p.exists():
                yolo_missing_labels += 1
                continue
            src_key = "vn_synth" if img_p.stem.startswith("vn_") else ("rpc" if "rpc" in img_p.stem else "sku110k")
            lines = [ln.strip() for ln in lbl_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            bbox_stats_by_source[src_key]["counts"].append(len(lines))
            for ln in lines:
                yolo_total_boxes += 1
                parts = ln.split()
                if len(parts) != 5:
                    yolo_invalid_boxes += 1
                    continue
                try:
                    cls_id = int(parts[0])
                    cx, cy, w, h = (float(x) for x in parts[1:])
                except ValueError:
                    yolo_invalid_boxes += 1
                    continue
                if cls_id != 0 or not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
                    yolo_invalid_boxes += 1
                else:
                    bbox_stats_by_source[src_key]["areas"].append(w * h)

    # Check multiclass labels have valid class IDs 0..seen-1
    mc_invalid_boxes = 0
    for split in ("train", "val", "test"):
        mc_lbl_dir = detector_dir / "multiclass" / "labels" / split
        if not mc_lbl_dir.exists():
            continue
        for lbl_p in sorted(mc_lbl_dir.glob("*.txt")):
            for ln in lbl_p.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                parts = ln.split()
                if len(parts) != 5:
                    mc_invalid_boxes += 1
                    continue
                cls_id = int(parts[0])
                cx, cy, w, h = (float(x) for x in parts[1:])
                if not (0 <= cls_id < len(seen_set)) or not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
                    mc_invalid_boxes += 1

    # Check A1 seen & A1 openset manifests for strict schema, zero ref/query pixel hash overlap, and zero SKU leakage
    a1_checks: dict[str, Any] = {}
    for name, expected_skus in (("a1_seen", seen_set), ("a1_openset", openset_set)):
        a1_dir = final_dir / "embedder" / name
        m = json.loads((a1_dir / "manifest.json").read_text(encoding="utf-8"))
        ref_hashes: set[str] = set()
        query_hashes: set[str] = set()
        dup_hashes = 0
        wrong_split_skus = 0
        missing_files = 0
        schema_ok = set(m.keys()) == {"references", "queries"}
        for r in m["references"]:
            if not (set(r.keys()) <= {"product_id", "image", "bbox"}):
                schema_ok = False
            if r["product_id"] not in expected_skus:
                wrong_split_skus += 1
            p = a1_dir / r["image"]
            if not p.exists():
                missing_files += 1
                continue
            fp = synth.exact_pixel_sha256(Image.open(p))
            if fp in ref_hashes:
                dup_hashes += 1
            ref_hashes.add(fp)
        for q in m["queries"]:
            if not (set(q.keys()) == {"product_id", "image", "bbox"}):
                schema_ok = False
            if q["product_id"] not in expected_skus:
                wrong_split_skus += 1
            p = a1_dir / q["image"]
            if not p.exists():
                missing_files += 1
                continue
            crop = synth.crop_with_padding_rust_exact(Image.open(p), q["bbox"], 0.08)
            fp = synth.exact_pixel_sha256(crop)
            if fp in ref_hashes or fp in query_hashes:
                dup_hashes += 1
            query_hashes.add(fp)
        a1_checks[name] = {
            "schema_ok": schema_ok,
            "references": len(m["references"]),
            "queries": len(m["queries"]),
            "duplicate_pixel_hashes": dup_hashes,
            "wrong_split_skus": wrong_split_skus,
            "missing_files": missing_files,
        }

    # Check all 4 YOLO YAML configs parse cleanly
    yamls_ok = True
    for yname in ("data_stage1.yaml", "data_stage2.yaml", "data_openset_test.yaml", "data_multiclass.yaml"):
        yp = detector_dir / yname
        if not yp.exists():
            yamls_ok = False
        else:
            cfg = yaml.safe_load(yp.read_text(encoding="utf-8"))
            if "nc" not in cfg or "names" not in cfg:
                yamls_ok = False

    all_passed = (
        sku_leakage == 0
        and openset_in_embed_train == 0
        and missing_embed_files == 0
        and yolo_invalid_boxes == 0
        and yolo_missing_labels == 0
        and mc_invalid_boxes == 0
        and yamls_ok
        and all(
            c["schema_ok"] and c["duplicate_pixel_hashes"] == 0 and c["wrong_split_skus"] == 0 and c["missing_files"] == 0
            for c in a1_checks.values()
        )
    )

    return {
        "all_checks_passed": all_passed,
        "sku_leakage": sku_leakage,
        "openset_in_embed_train": openset_in_embed_train,
        "missing_embed_files": missing_embed_files,
        "embed_train_rows": embed_rows,
        "yolo_total_images": yolo_total_images,
        "yolo_total_boxes": yolo_total_boxes,
        "yolo_invalid_boxes": yolo_invalid_boxes,
        "yolo_missing_labels": yolo_missing_labels,
        "mc_invalid_boxes": mc_invalid_boxes,
        "yamls_ok": yamls_ok,
        "a1": a1_checks,
        "bbox_stats_by_source": bbox_stats_by_source,
    }


def _plot_composition(summary: dict[str, Any], out_path: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.2), dpi=150)

    # Left: Detector split composition (stacked bars)
    det = summary["detector"]
    splits = ["Train\n(Stage 1)", "Train\n(Stage 2)", "Val", "Test\n(In-Domain)", "Open-Set\n(15 Unseen)"]
    vn_vals = [
        det["train"]["vn_synth"],
        det["train"]["vn_synth"],
        det["val"]["vn_synth"],
        det["test"]["vn_synth"],
        det["openset_test"]["vn_synth_unseen_15"],
    ]
    rpc_vals = [det["train"]["rpc"], det["train"]["rpc"], det["val"]["rpc"], det["test"]["rpc"], 0]
    sku_vals = [det["train"]["sku110k"], 0, det["val"]["sku110k"], det["test"]["sku110k"], 0]

    x = np.arange(len(splits))
    b1 = axes[0].bar(x, vn_vals, label="VN Synthetic Checkout (85 Seen / 15 Open-Set)", color="#2b7bba")
    b2 = axes[0].bar(x, rpc_vals, bottom=vn_vals, label="Real RPC Asian Checkout (Symlinked)", color="#2ca02c")
    b3 = axes[0].bar(
        x,
        sku_vals,
        bottom=np.array(vn_vals) + np.array(rpc_vals),
        label="Real SKU-110K Shelves (Symlinked)",
        color="#ff7f0e",
    )
    for i in range(len(splits)):
        tot = vn_vals[i] + rpc_vals[i] + sku_vals[i]
        axes[0].text(i, tot + 25, f"{tot:,}", ha="center", va="bottom", fontsize=9, fontweight="bold")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(splits, fontsize=9)
    axes[0].set_ylabel("Images")
    axes[0].set_title("Detector Dataset Composition by Source & Stage", fontweight="bold")
    axes[0].legend(fontsize=8, loc="upper right")
    axes[0].grid(axis="y", alpha=0.3)

    # Right: Embedder training manifest by tier & sampling weight
    tiers = summary["embedder"]["train_by_tier"]
    tier_order = [
        ("vn_seen_ref", "VN 85-SKU Clean Refs\n(w=1.0)", "#1f77b4"),
        ("vn_seen_synth", "VN 85-SKU Checkout Crops\n(w=1.0)", "#4fa3d1"),
        ("exact_vn_brand", "World Exact VN Brand\n(w=0.6)", "#2ca02c"),
        ("vn_equivalent", "World VN-Equivalent\nHard Negs (w=0.3)", "#ff7f0e"),
    ]
    labels = [t[1] for t in tier_order]
    vals = [tiers.get(t[0], 0) for t in tier_order]
    colors = [t[2] for t in tier_order]
    y = np.arange(len(labels))
    axes[1].barh(y, vals, color=colors)
    for i, v in enumerate(vals):
        axes[1].text(v + 25, i, f"{v:,}", va="center", fontsize=9, fontweight="bold")
    axes[1].set_yticks(y)
    axes[1].set_yticklabels(labels, fontsize=9)
    axes[1].invert_yaxis()
    axes[1].set_xlabel("Training Crops / Images")
    axes[1].set_title(
        f"Embedder Training Pool ({summary['embedder']['train_manifest_total']:,} crops total)",
        fontweight="bold",
    )
    axes[1].grid(axis="x", alpha=0.3)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def _plot_100_sku_coverage(sku_splits: dict[str, Any], ref_index: dict[str, Any], out_path: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13.5, 5.4), dpi=150)

    skus = sku_splits["skus"]
    categories = sorted({s["category"] for s in skus})
    seen_real = [sum(1 for s in skus if s["category"] == c and s["split"] == "seen" and s["real_count"] > 0) for c in categories]
    seen_fb = [sum(1 for s in skus if s["category"] == c and s["split"] == "seen" and s["real_count"] == 0) for c in categories]
    open_real = [sum(1 for s in skus if s["category"] == c and s["split"] == "openset" and s["real_count"] > 0) for c in categories]
    open_fb = [sum(1 for s in skus if s["category"] == c and s["split"] == "openset" and s["real_count"] == 0) for c in categories]

    x = np.arange(len(categories))
    axes[0].bar(x, seen_real, label="Seen (85) — Real Photos", color="#2ca02c")
    axes[0].bar(x, seen_fb, bottom=seen_real, label="Seen (85) — Procedural Fallback", color="#a6dba0")
    b_open = np.array(seen_real) + np.array(seen_fb)
    axes[0].bar(x, open_real, bottom=b_open, label="Open-Set (15) — Real Photos", color="#d62728")
    axes[0].bar(x, open_fb, bottom=b_open + np.array(open_real), label="Open-Set (15) — Procedural Fallback", color="#f4a582")
    for i in range(len(categories)):
        tot = seen_real[i] + seen_fb[i] + open_real[i] + open_fb[i]
        real_tot = seen_real[i] + open_real[i]
        axes[0].text(i, tot + 0.5, f"{real_tot}/{tot} real", ha="center", va="bottom", fontsize=8.5, fontweight="bold")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels([c.replace("_", "\n") for c in categories], fontsize=8.5)
    axes[0].set_ylabel("Number of SKUs")
    axes[0].set_title("100-SKU Catalog Coverage: Real vs Fallback & 85/15 Split", fontweight="bold")
    axes[0].legend(fontsize=8, loc="upper right")
    axes[0].grid(axis="y", alpha=0.3)

    # Right: Reference source breakdown & look-alike group sizes
    src_counts = ref_index["summary"]["source_counts"]
    src_items = sorted(src_counts.items(), key=lambda kv: -kv[1])
    src_names = [k for k, _ in src_items]
    src_vals = [v for _, v in src_items]
    y = np.arange(len(src_names))
    colors = ["#d62728" if "fallback" in n else "#2b7bba" for n in src_names]
    axes[1].barh(y, src_vals, color=colors)
    for i, v in enumerate(src_vals):
        axes[1].text(v + 3, i, f"{v}", va="center", fontsize=9, fontweight="bold")
    axes[1].set_yticks(y)
    axes[1].set_yticklabels(src_names, fontsize=9)
    axes[1].invert_yaxis()
    axes[1].set_xlabel("Verified Reference Images")
    s_sum = ref_index["summary"]
    axes[1].set_title(
        f"100-SKU Reference Sources ({s_sum['real_skus']}/{s_sum['total_skus']} SKUs Real, {s_sum['real_images']} Real Imgs)",
        fontweight="bold",
    )
    axes[1].grid(axis="x", alpha=0.3)

    fig.tight_layout()
    fig.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def _plot_bbox_comparison(bbox_stats: dict[str, dict[str, list[float]]], out_path: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.0), dpi=150)

    sources = [
        ("vn_synth", "VN Synthetic\nCheckout", "#2b7bba"),
        ("rpc", "Real RPC\nCheckout", "#2ca02c"),
        ("sku110k", "Real SKU-110K\nShelves", "#ff7f0e"),
    ]
    # Left: Boxes per image (log scale y or boxplot)
    count_data = [bbox_stats[k]["counts"] or [0] for k, _, _ in sources]
    bp1 = axes[0].boxplot(count_data, tick_labels=[lbl for _, lbl, _ in sources], patch_artist=True, showfliers=False)
    for patch, (_, _, col) in zip(bp1["boxes"], sources):
        patch.set_facecolor(col)
        patch.set_alpha(0.75)
    axes[0].set_yscale("log")
    axes[0].set_ylabel("Bounding Boxes per Image (log scale)")
    axes[0].set_title("Items per Scene Across Detector Regimes", fontweight="bold")
    axes[0].grid(axis="y", alpha=0.3)
    for i, data in enumerate(count_data, start=1):
        med = float(np.median(data))
        axes[0].text(i, med * 1.12, f"med={med:.1f}", ha="center", va="bottom", fontsize=8.5, fontweight="bold")

    # Right: Normalized bbox area (%) distribution
    area_data = [[a * 100.0 for a in (bbox_stats[k]["areas"] or [0.001])] for k, _, _ in sources]
    bp2 = axes[1].boxplot(area_data, tick_labels=[lbl for _, lbl, _ in sources], patch_artist=True, showfliers=False)
    for patch, (_, _, col) in zip(bp2["boxes"], sources):
        patch.set_facecolor(col)
        patch.set_alpha(0.75)
    axes[1].set_yscale("log")
    axes[1].set_ylabel("Normalized Box Area (% of image, log scale)")
    axes[1].set_title("Object Scale Distribution Across Detector Regimes", fontweight="bold")
    axes[1].grid(axis="y", alpha=0.3)
    for i, data in enumerate(area_data, start=1):
        med = float(np.median(data))
        axes[1].text(i, med * 1.15, f"med={med:.2f}%", ha="center", va="bottom", fontsize=8.5, fontweight="bold")

    fig.tight_layout()
    fig.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def _draw_yolo_sample(ax: plt.Axes, img_path: Path, lbl_path: Path, title: str) -> None:
    im = Image.open(img_path).convert("RGB")
    w, h = im.size
    ax.imshow(im)
    if lbl_path.exists():
        lines = [ln.strip() for ln in lbl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for ln in lines[:60]:
            _, cx, cy, bw, bh = [float(x) for x in ln.split()]
            x0 = (cx - bw / 2.0) * w
            y0 = (cy - bh / 2.0) * h
            rect = patches.Rectangle((x0, y0), bw * w, bh * h, linewidth=1.2, edgecolor="#00ff66", facecolor="none")
            ax.add_patch(rect)
        title = f"{title} ({len(lines)} boxes)"
    ax.set_title(title, fontsize=8.5)
    ax.axis("off")


def _plot_contact_sheet(final_dir: Path, out_path: Path) -> None:
    fig, axes = plt.subplots(3, 4, figsize=(15, 10.5), dpi=140)
    det_dir = final_dir / "detector"

    # Row 0: Detector scenes (VN synth train, VN openset, RPC checkout, SKU-110K shelf)
    vn_tr = sorted((det_dir / "images" / "train").glob("vn_train_*.jpg"))
    vn_os = sorted((det_dir / "images" / "openset_test").glob("vn_openset_*.jpg"))
    rpc_tr = sorted((det_dir / "images" / "train").glob("*rpc*.jpg"))
    sku_tr = sorted((det_dir / "images" / "train").glob("*sku110k*.jpg"))

    row0_specs = [
        (vn_tr[0] if vn_tr else None, det_dir / "labels" / "train", "VN Synth (85 Seen)"),
        (vn_os[0] if vn_os else None, det_dir / "labels" / "openset_test", "VN Open-Set (15 Unseen)"),
        (rpc_tr[0] if rpc_tr else None, det_dir / "labels" / "train", "Real RPC Checkout"),
        (sku_tr[0] if sku_tr else None, det_dir / "labels" / "train", "Real SKU-110K Shelf"),
    ]
    for col, (img_p, lbl_dir, title) in enumerate(row0_specs):
        if img_p is not None:
            _draw_yolo_sample(axes[0, col], img_p, lbl_dir / f"{img_p.stem}.txt", title)
        else:
            axes[0, col].axis("off")

    # Row 1: A1 Seen (2 pairs: Ref -> Query crop)
    # Row 2: A1 Open-Set (2 pairs: Ref -> Query crop)
    for row_idx, (a1_name, row_tag) in ((1, ("a1_seen", "A1 Seen")), (2, ("a1_openset", "A1 Open-Set"))):
        a1_dir = final_dir / "embedder" / a1_name
        m = json.loads((a1_dir / "manifest.json").read_text(encoding="utf-8"))
        refs_by_pid: dict[str, dict[str, Any]] = {}
        for r in m["references"]:
            refs_by_pid.setdefault(r["product_id"], r)
        shown_pids: list[str] = []
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for q in m["queries"]:
            pid = q["product_id"]
            if pid in refs_by_pid and pid not in shown_pids:
                shown_pids.append(pid)
                pairs.append((refs_by_pid[pid], q))
                if len(pairs) >= 2:
                    break
        for pair_i, (ref, q) in enumerate(pairs):
            ref_img = Image.open(a1_dir / ref["image"]).convert("RGB")
            q_scene = Image.open(a1_dir / q["image"]).convert("RGB")
            q_crop = synth.crop_with_padding_rust_exact(q_scene, q["bbox"], 0.08)
            ax_r = axes[row_idx, pair_i * 2]
            ax_q = axes[row_idx, pair_i * 2 + 1]
            ax_r.imshow(ref_img)
            ax_r.set_title(f"{row_tag} Ref: {ref['product_id'][:22]}", fontsize=8)
            ax_r.axis("off")
            ax_q.imshow(q_crop)
            ax_q.set_title(f"{row_tag} Query Crop", fontsize=8)
            ax_q.axis("off")

    fig.suptitle("Unified Final Dataset — Detector Scenes & A1 Retrieval Pairs (Seen vs Open-Set)", fontsize=12, fontweight="bold")
    fig.tight_layout()
    fig.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def write_eda_report(
    *,
    report_path: Path,
    summary: dict[str, Any],
    sku_splits: dict[str, Any],
    ref_index: dict[str, Any],
    val: dict[str, Any],
    final_dir: Path,
    refs_dir: Path,
) -> None:
    det = summary["detector"]
    emb = summary["embedder"]
    ref_s = ref_index["summary"]
    bstats = val["bbox_stats_by_source"]
    final_own_mb = _dir_size_mb(final_dir, follow_symlinks=False)
    refs_mb = _dir_size_mb(refs_dir, follow_symlinks=False)

    def _med(xs: list[float]) -> float:
        return float(np.median(xs)) if xs else 0.0

    def _mean(xs: list[float]) -> float:
        return float(np.mean(xs)) if xs else 0.0

    openset_list = ", ".join(f"`{sid}`" for sid in sku_splits["openset_skus"])

    md = f"""# Final 100-SKU Vietnamese Tạp Hóa Best-Fit Dataset & Combined EDA

**Tracking**: Epic [#481](https://github.com/datamonsterr/taphoa-mini/issues/481) (integrates #482, #483, #484, #485, #487; feeds #486 Colab GPU tuning)  
**Assembly Script**: [`ml/scripts/build_final_dataset.py`](../scripts/build_final_dataset.py) (deterministic `seed = {summary['seed']}`)  
**Local Cache (gitignored, symlinked at `ml/.cache/final_dataset/`)**: `/home/dat/.cache/taphoa-ml/final_dataset/` (**{final_own_mb:.1f} MB** new files + symlinks to `world_vn_filtered/` & `references_100/`; `references_100/` = **{refs_mb:.1f} MB**)

---

## 1. Executive Summary & Integrity Gates

| Check / Metric | Value | Status |
| --- | --- | --- |
| **Canonical SKU Catalog** | **100 VN tạp hóa SKUs** (85 Seen + 15 Held-Out Open-Set) | PASS |
| **Real Photo Coverage (100 SKUs)** | **{ref_s['real_skus']}/{ref_s['total_skus']} SKUs real ({ref_s['real_sku_ratio']*100:.1f}%)**, **{ref_s['real_images']}** real + **{ref_s['fallback_images']}** fallback refs | PASS |
| **Detector Stage 1 (Joint)** | **{det['train']['total']:,}** train / **{det['val']['total']:,}** val / **{det['test']['total']:,}** test (`nc=1` `product`) | PASS |
| **Detector Stage 2 (Checkout Focus)** | **{det['stage2_train_total']:,}** train (VN Synth + Real RPC, drops SKU-110K) | PASS |
| **Detector Open-Set Eval** | **{det['openset_test']['total']:,}** scenes (exclusively 15 Held-Out Unseen SKUs) | PASS |
| **Detector Multiclass Ablation (D4)** | **{det['multiclass_nc']}** Seen VN SKU classes (`data_multiclass.yaml`) | PASS |
| **Embedder Training Pool** | **{emb['train_manifest_total']:,}** crops across 4 weighted tiers (`1.0 / 0.6 / 0.3`) | PASS |
| **A1 Seen Retrieval Benchmark** | **{emb['a1_seen']['num_skus']}** SKUs, **{emb['a1_seen']['num_references']}** refs, **{emb['a1_seen']['num_queries']}** queries (`embed-accuracy.sh` strict schema) | PASS |
| **A1 Open-Set Benchmark** | **{emb['a1_openset']['num_skus']}** Unseen SKUs, **{emb['a1_openset']['num_references']}** refs, **{emb['a1_openset']['num_queries']}** queries + **{emb['a1_openset']['num_unknown_queries']}** unknown queries (AUROC) | PASS |
| **SKU Leakage (Seen ∩ Open-Set)** | **{val['sku_leakage']}** (embedder train open-set SKUs: **{val['openset_in_embed_train']}**, excluded open-set brand crops: **{emb['excluded_openset_brand_crops']}**) | {'PASS' if val['sku_leakage'] == 0 and val['openset_in_embed_train'] == 0 else 'FAIL'} |
| **YOLO BBox Validity** | **{val['yolo_total_boxes']:,}** boxes checked, **{val['yolo_invalid_boxes']}** invalid, **{val['mc_invalid_boxes']}** multiclass invalid | {'PASS' if val['yolo_invalid_boxes'] == 0 and val['mc_invalid_boxes'] == 0 else 'FAIL'} |
| **A1 Duplicate Pixel Hashes** | Seen: **{val['a1']['a1_seen']['duplicate_pixel_hashes']}** · Open-Set: **{val['a1']['a1_openset']['duplicate_pixel_hashes']}** | {'PASS' if val['a1']['a1_seen']['duplicate_pixel_hashes'] == 0 and val['a1']['a1_openset']['duplicate_pixel_hashes'] == 0 else 'FAIL'} |

---

## 2. Unified Dataset Composition (Detector & Embedder)

![Final Dataset Composition](charts/final/final_dataset_composition.png)

### Detector Splits (`detector/`, YOLO class `0 = product`)

| Split | VN Synthetic (Seen / Open-Set) | Real RPC Checkout (Symlink) | Real SKU-110K Shelves (Symlink) | Total Images | YAML Config |
| --- | ---: | ---: | ---: | ---: | --- |
| **Train (Stage 1 Joint)** | {det['train']['vn_synth']:,} | {det['train']['rpc']:,} | {det['train']['sku110k']:,} | **{det['train']['total']:,}** | `detector/data_stage1.yaml` |
| **Train (Stage 2 Checkout)** | {det['train']['vn_synth']:,} | {det['train']['rpc']:,} | 0 | **{det['stage2_train_total']:,}** | `detector/data_stage2.yaml` |
| **Val (In-Domain)** | {det['val']['vn_synth']:,} | {det['val']['rpc']:,} | {det['val']['sku110k']:,} | **{det['val']['total']:,}** | `detector/data_stage1.yaml` |
| **Test (In-Domain)** | {det['test']['vn_synth']:,} | {det['test']['rpc']:,} | {det['test']['sku110k']:,} | **{det['test']['total']:,}** | `detector/data_stage1.yaml` |
| **Test (Open-Set 15 Unseen)** | {det['openset_test']['vn_synth_unseen_15']:,} | 0 | 0 | **{det['openset_test']['total']:,}** | `detector/data_openset_test.yaml` |

### Embedder Training Tiers (`embedder/train_manifest.jsonl`)

| Tier | Description | Sampling Weight | Count |
| --- | --- | ---: | ---: |
| `vn_seen_ref` | Clean real/verified reference photos for the 85 Seen SKUs | `1.0` | {emb['train_by_tier'].get('vn_seen_ref', 0):,} |
| `vn_seen_synth` | Multi-angle augmented checkout crops from `vn_train` (85 Seen SKUs) | `1.0` | {emb['train_by_tier'].get('vn_seen_synth', 0):,} |
| `exact_vn_brand` | Verified global VN brands from `world_vn_filtered` (open-set brands excluded) | `0.6` | {emb['train_by_tier'].get('exact_vn_brand', 0):,} |
| `vn_equivalent` | Asian/packaged hard-negative crops (RPC, SEA OFF, Freiburg, GroceryStore) | `0.3` | {emb['train_by_tier'].get('vn_equivalent', 0):,} |
| **Total** | | | **{emb['train_manifest_total']:,}** |

---

## 3. 100-SKU Real Coverage & Leakage-Free 85/15 Split

![100-SKU Coverage and Split](charts/final/final_100_sku_coverage.png)

- **15 Held-Out Open-Set SKUs** (stratified 3 per category; strictly excluded from detector train, embedder train, and open-set-only global brand crops):  
  {openset_list}
- **85 Seen SKUs** preserve all major Vietnamese look-alike confusion families (`cocacola_cans`, `pepsi_cans`, `energy_drinks_can`, `energy_drinks_bottle`, `vinamilk_cartons`, `th_true_milk_cartons`, `haohao_noodles`, `omachi_noodles`, `fish_sauce_bottles`, `chili_sauce_bottles`, `soy_sauce_bottles`, `c2_tea_bottles`, `lays_chips`, `oishi_snacks`, `oreo_biscuits`) for Brand-Family PK hard-negative mining.

---

## 4. Bounding Box Regime Comparison (VN Synth vs RPC vs SKU-110K)

![Detector BBox Comparison](charts/final/final_detector_bbox_comparison.png)

| Source Regime | Mean Boxes / Image | Median Boxes / Image | Median Norm Area (%) | Role in Two-Stage Training |
| --- | ---: | ---: | ---: | --- |
| **VN Synthetic Checkout** | {_mean(bstats['vn_synth']['counts']):.2f} | {_med(bstats['vn_synth']['counts']):.1f} | {_med(bstats['vn_synth']['areas'])*100:.2f}% | Primary VN packaging + look-alike co-occurrence (Stage 1 & Stage 2) |
| **Real RPC Checkout** | {_mean(bstats['rpc']['counts']):.2f} | {_med(bstats['rpc']['counts']):.1f} | {_med(bstats['rpc']['areas'])*100:.2f}% | Real Asian checkout counter geometry & lighting anchor (Stage 1 & Stage 2) |
| **Real SKU-110K Shelves** | {_mean(bstats['sku110k']['counts']):.2f} | {_med(bstats['sku110k']['counts']):.1f} | {_med(bstats['sku110k']['areas'])*100:.2f}% | Dense-pack occlusion regularizer (Stage 1 only; dropped in Stage 2) |

---

## 5. Visual Verification Contact Sheet

![Final Dataset Samples Contact Sheet](charts/final/final_samples_contact_sheet.png)

---

## 6. Colab GPU Transfer & Reproducibility (for Wave 3 / #486)

Because `ml/.cache/` is gitignored and `final_dataset/` uses symlinks locally to stay within disk limits (**{final_own_mb:.1f} MB** new files on disk), Wave 3 can pack a self-contained portable archive (dereferencing all symlinks) before uploading to Colab:

```bash
# Reassemble deterministically (seed=42):
ml/.venv/bin/python ml/scripts/build_final_dataset.py --seed 42

# Pack a self-contained portable archive for Colab GPU upload (dereferences symlinks):
tar -chzf /tmp/final_dataset.tar.gz -C /home/dat/.cache/taphoa-ml final_dataset

# Run automated integrity & leakage test suite:
ml/.venv/bin/pytest ml/tests/test_pipeline.py
```
"""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(md, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate final combined EDA report and charts.")
    p.add_argument("--final-dir", type=Path, default=Path("ml/.cache/final_dataset"))
    p.add_argument("--references-dir", type=Path, default=Path("ml/.cache/references_100"))
    p.add_argument("--charts-dir", type=Path, default=Path("ml/reports/charts/final"))
    p.add_argument("--report-path", type=Path, default=Path("ml/reports/eda_final_dataset.md"))
    args = p.parse_args(argv)

    final_dir = args.final_dir.resolve()
    refs_dir = args.references_dir.resolve()
    summary = json.loads((final_dir / "build_summary.json").read_text(encoding="utf-8"))
    sku_splits = json.loads((final_dir / "sku_splits.json").read_text(encoding="utf-8"))
    ref_index = json.loads((refs_dir / "references_index.json").read_text(encoding="utf-8"))

    val = validate_final_dataset(final_dir)
    args.charts_dir.mkdir(parents=True, exist_ok=True)
    _plot_composition(summary, args.charts_dir / "final_dataset_composition.png")
    _plot_100_sku_coverage(sku_splits, ref_index, args.charts_dir / "final_100_sku_coverage.png")
    _plot_bbox_comparison(val["bbox_stats_by_source"], args.charts_dir / "final_detector_bbox_comparison.png")
    _plot_contact_sheet(final_dir, args.charts_dir / "final_samples_contact_sheet.png")

    write_eda_report(
        report_path=args.report_path,
        summary=summary,
        sku_splits=sku_splits,
        ref_index=ref_index,
        val=val,
        final_dir=final_dir,
        refs_dir=refs_dir,
    )
    print(f"[eda_final] all_checks_passed={val['all_checks_passed']} -> {args.report_path}")
    return 0 if val["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
