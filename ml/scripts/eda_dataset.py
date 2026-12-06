#!/usr/bin/env python3
"""Validate synthetic dataset and generate EDA charts + Markdown report.

Produces PNG charts in --charts-dir (including visual contact sheets with bboxes)
and a comprehensive report in --report-path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import struct
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def exact_pixel_sha256(img: Image.Image) -> str:
    rgb = img.convert("RGB")
    h = hashlib.sha256()
    h.update(struct.pack("<II", rgb.width, rgb.height))
    h.update(rgb.tobytes())
    return h.hexdigest()


def crop_with_padding(img: Image.Image, bbox: list[float], pad_frac: float = 0.08) -> Image.Image:
    x, y, w, h = bbox
    pad_x, pad_y = w * pad_frac, h * pad_frac
    x0 = max(0, int(math.floor(x - pad_x)))
    y0 = max(0, int(math.floor(y - pad_y)))
    x1 = min(img.width, int(math.ceil(x + w + pad_x)))
    y1 = min(img.height, int(math.ceil(y + h + pad_y)))
    return img.crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1))).convert("RGB")


def validate_dataset(dataset_dir: Path) -> dict[str, Any]:
    """Run structural integrity checks on YOLO labels, split isolation, and A1 manifest."""
    yolo_dir = dataset_dir / "yolo"
    a1_dir = dataset_dir / "a1"

    split_files: dict[str, set[str]] = {}
    yolo_boxes_total = 0
    yolo_invalid_boxes = 0

    for split in ("train", "val", "test"):
        img_dir = yolo_dir / "images" / split
        lbl_dir = yolo_dir / "labels" / split
        imgs = {p.stem for p in img_dir.glob("*.jpg")}
        lbls = {p.stem for p in lbl_dir.glob("*.txt")}
        split_files[split] = imgs
        if imgs != lbls:
            raise AssertionError(f"Mismatch between images and labels in {split}")
        for stem in sorted(lbls):
            for line in (lbl_dir / f"{stem}.txt").read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if not parts:
                    continue
                yolo_boxes_total += 1
                cls_id = int(parts[0])
                cx, cy, bw, bh = map(float, parts[1:5])
                if cls_id < 0 or not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0 and 0.0 < bw <= 1.0 and 0.0 < bh <= 1.0):
                    yolo_invalid_boxes += 1

    split_overlap = (
        len(split_files["train"] & split_files["val"])
        + len(split_files["train"] & split_files["test"])
        + len(split_files["val"] & split_files["test"])
    )

    manifest = json.loads((a1_dir / "manifest.json").read_text(encoding="utf-8"))
    allowed_top = {"references", "queries"}
    extra_top = set(manifest.keys()) - allowed_top

    seen_fps: set[str] = set()
    dup_fps = 0
    ref_ids: set[str] = set()
    for ref in manifest["references"]:
        ref_ids.add(ref["product_id"])
        fp = exact_pixel_sha256(Image.open(a1_dir / ref["image"]))
        if fp in seen_fps:
            dup_fps += 1
        seen_fps.add(fp)

    orphan_queries = 0
    for q in manifest["queries"]:
        if q["product_id"] not in ref_ids:
            orphan_queries += 1
        im = Image.open(a1_dir / q["image"]).convert("RGB")
        crop = crop_with_padding(im, q["bbox"], 0.08) if "bbox" in q else im
        fp = exact_pixel_sha256(crop)
        if fp in seen_fps:
            dup_fps += 1
        seen_fps.add(fp)

    return {
        "yolo_boxes_total": yolo_boxes_total,
        "yolo_invalid_boxes": yolo_invalid_boxes,
        "split_overlap_count": split_overlap,
        "a1_extra_top_keys": sorted(extra_top),
        "a1_references": len(manifest["references"]),
        "a1_queries": len(manifest["queries"]),
        "a1_unique_ref_products": len(ref_ids),
        "a1_orphan_queries": orphan_queries,
        "a1_duplicate_pixel_hashes": dup_fps,
        "all_checks_passed": (
            yolo_invalid_boxes == 0
            and split_overlap == 0
            and not extra_top
            and orphan_queries == 0
            and dup_fps == 0
        ),
    }


def plot_class_balance(scenes: list[dict[str, Any]], ref_skus: dict[str, dict[str, Any]], out_path: Path) -> None:
    counts = Counter()
    for sc in scenes:
        for it in sc["items"]:
            counts[it["sku_id"]] += 1

    items_sorted = sorted(counts.items(), key=lambda kv: kv[1])
    labels = [k for k, _ in items_sorted]
    vals = [v for _, v in items_sorted]
    colors = [
        "#2563eb" if ref_skus.get(k, {}).get("real_count", 0) > 0 else "#f59e0b"
        for k in labels
    ]

    fig, ax = plt.subplots(figsize=(10, max(5.5, len(labels) * 0.28)))
    bars = ax.barh(labels, vals, color=colors, edgecolor="#1e293b", linewidth=0.4)
    ax.set_xlabel("Synthesized Instance Count")
    ax.set_title("Class Balance Across Synthetic Dataset (Blue = Real Photo Source, Amber = Procedural Fallback)")
    ax.grid(axis="x", linestyle="--", alpha=0.4)
    mean_v = float(np.mean(vals)) if vals else 0.0
    ax.axvline(mean_v, color="#dc2626", linestyle="--", linewidth=1.2, label=f"Mean = {mean_v:.1f}")
    ax.legend(loc="lower right")
    for bar, v in zip(bars, vals):
        ax.text(v + 0.8, bar.get_y() + bar.get_height() / 2, str(v), va="center", fontsize=8)
    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_items_per_scene(scenes: list[dict[str, Any]], out_path: Path) -> None:
    by_split: dict[str, list[int]] = defaultdict(list)
    for sc in scenes:
        by_split[sc["split"]].append(sc["num_items"])

    max_k = max((sc["num_items"] for sc in scenes), default=8)
    bins = np.arange(0.5, max_k + 1.5, 1.0)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.4))
    ax1.hist(
        [by_split["train"], by_split["val"], by_split["test"]],
        bins=bins,
        stacked=True,
        label=["train", "val", "test"],
        color=["#2563eb", "#10b981", "#f59e0b"],
        edgecolor="#0f172a",
        linewidth=0.6,
    )
    ax1.set_xticks(range(1, max_k + 1))
    ax1.set_xlabel("Products per Checkout Scene")
    ax1.set_ylabel("Number of Scenes")
    ax1.set_title("Items-per-Scene Distribution by Split")
    ax1.legend()
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    bg_counts = Counter(sc["bg_type"] for sc in scenes)
    lookalike_cnt = sum(1 for sc in scenes if sc.get("is_lookalike_scene"))
    ax2.bar(list(bg_counts.keys()), list(bg_counts.values()), color="#6366f1", edgecolor="#1e1b4b")
    ax2.set_ylabel("Scenes")
    ax2.set_title(f"Background Types (Look-Alike Co-Occurrence: {lookalike_cnt}/{len(scenes)} = {100*lookalike_cnt/max(1,len(scenes)):.1f}%)")
    ax2.tick_params(axis="x", rotation=22)
    ax2.grid(axis="y", linestyle="--", alpha=0.4)

    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_bbox_distributions(scenes: list[dict[str, Any]], out_path: Path) -> None:
    areas: list[float] = []
    aspects: list[float] = []
    for sc in scenes:
        w_img, h_img = sc["width"], sc["height"]
        for it in sc["items"]:
            _, _, bw, bh = it["bbox_xywh"]
            areas.append((bw * bh) / float(w_img * h_img))
            aspects.append(bw / float(max(1, bh)))

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.4))
    ax1.hist(areas, bins=30, color="#0ea5e9", edgecolor="#0c4a6e", alpha=0.85)
    med_a = float(np.median(areas))
    ax1.axvline(med_a, color="#dc2626", linestyle="--", label=f"Median = {med_a:.3f}")
    ax1.set_xlabel("Normalized BBox Area (bbox_area / image_area)")
    ax1.set_ylabel("Instances")
    ax1.set_title("Normalized Bounding Box Area Distribution")
    ax1.legend()
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    ax2.hist(aspects, bins=30, color="#8b5cf6", edgecolor="#3b0764", alpha=0.85)
    med_r = float(np.median(aspects))
    ax2.axvline(med_r, color="#dc2626", linestyle="--", label=f"Median = {med_r:.2f}")
    ax2.set_xlabel("Bounding Box Aspect Ratio (width / height)")
    ax2.set_ylabel("Instances")
    ax2.set_title("Bounding Box Aspect Ratio Distribution")
    ax2.legend()
    ax2.grid(axis="y", linestyle="--", alpha=0.4)

    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_lighting_and_occlusion(scenes: list[dict[str, Any]], out_path: Path) -> None:
    by_light_b: dict[str, list[float]] = defaultdict(list)
    by_light_c: dict[str, list[float]] = defaultdict(list)
    ious: list[float] = []
    for sc in scenes:
        by_light_b[sc["lighting"]].append(sc["mean_brightness"])
        by_light_c[sc["lighting"]].append(sc["contrast_std"])
        for it in sc["items"]:
            ious.append(it.get("max_iou", 0.0))

    lights = sorted(by_light_b.keys())
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.4))

    ax1.boxplot([by_light_b[l] for l in lights], tick_labels=lights, patch_artist=True)
    ax1.set_ylabel("Mean Grayscale Brightness (0-255)")
    ax1.set_title("Scene Brightness by Vietnamese Tap Hoa Lighting Preset")
    ax1.tick_params(axis="x", rotation=20)
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    nz_ious = [v for v in ious if v > 0.0]
    ax2.hist(ious, bins=25, color="#f97316", edgecolor="#7c2d12", alpha=0.85)
    ax2.set_xlabel("Max Pairwise BBox IoU per Instance")
    ax2.set_ylabel("Instances")
    ax2.set_title(
        f"Partial Occlusion IoU ({len(nz_ious)}/{len(ious)} = {100*len(nz_ious)/max(1,len(ious)):.1f}% overlapping)"
    )
    ax2.grid(axis="y", linestyle="--", alpha=0.4)

    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_real_vs_fallback(ref_summary: dict[str, Any], out_path: Path) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.2))

    cats = ["SKUs", "Reference Images"]
    real_vals = [ref_summary.get("real_skus", 0), ref_summary.get("real_images", 0)]
    fb_vals = [ref_summary.get("fallback_skus", 0), ref_summary.get("fallback_images", 0)]
    x = np.arange(len(cats))
    w = 0.36
    ax1.bar(x - w / 2, real_vals, width=w, label="Real Photos", color="#16a34a")
    ax1.bar(x + w / 2, fb_vals, width=w, label="Procedural Fallback", color="#f59e0b")
    ax1.set_xticks(x)
    ax1.set_xticklabels(cats)
    ax1.set_ylabel("Count")
    ax1.set_title("Real vs Procedural Fallback Coverage")
    ax1.legend()
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    src_counts = ref_summary.get("source_counts", {})
    if src_counts:
        s_keys = list(src_counts.keys())
        s_vals = [src_counts[k] for k in s_keys]
        ax2.bar(s_keys, s_vals, color="#0284c7", edgecolor="#0c4a6e")
        ax2.set_ylabel("Images Collected")
        ax2.set_title("Reference Image Breakdown by Source")
        ax2.tick_params(axis="x", rotation=20)
        ax2.grid(axis="y", linestyle="--", alpha=0.4)

    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_contact_sheet(
    dataset_dir: Path,
    scenes: list[dict[str, Any]],
    out_path: Path,
    seed: int = 42,
    rows: int = 3,
    cols: int = 4,
) -> None:
    rng = random.Random(seed)
    # Pick diverse scenes (mix of lookalike & normal, different lighting & bg)
    sample_n = min(rows * cols, len(scenes))
    chosen = rng.sample(scenes, sample_n)

    palette = [
        (37, 99, 235),
        (220, 38, 38),
        (22, 163, 74),
        (217, 119, 6),
        (147, 51, 234),
        (14, 165, 233),
        (219, 39, 119),
        (101, 163, 13),
    ]
    font = ImageFont.load_default()

    fig, axes = plt.subplots(rows, cols, figsize=(16, 10))
    axes_flat = axes.flatten() if hasattr(axes, "flatten") else [axes]

    for ax, sc in zip(axes_flat, chosen):
        img_p = dataset_dir / "yolo" / sc["image_rel"]
        im = Image.open(img_p).convert("RGB")
        draw = ImageDraw.Draw(im)
        for idx, it in enumerate(sc["items"]):
            x0, y0, bw, bh = it["bbox_xywh"]
            col = palette[idx % len(palette)]
            draw.rectangle([x0, y0, x0 + bw, y0 + bh], outline=col, width=3)
            lbl = it["sku_id"][:18]
            draw.rectangle([x0, max(0, y0 - 14), min(im.width, x0 + len(lbl) * 6 + 6), y0], fill=col)
            draw.text((x0 + 3, max(0, y0 - 13)), lbl, fill=(255, 255, 255), font=font)
        ax.imshow(im)
        tag = " [LOOKALIKE]" if sc.get("is_lookalike_scene") else ""
        ax.set_title(f"{sc['scene_id']} ({sc['num_items']} items, {sc['lighting']}){tag}", fontsize=8.5)
        ax.axis("off")

    for ax in axes_flat[len(chosen) :]:
        ax.axis("off")

    fig.suptitle("Synthetic Vietnamese Tap Hoa Checkout Scenes (Ground-Truth YOLO BBoxes)", fontsize=13, fontweight="bold")
    plt.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def write_markdown_report(
    meta: dict[str, Any],
    ref_index: dict[str, Any],
    validation: dict[str, Any],
    report_path: Path,
    charts_rel_prefix: str,
) -> None:
    scenes = meta["scenes"]
    ref_s = ref_index.get("summary", {})
    n_scenes = meta["num_scenes"]
    n_inst = meta["total_instances"]
    items_per_scene = [sc["num_items"] for sc in scenes]
    brightness = [sc["mean_brightness"] for sc in scenes]
    contrast = [sc["contrast_std"] for sc in scenes]
    areas = [
        (it["bbox_xywh"][2] * it["bbox_xywh"][3]) / float(sc["width"] * sc["height"])
        for sc in scenes
        for it in sc["items"]
    ]
    aspects = [
        it["bbox_xywh"][2] / float(max(1, it["bbox_xywh"][3]))
        for sc in scenes
        for it in sc["items"]
    ]
    ious = [it.get("max_iou", 0.0) for sc in scenes for it in sc["items"]]
    lookalike_scenes = sum(1 for sc in scenes if sc.get("is_lookalike_scene"))
    real_inst = sum(1 for sc in scenes for it in sc["items"] if it.get("is_real_source"))

    sku_inst_counts = Counter(it["sku_id"] for sc in scenes for it in sc["items"])
    min_cls = min(sku_inst_counts.values()) if sku_inst_counts else 0
    max_cls = max(sku_inst_counts.values()) if sku_inst_counts else 0

    src_rows = "\n".join(
        f"| `{src}` | {cnt} | {100.0 * cnt / max(1, ref_s.get('total_images', 1)):.1f}% |"
        for src, cnt in sorted(ref_s.get("source_counts", {}).items(), key=lambda kv: -kv[1])
    )

    md = f"""# Programmatic Synthetic Vietnamese Tạp Hóa Dataset — EDA & Validation Report

**Tracking Issue**: #484 (Parent Epic: #481)  
**Catalog Origin**: `{ref_index.get("catalog_origin", "unknown")}`  
**Deterministic Seed**: `{meta["seed"]}`  
**Resolution**: `{meta["img_width"]}x{meta["img_height"]}`  

## 1. Executive Summary

| Metric | Value |
|---|---|
| Total SKUs | **{meta["num_skus"]}** |
| Real-Photo SKUs vs Procedural Fallback | **{ref_s.get("real_skus", 0)} real ({ref_s.get("real_sku_ratio", 0)*100:.1f}%)** / {ref_s.get("fallback_skus", 0)} fallback |
| Collected Reference Images | **{ref_s.get("total_images", 0)}** ({ref_s.get("real_images", 0)} real, {ref_s.get("fallback_images", 0)} fallback; {ref_s.get("duplicates_dropped", 0)} dupes dropped) |
| Synthesized Checkout Scenes | **{n_scenes}** (`train`: {meta["split_counts"]["train"]}, `val`: {meta["split_counts"]["val"]}, `test`: {meta["split_counts"]["test"]}) |
| Total Object Instances (YOLO BBoxes) | **{n_inst}** ({100.0*real_inst/max(1, n_inst):.1f}% from real product photos) |
| Items per Scene (min / mean / max) | {min(items_per_scene)} / **{np.mean(items_per_scene):.2f}** / {max(items_per_scene)} |
| Hard-Negative Look-Alike Scenes | **{lookalike_scenes}** ({100.0*lookalike_scenes/max(1, n_scenes):.1f}%) |
| Class Balance (min / max instances per SKU) | {min_cls} / {max_cls} (ratio {max_cls/max(1, min_cls):.2f}x) |
| A1 Few-Shot Manifest (`a1/manifest.json`) | **{validation["a1_references"]}** enrollment refs, **{validation["a1_queries"]}** held-out test queries |

## 2. Automated Integrity & A1 Compatibility Checks

All automated pipeline checks match `apps/backend/crates/recognition/examples/embed_accuracy.rs`:

| Check | Result | Details |
|---|---|---|
| YOLO BBox Validity (`0 <= cx,cy,w,h <= 1`) | **{"PASS" if validation["yolo_invalid_boxes"] == 0 else "FAIL"}** | {validation["yolo_boxes_total"]} boxes checked, {validation["yolo_invalid_boxes"]} invalid |
| Train / Val / Test Split Isolation | **{"PASS" if validation["split_overlap_count"] == 0 else "FAIL"}** | {validation["split_overlap_count"]} overlapping scene IDs |
| A1 Manifest Strict Schema (`deny_unknown_fields`) | **{"PASS" if not validation["a1_extra_top_keys"] else "FAIL"}** | Only `references` and `queries` keys |
| A1 Query-to-Reference Coverage | **{"PASS" if validation["a1_orphan_queries"] == 0 else "FAIL"}** | {validation["a1_orphan_queries"]} orphan queries |
| A1 Zero Duplicate Decoded Crops (SHA-256 + 8% pad) | **{"PASS" if validation["a1_duplicate_pixel_hashes"] == 0 else "FAIL"}** | {validation["a1_duplicate_pixel_hashes"]} duplicate pixel hashes |

## 3. Reference Source Breakdown (Real vs Procedural Fallback)

| Source | Reference Images | Share |
|---|---|---|
{src_rows}

![Real vs Procedural Fallback Ratio]({charts_rel_prefix}/real_vs_fallback_ratio.png)

## 4. Class Balance & Scene Composition

Round-robin balanced SKU scheduling ensures uniform training coverage across all SKUs while injecting look-alike co-occurrence scenes (`lookalike_prob={meta["lookalike_prob"]}`) to harden the embedder and detector against visually similar Vietnamese brands (e.g., Coca-Cola vs Pepsi, Red Bull vs Number 1 vs Sting, C2 vs Không Độ, La Vie vs Aquafina, Hảo Hảo vs Omachi).

![Class Balance]({charts_rel_prefix}/class_balance.png)

![Items per Scene and Backgrounds]({charts_rel_prefix}/items_per_scene.png)

## 5. Bounding Box Geometry & Occlusion Statistics

- **Normalized BBox Area**: median `{np.median(areas):.4f}`, P10 `{np.percentile(areas, 10):.4f}`, P90 `{np.percentile(areas, 90):.4f}`
- **BBox Aspect Ratio (W/H)**: median `{np.median(aspects):.2f}`, P10 `{np.percentile(aspects, 10):.2f}`, P90 `{np.percentile(aspects, 90):.2f}`
- **Partial Occlusion**: `{100.0 * sum(1 for v in ious if v > 0) / max(1, len(ious)):.1f}%` of instances have partial overlap (capped at `max_iou={meta["max_iou"]}` so products remain recognizable).

![Bounding Box Distributions]({charts_rel_prefix}/bbox_distributions.png)

## 6. Vietnamese Tạp Hóa Camera & Lighting Domain Randomization

- **Scene Brightness (0–255 grayscale)**: mean `{np.mean(brightness):.1f}`, std `{np.std(brightness):.1f}`, range `[{min(brightness):.1f}, {max(brightness):.1f}]`
- **Scene Contrast (grayscale std)**: mean `{np.mean(contrast):.1f}`, range `[{min(contrast):.1f}, {max(contrast):.1f}]`

![Lighting and Occlusion Stats]({charts_rel_prefix}/lighting_brightness_stats.png)

## 7. Visual Contact Sheet (Sample Synthesized Checkout Scenes)

![Synthetic Checkout Scenes Grid]({charts_rel_prefix}/synthetic_scenes_grid.png)

## 8. Reproducing on Full 100-SKU Catalog

Once `ml/data/catalog_100_vn_skus.json` is merged from #482, regenerate the full 100-SKU dataset deterministically with:

```bash
ml/.venv/bin/python ml/scripts/collect_vn_references.py \\
  --catalog ml/data/catalog_100_vn_skus.json \\
  --output-dir ml/.cache/references \\
  --max-per-sku 4 --seed 42

ml/.venv/bin/python ml/scripts/synthesize_dataset.py \\
  --references-dir ml/.cache/references \\
  --output-dir ml/.cache/synthetic_dataset \\
  --num-scenes 2000 --seed 42

ml/.venv/bin/python ml/scripts/eda_dataset.py \\
  --dataset-dir ml/.cache/synthetic_dataset \\
  --references-dir ml/.cache/references
```
"""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(md, encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run EDA and validation on the synthetic VN dataset.")
    p.add_argument("--dataset-dir", type=Path, default=Path("ml/.cache/synthetic_dataset"))
    p.add_argument("--references-dir", type=Path, default=Path("ml/.cache/references"))
    p.add_argument("--charts-dir", type=Path, default=Path("ml/reports/charts/synthetic"))
    p.add_argument("--report-path", type=Path, default=Path("ml/reports/eda_synthetic.md"))
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    meta = json.loads((args.dataset_dir / "metadata.json").read_text(encoding="utf-8"))
    ref_index = json.loads((args.references_dir / "references_index.json").read_text(encoding="utf-8"))
    ref_skus = {s["id"]: s for s in ref_index.get("skus", [])}

    validation = validate_dataset(args.dataset_dir)
    if not validation["all_checks_passed"]:
        raise RuntimeError(f"Dataset validation failed: {validation}")

    args.charts_dir.mkdir(parents=True, exist_ok=True)
    scenes = meta["scenes"]
    plot_class_balance(scenes, ref_skus, args.charts_dir / "class_balance.png")
    plot_items_per_scene(scenes, args.charts_dir / "items_per_scene.png")
    plot_bbox_distributions(scenes, args.charts_dir / "bbox_distributions.png")
    plot_lighting_and_occlusion(scenes, args.charts_dir / "lighting_brightness_stats.png")
    plot_real_vs_fallback(ref_index.get("summary", {}), args.charts_dir / "real_vs_fallback_ratio.png")
    plot_contact_sheet(args.dataset_dir, scenes, args.charts_dir / "synthetic_scenes_grid.png", seed=args.seed)

    charts_rel = Path(args.charts_dir).relative_to(args.report_path.parent).as_posix()
    write_markdown_report(meta, ref_index, validation, args.report_path, charts_rel)

    print(
        f"[eda] Validation PASSED ({validation['yolo_boxes_total']} YOLO boxes, "
        f"{validation['a1_references']} A1 refs, {validation['a1_queries']} A1 queries) -> {args.report_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
