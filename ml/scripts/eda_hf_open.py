#!/usr/bin/env python3
"""Exploratory Data Analysis & visualization generator for HuggingFace + open retail datasets.

Reads cached datasets from `ml/.cache/hf_open/`, computes exact metrics, saves
`ml/.cache/hf_open/eda_summary.json`, and generates publication-grade PNG charts
in `ml/reports/charts/hf_open/`.
"""

from __future__ import annotations

import csv
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = REPO_ROOT / "ml" / ".cache" / "hf_open"
CHARTS_DIR = REPO_ROOT / "ml" / "reports" / "charts" / "hf_open"

sns.set_theme(style="whitegrid", context="notebook", font_scale=1.05)
PALETTE = {
    "sku110k": "#2563EB",
    "rpc": "#EA580C",
    "norwegian_grocery": "#059669",
    "grocery_store": "#7C3AED",
    "openfoodfacts_vn": "#DC2626",
}


def gini_coefficient(counts: list[int]) -> float:
    arr = np.sort(np.asarray(counts, dtype=float))
    if arr.size == 0 or arr.sum() == 0:
        return 0.0
    n = arr.size
    idx = np.arange(1, n + 1)
    return float((2.0 * np.sum(idx * arr) / (n * np.sum(arr))) - (n + 1.0) / n)


def load_sku110k_stats() -> dict[str, Any]:
    d = CACHE_DIR / "sku110k"
    data = json.loads((d / "annotations.json").read_text())
    recs = data["records"]
    widths, heights, ars = [], [], []
    bbox_counts, rel_areas, bbox_ars = [], [], []
    for r in recs:
        w, h = r["width"], r["height"]
        widths.append(w)
        heights.append(h)
        ars.append(w / max(h, 1))
        bbox_counts.append(r["num_bboxes"])
        img_area = max(w * h, 1)
        for b in r["bboxes"]:
            if len(b) == 4 and b[2] > 0 and b[3] > 0:
                rel_areas.append((b[2] * b[3]) / img_area)
                bbox_ars.append(b[2] / b[3])
    return {
        "name": "SKU-110K (finedet/sku110k)",
        "short": "SKU-110K",
        "source": data["source"],
        "license": data["license"],
        "task": "Object Detection (1-class dense shelf)",
        "full_samples": data["total_full_dataset_images"],
        "eda_samples": len(recs),
        "num_classes": 1,
        "total_bboxes": int(sum(bbox_counts)),
        "widths": widths,
        "heights": heights,
        "aspect_ratios": ars,
        "bbox_counts": bbox_counts,
        "rel_areas": rel_areas,
        "bbox_ars": bbox_ars,
        "records": recs,
    }


def load_rpc_stats() -> dict[str, Any]:
    d = CACHE_DIR / "rpc"
    data = json.loads((d / "annotations.json").read_text())
    recs = data["records"]
    cat_map: dict[int, str] = {}
    cat_csv = d / "categories.csv"
    if cat_csv.exists():
        with cat_csv.open() as f:
            reader = csv.DictReader(f)
            for row in reader:
                cid = int(row.get("id") or row.get("category_id") or 0)
                cname = row.get("name") or row.get("category") or str(cid)
                cat_map[cid] = cname

    widths, heights, ars = [], [], []
    bbox_counts, rel_areas, bbox_ars = [], [], []
    class_counter: Counter[str] = Counter()
    for r in recs:
        w, h = r["width"], r["height"]
        widths.append(w)
        heights.append(h)
        ars.append(w / max(h, 1))
        bbox_counts.append(r["num_bboxes"])
        img_area = max(w * h, 1)
        for b in r["bboxes"]:
            if len(b) == 4 and b[2] > 0 and b[3] > 0:
                rel_areas.append((b[2] * b[3]) / img_area)
                bbox_ars.append(b[2] / b[3])
        for c in r["categories"]:
            class_counter[cat_map.get(c, f"cat_{c}")] += 1

    return {
        "name": "RPC (finedet/rpc)",
        "short": "RPC",
        "source": data["source"],
        "license": data["license"],
        "task": "Object Detection + Fine-Grained (Checkout)",
        "full_samples": data["total_full_dataset_images"],
        "eda_samples": len(recs),
        "num_classes": max(len(cat_map), len(class_counter), 200),
        "total_bboxes": int(sum(bbox_counts)),
        "widths": widths,
        "heights": heights,
        "aspect_ratios": ars,
        "bbox_counts": bbox_counts,
        "rel_areas": rel_areas,
        "bbox_ars": bbox_ars,
        "class_counter": class_counter,
        "records": recs,
    }


def load_norwegian_grocery_stats() -> dict[str, Any]:
    d = CACHE_DIR / "norwegian_grocery"
    ann = json.loads((d / "annotations.json").read_text())
    img_by_id = {im["id"]: im for im in ann["images"]}
    cat_by_id = {c["id"]: c["name"] for c in ann["categories"]}

    widths = [im["width"] for im in ann["images"]]
    heights = [im["height"] for im in ann["images"]]
    ars = [im["width"] / max(im["height"], 1) for im in ann["images"]]

    per_img_bboxes: dict[int, list[list[float]]] = {im["id"]: [] for im in ann["images"]}
    rel_areas, bbox_ars = [], []
    class_counter: Counter[str] = Counter()
    for a in ann["annotations"]:
        iid = a["image_id"]
        b = a["bbox"]
        per_img_bboxes.setdefault(iid, []).append(b)
        im = img_by_id.get(iid)
        if im and len(b) == 4 and b[2] > 0 and b[3] > 0:
            rel_areas.append((b[2] * b[3]) / max(im["width"] * im["height"], 1))
            bbox_ars.append(b[2] / b[3])
        class_counter[cat_by_id.get(a["category_id"], f"cat_{a['category_id']}")] += 1

    bbox_counts = [len(v) for v in per_img_bboxes.values()]
    return {
        "name": "Norwegian Grocery (NorgesGruppen)",
        "short": "Norwegian Grocery",
        "source": "https://huggingface.co/datasets/valiantlynxz/norwegian-grocery",
        "license": "CC-BY-NC-4.0",
        "task": "Shelf Detection + Multi-View Retrieval",
        "full_samples": len(ann["images"]),
        "eda_samples": len(ann["images"]),
        "num_classes": len(ann["categories"]),
        "total_bboxes": len(ann["annotations"]),
        "widths": widths,
        "heights": heights,
        "aspect_ratios": ars,
        "bbox_counts": bbox_counts,
        "rel_areas": rel_areas,
        "bbox_ars": bbox_ars,
        "class_counter": class_counter,
        "coco": ann,
        "per_img_bboxes": per_img_bboxes,
    }


def load_grocery_store_stats() -> dict[str, Any]:
    d = CACHE_DIR / "grocery_store" / "dataset"
    classes_df = pd.read_csv(d / "classes.csv")
    fine_by_id = dict(zip(classes_df["Class ID (int)"], classes_df["Class Name (str)"]))
    coarse_by_id = dict(zip(classes_df["Coarse Class ID (int)"], classes_df["Coarse Class Name (str)"]))

    split_counts: dict[str, int] = {}
    fine_counter: Counter[str] = Counter()
    coarse_counter: Counter[str] = Counter()
    img_paths: list[Path] = []
    for split in ("train", "val", "test"):
        txt = d / f"{split}.txt"
        if not txt.exists():
            continue
        lines = [ln.strip() for ln in txt.read_text().splitlines() if ln.strip()]
        split_counts[split] = len(lines)
        for ln in lines:
            parts = [p.strip() for p in ln.split(",")]
            if len(parts) >= 3:
                rel_p, fine_id, coarse_id = parts[0], int(parts[1]), int(parts[2])
                fine_counter[fine_by_id.get(fine_id, str(fine_id))] += 1
                coarse_counter[coarse_by_id.get(coarse_id, str(coarse_id))] += 1
                img_paths.append(d / rel_p)

    # Sample up to 600 images evenly to measure exact image resolutions fast
    step = max(1, len(img_paths) // 600)
    widths, heights, ars = [], [], []
    for p in img_paths[::step]:
        if p.exists():
            try:
                with Image.open(p) as im:
                    w, h = im.size
                widths.append(w)
                heights.append(h)
                ars.append(w / max(h, 1))
            except Exception:
                pass

    return {
        "name": "GroceryStoreDataset (GitHub)",
        "short": "GroceryStore",
        "source": "https://github.com/marcusklasson/GroceryStoreDataset",
        "license": "MIT",
        "task": "Classification + Iconic-to-Natural Retrieval",
        "full_samples": int(sum(split_counts.values())),
        "eda_samples": int(sum(split_counts.values())),
        "split_counts": split_counts,
        "num_classes": int(len(classes_df)),
        "num_coarse_classes": int(classes_df["Coarse Class ID (int)"].nunique()),
        "total_bboxes": 0,
        "widths": widths,
        "heights": heights,
        "aspect_ratios": ars,
        "fine_counter": fine_counter,
        "coarse_counter": coarse_counter,
        "classes_df": classes_df,
    }


def load_openfoodfacts_vn_stats() -> dict[str, Any]:
    d = CACHE_DIR / "openfoodfacts_vn"
    data = json.loads((d / "vn_products.json").read_text())
    prods = data["products"]
    dl_imgs = data.get("downloaded_images", [])

    has_front_img = sum(1 for p in prods if p.get("image_front_url"))
    has_any_img = sum(1 for p in prods if p.get("image_front_url") or p.get("image_url"))
    has_gs1_893 = sum(1 for p in prods if str(p.get("code", "")).startswith("893"))
    has_brand = sum(1 for p in prods if (p.get("brands") or "").strip())
    has_cats = sum(1 for p in prods if p.get("categories_tags"))

    # Map OFF categories into tạp hóa macro buckets
    macro_buckets: Counter[str] = Counter()
    raw_cat_counter: Counter[str] = Counter()
    for p in prods:
        tags = [t.lower() for t in (p.get("categories_tags") or [])]
        for t in tags:
            if t.startswith("en:"):
                raw_cat_counter[t[3:]] += 1
        joined = " ".join(tags)
        matched = False
        for bucket, kws in (
            ("Beverages & Drinks", ("beverage", "drink", "soda", "water", "juice", "tea", "coffee", "beer", "energy-drink")),
            ("Snacks & Biscuits", ("snack", "biscuit", "cookie", "cracker", "chip", "candy", "chocolate", "confection", "wafer")),
            ("Instant Noodles & Pasta", ("noodle", "ramen", "pasta", "vermicelli", "pho", "mi-goi")),
            ("Sauces & Condiments", ("sauce", "condiment", "seasoning", "fish-sauce", "soy-sauce", "chili", "spices", "oil")),
            ("Dairy & Milk", ("dair", "milk", "yogurt", "yoghurt", "cheese", "condensed-milk")),
            ("Canned & Packaged Food", ("canned", "meal", "rice", "cereal", "porridge", "meat", "seafood")),
        ):
            if any(kw in joined for kw in kws):
                macro_buckets[bucket] += 1
                matched = True
                break
        if not matched:
            macro_buckets["Other / Uncategorized"] += 1

    widths = [im["width"] for im in dl_imgs]
    heights = [im["height"] for im in dl_imgs]
    ars = [im["width"] / max(im["height"], 1) for im in dl_imgs]

    return {
        "name": "OpenFoodFacts Vietnam API",
        "short": "OpenFoodFacts VN",
        "source": data["source"],
        "license": data["license"],
        "task": "Product Catalog / Reference Seeding",
        "full_samples": data["total_vn_tagged_count"],
        "eda_samples": len(prods),
        "num_classes": len(prods),
        "total_bboxes": 0,
        "has_front_img": has_front_img,
        "has_any_img": has_any_img,
        "has_gs1_893": has_gs1_893,
        "has_brand": has_brand,
        "has_cats": has_cats,
        "macro_buckets": macro_buckets,
        "raw_cat_counter": raw_cat_counter,
        "brand_coverage": data.get("vn_brand_coverage", []),
        "downloaded_images": dl_imgs,
        "widths": widths,
        "heights": heights,
        "aspect_ratios": ars,
    }


def plot_cross_dataset_overview(stats: dict[str, dict[str, Any]]) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(16, 5.2), dpi=180)
    keys = ["sku110k", "rpc", "norwegian_grocery", "grocery_store", "openfoodfacts_vn"]
    labels = [stats[k]["short"] for k in keys]
    colors = [PALETTE[k] for k in keys]

    # Panel 1: Full dataset size vs EDA sample size (log scale)
    ax = axes[0]
    x = np.arange(len(keys))
    w = 0.38
    full_vals = [stats[k]["full_samples"] for k in keys]
    eda_vals = [stats[k]["eda_samples"] for k in keys]
    b1 = ax.bar(x - w / 2, full_vals, w, label="Full Dataset", color=colors, alpha=0.9)
    b2 = ax.bar(x + w / 2, eda_vals, w, label="Inspected in EDA", color=colors, alpha=0.45, hatch="//", edgecolor="#222")
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=22, ha="right")
    ax.set_ylabel("Images / Products (log scale)")
    ax.set_title("Dataset Scale vs. Inspected Sample")
    ax.legend(frameon=True, fontsize=9)
    for bar in b1:
        v = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, v * 1.12, f"{int(v):,}", ha="center", va="bottom", fontsize=8, fontweight="bold")

    # Panel 2: Fine-grained class / SKU count
    ax = axes[1]
    cls_vals = [stats[k]["num_classes"] for k in keys]
    bars = ax.bar(x, cls_vals, color=colors, alpha=0.9)
    ax.set_yscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=22, ha="right")
    ax.set_ylabel("Classes / Unique SKUs (log scale)")
    ax.set_title("Class Granularity")
    for bar in bars:
        v = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, v * 1.15, f"{int(v):,}", ha="center", va="bottom", fontsize=8.5, fontweight="bold")

    # Panel 3: Mean & Median Bboxes/Image (Detection datasets only)
    ax = axes[2]
    det_keys = ["sku110k", "norwegian_grocery", "rpc"]
    det_labels = [stats[k]["short"] for k in det_keys]
    det_colors = [PALETTE[k] for k in det_keys]
    means = [float(np.mean(stats[k]["bbox_counts"])) for k in det_keys]
    medians = [float(np.median(stats[k]["bbox_counts"])) for k in det_keys]
    xd = np.arange(len(det_keys))
    bm = ax.bar(xd - 0.18, means, 0.34, label="Mean bboxes/img", color=det_colors, alpha=0.9)
    bd = ax.bar(xd + 0.18, medians, 0.34, label="Median bboxes/img", color=det_colors, alpha=0.45, edgecolor="#222")
    ax.set_xticks(xd)
    ax.set_xticklabels(det_labels, rotation=15, ha="right")
    ax.set_ylabel("Objects per Image")
    ax.set_title("Detection Object Density")
    ax.legend(frameon=True, fontsize=9)
    for bar in list(bm) + list(bd):
        v = bar.get_height()
        ax.text(bar.get_x() + bar.get_width() / 2, v + 2.5, f"{v:.1f}", ha="center", va="bottom", fontsize=8.5, fontweight="bold")

    fig.suptitle("Cross-Dataset Comparison: HuggingFace & Open Retail Datasets", fontsize=13.5, fontweight="bold", y=1.01)
    fig.tight_layout()
    fig.savefig(CHARTS_DIR / "cross_dataset_overview.png", bbox_inches="tight")
    plt.close(fig)


def plot_detection_bbox_analysis(stats: dict[str, dict[str, Any]]) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.8), dpi=180)
    det_keys = ["sku110k", "norwegian_grocery", "rpc"]

    # Panel 1: Bbox count per image
    ax = axes[0]
    for k in det_keys:
        vals = stats[k]["bbox_counts"]
        sns.kdeplot(vals, ax=ax, label=f"{stats[k]['short']} (med={np.median(vals):.0f})", color=PALETTE[k], fill=True, alpha=0.22, linewidth=2)
    ax.set_xlabel("Bounding Boxes per Image")
    ax.set_ylabel("Density")
    ax.set_title("Objects per Image Distribution")
    ax.set_xlim(0, min(350, max(stats["sku110k"]["bbox_counts"]) + 10))
    ax.legend(fontsize=8.5)

    # Panel 2: Relative bbox area (% of image, log10)
    ax = axes[1]
    for k in det_keys:
        ra = np.asarray(stats[k]["rel_areas"]) * 100.0
        ra = ra[(ra > 1e-4) & (ra <= 100.0)]
        sns.kdeplot(np.log10(ra), ax=ax, label=f"{stats[k]['short']} (med={np.median(ra):.2f}%)", color=PALETTE[k], fill=True, alpha=0.22, linewidth=2)
    ax.set_xlabel("log10(Relative Bbox Area % of Image)")
    ax.set_ylabel("Density")
    ax.set_title("Relative Object Size Distribution")
    ax.set_xticks([-2, -1, 0, 1, 2])
    ax.set_xticklabels(["0.01%", "0.1%", "1%", "10%", "100%"])
    ax.legend(fontsize=8.5)

    # Panel 3: Bbox aspect ratio (w/h)
    ax = axes[2]
    for k in det_keys:
        ar = np.asarray(stats[k]["bbox_ars"])
        ar = ar[(ar > 0.1) & (ar < 4.0)]
        sns.kdeplot(ar, ax=ax, label=f"{stats[k]['short']} (med={np.median(ar):.2f})", color=PALETTE[k], fill=True, alpha=0.22, linewidth=2)
    ax.axvline(1.0, color="#64748B", linestyle="--", linewidth=1.2, label="Square (1:1)")
    ax.set_xlabel("Bbox Aspect Ratio (Width / Height)")
    ax.set_ylabel("Density")
    ax.set_title("Bounding Box Shape Profile")
    ax.set_xlim(0, 3.0)
    ax.legend(fontsize=8.5)

    fig.suptitle("Object Detection Geometry: Dense Shelf (SKU-110K / NorgesGruppen) vs. Checkout Counter (RPC)", fontsize=13, fontweight="bold", y=1.02)
    fig.tight_layout()
    fig.savefig(CHARTS_DIR / "detection_bbox_analysis.png", bbox_inches="tight")
    plt.close(fig)


def plot_resolution_aspect_ratio(stats: dict[str, dict[str, Any]]) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.0), dpi=180)
    keys = ["sku110k", "rpc", "norwegian_grocery", "grocery_store", "openfoodfacts_vn"]

    # Panel 1: Width vs Height scatter
    ax = axes[0]
    for k in keys:
        ws = np.asarray(stats[k]["widths"])
        hs = np.asarray(stats[k]["heights"])
        if len(ws) > 400:
            idx = np.linspace(0, len(ws) - 1, 400, dtype=int)
            ws, hs = ws[idx], hs[idx]
        ax.scatter(ws, hs, s=16, alpha=0.55, color=PALETTE[k], label=f"{stats[k]['short']} (med {int(np.median(stats[k]['widths']))}×{int(np.median(stats[k]['heights']))})")
    ax.plot([0, 4500], [0, 4500], "--", color="#94A3B8", linewidth=1, label="1:1 Diagonal")
    ax.set_xlabel("Image Width (px)")
    ax.set_ylabel("Image Height (px)")
    ax.set_title("Image Resolution Footprint")
    ax.legend(fontsize=8.2, loc="upper left", frameon=True)

    # Panel 2: Aspect ratio boxplot
    ax = axes[1]
    ar_data = [np.clip(stats[k]["aspect_ratios"], 0.2, 3.0) for k in keys]
    bp = ax.boxplot(ar_data, tick_labels=[stats[k]["short"] for k in keys], patch_artist=True, showfliers=False)
    for patch, k in zip(bp["boxes"], keys):
        patch.set_facecolor(PALETTE[k])
        patch.set_alpha(0.7)
    ax.axhline(1.0, color="#64748B", linestyle="--", linewidth=1.2)
    ax.set_ylabel("Image Aspect Ratio (W / H)")
    ax.set_title("Image Orientation (Portrait < 1.0 < Landscape)")
    plt.setp(ax.get_xticklabels(), rotation=20, ha="right")

    fig.suptitle("Resolution & Aspect Ratio Distributions Across Sources", fontsize=13, fontweight="bold", y=1.01)
    fig.tight_layout()
    fig.savefig(CHARTS_DIR / "resolution_aspect_ratio.png", bbox_inches="tight")
    plt.close(fig)


def plot_class_balance(stats: dict[str, dict[str, Any]]) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(15, 9.5), dpi=180)

    panels = [
        ("rpc", stats["rpc"]["class_counter"], "RPC (200 SKU Classes — Val Sample)", axes[0, 0]),
        ("norwegian_grocery", stats["norwegian_grocery"]["class_counter"], "Norwegian Grocery (356 SKU Classes — 22.7K Bboxes)", axes[0, 1]),
        ("grocery_store", stats["grocery_store"]["coarse_counter"], f"GroceryStoreDataset ({stats['grocery_store']['num_coarse_classes']} Coarse Classes — {stats['grocery_store']['full_samples']:,} Imgs)", axes[1, 0]),
        ("openfoodfacts_vn", stats["openfoodfacts_vn"]["macro_buckets"], "OpenFoodFacts VN (Tạp Hóa Category Buckets)", axes[1, 1]),
    ]

    for key, counter, title, ax in panels:
        top = counter.most_common(15)
        names = [n[:28] + ("…" if len(n) > 28 else "") for n, _ in top][::-1]
        vals = [v for _, v in top][::-1]
        gini = gini_coefficient(list(counter.values()))
        ax.barh(names, vals, color=PALETTE[key], alpha=0.85)
        ax.set_title(f"{title}\n(Gini = {gini:.2f}, max/min = {max(counter.values())}/{min(counter.values())})", fontsize=10.5, fontweight="bold")
        ax.set_xlabel("Instance Count")
        for i, v in enumerate(vals):
            ax.text(v + max(vals) * 0.015, i, f"{v:,}", va="center", fontsize=8)
        ax.set_xlim(0, max(vals) * 1.18)

    fig.suptitle("Class Balance & Long-Tail Imbalance Across Multi-Class Datasets", fontsize=13.5, fontweight="bold", y=1.01)
    fig.tight_layout()
    fig.savefig(CHARTS_DIR / "class_balance_distributions.png", bbox_inches="tight")
    plt.close(fig)


def plot_openfoodfacts_vn(stats: dict[str, dict[str, Any]]) -> None:
    off = stats["openfoodfacts_vn"]
    fig, axes = plt.subplots(1, 2, figsize=(15.5, 5.8), dpi=180)

    # Panel 1: Metadata & image completeness across Vietnam-tagged catalog
    ax = axes[0]
    n = max(off["eda_samples"], 1)
    metrics = [
        ("Any Product Image", off["has_any_img"] / n * 100),
        ("Front-of-Pack Image", off["has_front_img"] / n * 100),
        ("Brand Tagged", off["has_brand"] / n * 100),
        ("Category Tagged", off["has_cats"] / n * 100),
        ("VN GS1 Barcode (893*)", off["has_gs1_893"] / n * 100),
    ]
    labels = [m[0] for m in metrics][::-1]
    pcts = [m[1] for m in metrics][::-1]
    bars = ax.barh(labels, pcts, color="#DC2626", alpha=0.85)
    ax.set_xlim(0, 112)
    ax.set_xlabel("Coverage (% of Vietnam-tagged OFF catalog)")
    ax.set_title(f"OpenFoodFacts VN Catalog Completeness (n={off['eda_samples']:,})")
    for bar, p in zip(bars, pcts):
        ax.text(p + 1.5, bar.get_y() + bar.get_height() / 2, f"{p:.1f}%", va="center", fontsize=9, fontweight="bold")

    # Panel 2: Top 20 iconic Vietnamese tạp hóa brands probe
    ax = axes[1]
    bc = [b for b in off["brand_coverage"] if "error" not in b]
    bc.sort(key=lambda x: x["total_hits"], reverse=True)
    b_names = [b["brand_query"].title() for b in bc][::-1]
    b_hits = [b["total_hits"] for b in bc][::-1]
    b_vn = [b["top20_gs1_893_vn"] for b in bc][::-1]
    bars = ax.barh(b_names, b_hits, color="#F97316", alpha=0.88)
    ax.set_xscale("log")
    ax.set_xlabel("Total OpenFoodFacts Hits (log scale)")
    ax.set_title("Iconic VN Tạp Hóa Brand Availability (annotated: GS1-893 in top 20)")
    for bar, h, vn893 in zip(bars, b_hits, b_vn):
        ax.text(max(h, 1) * 1.12, bar.get_y() + bar.get_height() / 2, f"{h:,} ({vn893}/20 VN)", va="center", fontsize=7.8)
    ax.set_xlim(1, max(b_hits + [10]) * 6)

    fig.suptitle("OpenFoodFacts Vietnam: Real SKU Reference Image Seeding Potential", fontsize=13.5, fontweight="bold", y=1.01)
    fig.tight_layout()
    fig.savefig(CHARTS_DIR / "openfoodfacts_vn_coverage.png", bbox_inches="tight")
    plt.close(fig)


def _draw_image_with_bboxes(ax: plt.Axes, img_path: Path, bboxes: list[list[float]], orig_w: int, orig_h: int, color: str, max_boxes: int = 80) -> None:
    im = ImageOps.exif_transpose(Image.open(img_path).convert("RGB"))
    w, h = im.size
    sx = w / max(orig_w, 1)
    sy = h / max(orig_h, 1)
    ax.imshow(im)
    for b in bboxes[:max_boxes]:
        if len(b) == 4:
            x, y, bw, bh = b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy
            rect = patches.Rectangle((x, y), bw, bh, linewidth=0.9, edgecolor=color, facecolor="none", alpha=0.85)
            ax.add_patch(rect)
    ax.axis("off")


def plot_samples_grid(stats: dict[str, dict[str, Any]]) -> None:
    fig, axes = plt.subplots(5, 4, figsize=(15, 16.5), dpi=115)

    # Row 0: SKU-110K with bboxes
    sku_recs = [r for r in stats["sku110k"]["records"] if r.get("sample_image")][:4]
    for col in range(4):
        ax = axes[0, col]
        if col < len(sku_recs):
            r = sku_recs[col]
            _draw_image_with_bboxes(ax, CACHE_DIR / "sku110k" / r["sample_image"], r["bboxes"], r["width"], r["height"], "#38BDF8", max_boxes=150)
            ax.set_title(f"SKU-110K: {r['num_bboxes']} boxes ({r['width']}×{r['height']})", fontsize=8.5)
        else:
            ax.axis("off")

    # Row 1: RPC with bboxes
    rpc_recs = [r for r in stats["rpc"]["records"] if r.get("sample_image")][:4]
    for col in range(4):
        ax = axes[1, col]
        if col < len(rpc_recs):
            r = rpc_recs[col]
            _draw_image_with_bboxes(ax, CACHE_DIR / "rpc" / r["sample_image"], r["bboxes"], r["width"], r["height"], "#FACC15", max_boxes=40)
            ax.set_title(f"RPC Checkout: {r['num_bboxes']} SKUs", fontsize=8.5)
        else:
            ax.axis("off")

    # Row 2: Norwegian Grocery (2 shelf + 2 ref)
    ng_dir = CACHE_DIR / "norwegian_grocery"
    shelf_imgs = sorted((ng_dir / "samples_shelf").glob("*.jpg"))[:2]
    ref_imgs = sorted((ng_dir / "samples_ref").glob("*.jpg"))[:2]
    coco = stats["norwegian_grocery"]["coco"]
    img_by_name = {Path(im["file_name"]).name: im for im in coco["images"]}
    per_img_bboxes = stats["norwegian_grocery"]["per_img_bboxes"]
    for col in range(2):
        ax = axes[2, col]
        if col < len(shelf_imgs):
            im_meta = img_by_name.get(shelf_imgs[col].name)
            if im_meta:
                bbs = per_img_bboxes.get(im_meta["id"], [])
                _draw_image_with_bboxes(ax, shelf_imgs[col], bbs, im_meta["width"], im_meta["height"], "#34D399", max_boxes=120)
                ax.set_title(f"NG Shelf: {len(bbs)} boxes", fontsize=8.5)
            else:
                ax.imshow(Image.open(shelf_imgs[col]).convert("RGB"))
                ax.axis("off")
        else:
            ax.axis("off")
    for col in range(2):
        ax = axes[2, col + 2]
        if col < len(ref_imgs):
            ax.imshow(Image.open(ref_imgs[col]).convert("RGB"))
            ax.set_title(f"NG Ref (front): {ref_imgs[col].stem[:14]}", fontsize=8.5)
        ax.axis("off")

    # Row 3: GroceryStoreDataset (2 natural + 2 iconic, preferring packaged milk/juice)
    gs_dir = CACHE_DIR / "grocery_store" / "dataset"
    pkg_natural = sorted((gs_dir / "train" / "Packages").rglob("*.jpg"))[:2]
    if len(pkg_natural) < 2:
        pkg_natural = sorted((gs_dir / "train").rglob("*.jpg"))[:2]
    pkg_iconic = sorted((gs_dir / "iconic-images-and-descriptions" / "Packages").rglob("*_Iconic.jpg"))[:2]
    if len(pkg_iconic) < 2:
        pkg_iconic = sorted((gs_dir / "iconic-images-and-descriptions").rglob("*_Iconic.jpg"))[:2]
    for col, p in enumerate(pkg_natural):
        ax = axes[3, col]
        ax.imshow(Image.open(p).convert("RGB"))
        ax.set_title(f"GroceryStore In-Store: {p.parent.name[:16]}", fontsize=8.5)
        ax.axis("off")
    for col, p in enumerate(pkg_iconic):
        ax = axes[3, col + 2]
        ax.imshow(Image.open(p).convert("RGB"))
        ax.set_title(f"GroceryStore Iconic: {p.parent.name[:16]}", fontsize=8.5)
        ax.axis("off")

    # Row 4: OpenFoodFacts VN (prefer GS1 893 with Vietnamese product names)
    off_dir = CACHE_DIR / "openfoodfacts_vn"
    dl = stats["openfoodfacts_vn"]["downloaded_images"]
    dl_sorted = sorted(dl, key=lambda x: (0 if (x["is_gs1_893"] and x["product_name"]) else 1))
    for col in range(4):
        ax = axes[4, col]
        if col < len(dl_sorted):
            item = dl_sorted[col]
            p = off_dir / item["file"]
            if p.exists():
                ax.imshow(Image.open(p).convert("RGB"))
                tag = "893-VN" if item["is_gs1_893"] else "VN-tag"
                nm = (item["product_name"] or item["brands"] or item["code"])[:22]
                ax.set_title(f"OFF [{tag}]: {nm}", fontsize=8.5)
        ax.axis("off")

    fig.suptitle("Visual Sample Contact Sheet Across 5 Real Retail & VN Product Sources", fontsize=14, fontweight="bold", y=0.995)
    fig.tight_layout(rect=[0, 0, 1, 0.988])
    fig.savefig(CHARTS_DIR / "hf_open_samples_grid.png", bbox_inches="tight")
    plt.close(fig)


def summarize_numeric(arr: list[float]) -> dict[str, float]:
    if not arr:
        return {}
    a = np.asarray(arr, dtype=float)
    return {
        "min": round(float(np.min(a)), 4),
        "p10": round(float(np.percentile(a, 10)), 4),
        "median": round(float(np.median(a)), 4),
        "mean": round(float(np.mean(a)), 4),
        "p90": round(float(np.percentile(a, 90)), 4),
        "max": round(float(np.max(a)), 4),
    }


def main() -> int:
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    stats = {
        "sku110k": load_sku110k_stats(),
        "rpc": load_rpc_stats(),
        "norwegian_grocery": load_norwegian_grocery_stats(),
        "grocery_store": load_grocery_store_stats(),
        "openfoodfacts_vn": load_openfoodfacts_vn_stats(),
    }

    print("[eda] Generating charts...")
    plot_cross_dataset_overview(stats)
    plot_detection_bbox_analysis(stats)
    plot_resolution_aspect_ratio(stats)
    plot_class_balance(stats)
    plot_openfoodfacts_vn(stats)
    plot_samples_grid(stats)

    # Export clean JSON summary for the report
    summary: dict[str, Any] = {}
    for k, s in stats.items():
        entry: dict[str, Any] = {
            "name": s["name"],
            "source": s["source"],
            "license": s["license"],
            "task": s["task"],
            "full_samples": s["full_samples"],
            "eda_samples": s["eda_samples"],
            "num_classes": s["num_classes"],
            "total_bboxes": s["total_bboxes"],
            "width_stats": summarize_numeric(s["widths"]),
            "height_stats": summarize_numeric(s["heights"]),
            "aspect_ratio_stats": summarize_numeric(s["aspect_ratios"]),
        }
        if s.get("bbox_counts"):
            entry["bbox_per_image"] = summarize_numeric(s["bbox_counts"])
            entry["rel_bbox_area_pct"] = summarize_numeric([x * 100.0 for x in s["rel_areas"]])
            entry["bbox_aspect_ratio"] = summarize_numeric(s["bbox_ars"])
        if "class_counter" in s:
            vals = list(s["class_counter"].values())
            entry["class_gini"] = round(gini_coefficient(vals), 4)
            entry["class_min_max"] = [min(vals), max(vals)]
            entry["top10_classes"] = s["class_counter"].most_common(10)
        if k == "grocery_store":
            entry["split_counts"] = s["split_counts"]
            entry["num_coarse_classes"] = s["num_coarse_classes"]
            entry["fine_gini"] = round(gini_coefficient(list(s["fine_counter"].values())), 4)
            entry["coarse_gini"] = round(gini_coefficient(list(s["coarse_counter"].values())), 4)
            entry["top10_coarse"] = s["coarse_counter"].most_common(10)
        if k == "openfoodfacts_vn":
            entry["has_front_img"] = s["has_front_img"]
            entry["has_any_img"] = s["has_any_img"]
            entry["has_gs1_893"] = s["has_gs1_893"]
            entry["has_brand"] = s["has_brand"]
            entry["has_cats"] = s["has_cats"]
            entry["downloaded_images_count"] = len(s["downloaded_images"])
            entry["macro_buckets"] = dict(s["macro_buckets"])
            entry["brand_coverage"] = s["brand_coverage"]
        summary[k] = entry

    out_json = CACHE_DIR / "eda_summary.json"
    out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"[eda] Saved summary to {out_json}")
    print(f"[eda] Generated charts in {CHARTS_DIR}:")
    for p in sorted(CHARTS_DIR.glob("*.png")):
        print(f"  - {p.name} ({p.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
