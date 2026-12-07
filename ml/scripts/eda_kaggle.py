#!/usr/bin/env python3
"""Comprehensive EDA and chart generator for the 100 VN SKU catalog and 5 Kaggle datasets.

Reads:
  - ml/data/catalog_100_vn_skus.json
  - ml/.cache/kaggle/* (downloaded via ml/scripts/fetch_kaggle_datasets.py)

Writes:
  - ml/reports/charts/kaggle/catalog_100_distribution.png
  - ml/reports/charts/kaggle/kaggle_datasets_overview.png
  - ml/reports/charts/kaggle/kaggle_resolutions_aspect.png
  - ml/reports/charts/kaggle/kaggle_class_distributions.png
  - ml/reports/charts/kaggle/kaggle_bbox_analysis.png
  - ml/reports/charts/kaggle/kaggle_samples_grid.png
  - ml/.cache/kaggle/eda_summary.json
"""

from __future__ import annotations

import json
import random
import xml.etree.ElementTree as ET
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
import yaml
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_PATH = REPO_ROOT / "ml" / "data" / "catalog_100_vn_skus.json"
CACHE_ROOT = REPO_ROOT / "ml" / ".cache" / "kaggle"
CHARTS_DIR = REPO_ROOT / "ml" / "reports" / "charts" / "kaggle"

sns.set_theme(style="whitegrid", context="notebook", palette="Set2")
plt.rcParams["figure.dpi"] = 150
plt.rcParams["savefig.bbox"] = "tight"
plt.rcParams["font.sans-serif"] = ["DejaVu Sans", "Arial", "sans-serif"]


def image_dims(paths: list[Path], max_sample: int | None = None) -> tuple[list[int], list[int], int]:
    """Return (widths, heights, corrupt_count) using fast PIL header reads."""
    rng = random.Random(42)
    sample = paths if (max_sample is None or len(paths) <= max_sample) else rng.sample(paths, max_sample)
    ws, hs = [], []
    corrupt = 0
    for p in sample:
        try:
            with Image.open(p) as im:
                w, h = im.size
                ws.append(w)
                hs.append(h)
        except Exception:
            corrupt += 1
    return ws, hs, corrupt


def summarize_array(vals: list[float]) -> dict[str, float]:
    if not vals:
        return {}
    arr = np.asarray(vals, dtype=float)
    return {
        "min": round(float(arr.min()), 4),
        "p25": round(float(np.percentile(arr, 25)), 4),
        "median": round(float(np.median(arr)), 4),
        "mean": round(float(arr.mean()), 4),
        "p75": round(float(np.percentile(arr, 75)), 4),
        "max": round(float(arr.max()), 4),
    }


def analyze_catalog() -> dict[str, Any]:
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    skus = data["skus"]
    cat_counts = Counter(s["category"] for s in skus)
    pkg_counts = Counter(s["packaging"] for s in skus)
    groups = Counter(s["lookalike_group"] for s in skus if s["lookalike_group"])
    prices = [s["typical_price_vnd"] for s in skus]

    # Plot 1: catalog_100_distribution.png
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    fig.suptitle("Canonical 100 Vietnamese Tạp Hóa SKUs Catalog — Structural EDA", fontsize=15, fontweight="bold", y=1.01)

    # (0, 0) Category breakdown
    cats = sorted(cat_counts.items(), key=lambda x: -x[1])
    cat_labels = [c[0].replace("_", "\n") for c in cats]
    cat_vals = [c[1] for c in cats]
    colors = sns.color_palette("Set2", len(cats))
    bars = axes[0, 0].barh(cat_labels[::-1], cat_vals[::-1], color=colors[::-1], edgecolor="#333", linewidth=0.6)
    axes[0, 0].set_title("SKU Count by Category (Total = 100)", fontweight="bold")
    axes[0, 0].set_xlabel("Number of SKUs")
    for b in bars:
        axes[0, 0].text(b.get_width() + 0.4, b.get_y() + b.get_height() / 2, f"{int(b.get_width())}", va="center", fontweight="bold")
    axes[0, 0].set_xlim(0, max(cat_vals) + 4)

    # (0, 1) Packaging breakdown
    pkgs = sorted(pkg_counts.items(), key=lambda x: -x[1])
    pkg_labels = [p[0] for p in pkgs]
    pkg_vals = [p[1] for p in pkgs]
    bars2 = axes[0, 1].bar(pkg_labels, pkg_vals, color=sns.color_palette("viridis", len(pkgs)), edgecolor="#333", linewidth=0.6)
    axes[0, 1].set_title("SKU Count by Packaging Form Factor", fontweight="bold")
    axes[0, 1].set_ylabel("Number of SKUs")
    axes[0, 1].tick_params(axis="x", rotation=30)
    for b in bars2:
        axes[0, 1].text(b.get_x() + b.get_width() / 2, b.get_height() + 0.5, f"{int(b.get_height())}", ha="center", fontweight="bold")
    axes[0, 1].set_ylim(0, max(pkg_vals) + 4)

    # (1, 0) Look-alike group size distribution
    grp_size_counts = Counter(groups.values())
    singleton_skus = sum(1 for s in skus if not s["lookalike_group"])
    labels_g = ["No group\n(Singleton)"] + [f"{k}-SKU\ngroup" for k in sorted(grp_size_counts)]
    vals_g = [singleton_skus] + [grp_size_counts[k] * k for k in sorted(grp_size_counts)]
    bars3 = axes[1, 0].bar(labels_g, vals_g, color=["#95a5a6", "#3498db", "#e67e22", "#e74c3c"][:len(labels_g)], edgecolor="#333", linewidth=0.6)
    axes[1, 0].set_title(f"Hard-Negative Look-Alike Coverage ({len(groups)} groups, {sum(groups.values())}/100 SKUs)", fontweight="bold")
    axes[1, 0].set_ylabel("Number of SKUs")
    for b in bars3:
        axes[1, 0].text(b.get_x() + b.get_width() / 2, b.get_height() + 0.8, f"{int(b.get_height())}", ha="center", fontweight="bold")
    axes[1, 0].set_ylim(0, max(vals_g) + 8)

    # (1, 1) Typical retail price distribution (VND)
    prices_k = [p / 1000.0 for p in prices]
    axes[1, 1].hist(prices_k, bins=16, color="#2ecc71", edgecolor="#333", alpha=0.85)
    axes[1, 1].axvline(np.median(prices_k), color="#c0392b", linestyle="--", linewidth=1.8, label=f"Median: {int(np.median(prices)):,} VND")
    axes[1, 1].set_title("Typical Tạp Hóa Retail Price Distribution (k VND)", fontweight="bold")
    axes[1, 1].set_xlabel("Price (thousands VND)")
    axes[1, 1].set_ylabel("Number of SKUs")
    axes[1, 1].legend()

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "catalog_100_distribution.png")
    plt.close(fig)

    return {
        "total_skus": len(skus),
        "categories": dict(cat_counts),
        "packaging": dict(pkg_counts),
        "lookalike_groups_count": len(groups),
        "skus_in_lookalike_groups": sum(groups.values()),
        "singleton_skus": singleton_skus,
        "price_vnd_stats": summarize_array(prices),
    }


def analyze_supermarket_shelves() -> dict[str, Any]:
    root = CACHE_ROOT / "supermarket-shelves-dataset" / "Supermarket shelves" / "Supermarket shelves"
    img_dir = root / "images"
    ann_dir = root / "annotations"
    imgs = sorted(img_dir.glob("*.jpg"))

    ws, hs, corrupt = image_dims(imgs)
    class_counts: Counter[str] = Counter()
    bboxes_per_img: list[int] = []
    product_bboxes_per_img: list[int] = []
    rel_areas: list[float] = []
    samples_for_grid: list[tuple[Path, list[tuple[float, float, float, float, str]]]] = []

    for img_p in imgs:
        ann_p = ann_dir / f"{img_p.name}.json"
        if not ann_p.exists():
            continue
        ann = json.loads(ann_p.read_text(encoding="utf-8"))
        im_w = ann["size"]["width"]
        im_h = ann["size"]["height"]
        objs = ann.get("objects", [])
        bboxes_per_img.append(len(objs))
        prod_cnt = 0
        boxes_draw = []
        for obj in objs:
            cls = obj.get("classTitle", "unknown")
            class_counts[cls] += 1
            pts = obj.get("points", {}).get("exterior", [])
            if len(pts) == 2:
                x1, y1 = pts[0]
                x2, y2 = pts[1]
                bw = abs(x2 - x1)
                bh = abs(y2 - y1)
                if im_w > 0 and im_h > 0:
                    rel_areas.append((bw * bh) / (im_w * im_h))
                if cls == "Product":
                    prod_cnt += 1
                boxes_draw.append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2), cls))
        product_bboxes_per_img.append(prod_cnt)
        if len(samples_for_grid) < 4:
            samples_for_grid.append((img_p, boxes_draw))

    return {
        "slug": "supermarket-shelves-dataset",
        "display_name": "Supermarket Shelves\n(Humans in the Loop)",
        "kaggle_ref": "humansintheloop/supermarket-shelves-dataset",
        "task_type": "Detection (Shelf)",
        "annotation_format": "Supervisely JSON (rectangles)",
        "disk_mb": round(sum(p.stat().st_size for p in (CACHE_ROOT / "supermarket-shelves-dataset").rglob("*") if p.is_file()) / 1e6, 1),
        "n_images": len(imgs),
        "corrupt_images": corrupt,
        "n_classes": len(class_counts),
        "class_counts": dict(class_counts),
        "total_bboxes": sum(bboxes_per_img),
        "widths": ws,
        "heights": hs,
        "aspect_ratios": [w / h for w, h in zip(ws, hs) if h > 0],
        "bboxes_per_img": bboxes_per_img,
        "product_bboxes_per_img": product_bboxes_per_img,
        "rel_areas": rel_areas,
        "samples": samples_for_grid,
    }


def analyze_grocery_shelves() -> dict[str, Any]:
    root = CACHE_ROOT / "grocery-shelves"
    img_dir = root / "img"
    imgs = sorted([p for p in img_dir.iterdir() if p.suffix.lower() in {".png", ".jpg", ".jpeg"}])
    ws, hs, corrupt = image_dims(imgs)

    tree = ET.parse(root / "annotations.xml")
    xml_root = tree.getroot()
    class_counts: Counter[str] = Counter()
    bboxes_per_img: list[int] = []
    rel_areas: list[float] = []
    boxes_by_name: dict[str, list[tuple[float, float, float, float, str]]] = {}

    for im_el in xml_root.findall("image"):
        im_name = Path(im_el.attrib["name"]).name
        im_w = float(im_el.attrib["width"])
        im_h = float(im_el.attrib["height"])
        cnt = 0
        draw_list = []
        for ch in im_el:
            lbl = ch.attrib.get("label", ch.tag)
            pts_str = ch.attrib.get("points", "")
            if not pts_str:
                continue
            coords = [tuple(map(float, pair.split(","))) for pair in pts_str.split(";") if "," in pair]
            if not coords:
                continue
            xs = [c[0] for c in coords]
            ys = [c[1] for c in coords]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            class_counts[lbl] += 1
            cnt += 1
            if im_w > 0 and im_h > 0:
                rel_areas.append(((x2 - x1) * (y2 - y1)) / (im_w * im_h))
            draw_list.append((x1, y1, x2, y2, lbl))
        bboxes_per_img.append(cnt)
        boxes_by_name[im_name] = draw_list

    samples_for_grid = []
    for p in imgs:
        if len(samples_for_grid) < 4:
            samples_for_grid.append((p, boxes_by_name.get(p.name, [])))

    return {
        "slug": "grocery-shelves",
        "display_name": "Grocery Shelves\n(unidpro)",
        "kaggle_ref": "unidpro/grocery-shelves",
        "task_type": "Detection / Polyline",
        "annotation_format": "CVAT XML polylines + PNG masks",
        "disk_mb": round(sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) / 1e6, 1),
        "n_images": len(imgs),
        "corrupt_images": corrupt,
        "n_classes": len(class_counts),
        "class_counts": dict(class_counts),
        "total_bboxes": sum(bboxes_per_img),
        "widths": ws,
        "heights": hs,
        "aspect_ratios": [w / h for w, h in zip(ws, hs) if h > 0],
        "bboxes_per_img": bboxes_per_img,
        "rel_areas": rel_areas,
        "samples": samples_for_grid,
    }


def analyze_retail_product_dataset() -> dict[str, Any]:
    root = CACHE_ROOT / "retail-product-dataset" / "dataset"
    imgs = sorted(root.rglob("*.jpg"))
    xmls = sorted(root.rglob("*.xml"))
    ws, hs, corrupt = image_dims(imgs)

    class_counts: Counter[str] = Counter()
    bboxes_per_img: list[int] = []
    rel_areas: list[float] = []
    split_counts: Counter[str] = Counter()
    samples_for_grid: list[tuple[Path, list[tuple[float, float, float, float, str]]]] = []

    # Map xml stem to image path
    img_by_rel = {}
    for p in imgs:
        split = p.parent.name
        split_counts[split] += 1
        img_by_rel[(split, p.stem)] = p

    seen_classes_grid: set[str] = set()
    for xp in xmls:
        split = xp.parent.name
        tree = ET.parse(xp)
        r = tree.getroot()
        sz = r.find("size")
        im_w = float(sz.findtext("width", "0")) if sz is not None else 0.0
        im_h = float(sz.findtext("height", "0")) if sz is not None else 0.0
        objs = r.findall("object")
        bboxes_per_img.append(len(objs))
        draw_list = []
        for obj in objs:
            name = (obj.findtext("name") or "unknown").strip()
            class_counts[name] += 1
            bb = obj.find("bndbox")
            if bb is not None:
                x1 = float(bb.findtext("xmin", "0"))
                y1 = float(bb.findtext("ymin", "0"))
                x2 = float(bb.findtext("xmax", "0"))
                y2 = float(bb.findtext("ymax", "0"))
                if im_w > 0 and im_h > 0:
                    rel_areas.append((max(0.0, x2 - x1) * max(0.0, y2 - y1)) / (im_w * im_h))
                draw_list.append((x1, y1, x2, y2, name))
        img_p = img_by_rel.get((split, xp.stem))
        if img_p and draw_list and len(samples_for_grid) < 4:
            first_cls = draw_list[0][4]
            if first_cls not in seen_classes_grid or xp.stem.startswith("mix"):
                seen_classes_grid.add(first_cls)
                samples_for_grid.append((img_p, draw_list))

    return {
        "slug": "retail-product-dataset",
        "display_name": "Retail Product (SEA)\n(hafizyusufheraldi)",
        "kaggle_ref": "hafizyusufheraldi/retail-product-dataset",
        "task_type": "Detection (VOC)",
        "annotation_format": "Pascal VOC XML",
        "disk_mb": round(sum(p.stat().st_size for p in (CACHE_ROOT / "retail-product-dataset").rglob("*") if p.is_file()) / 1e6, 1),
        "n_images": len(imgs),
        "splits": dict(split_counts),
        "corrupt_images": corrupt,
        "n_classes": len(class_counts),
        "class_counts": dict(class_counts),
        "total_bboxes": sum(bboxes_per_img),
        "widths": ws,
        "heights": hs,
        "aspect_ratios": [w / h for w, h in zip(ws, hs) if h > 0],
        "bboxes_per_img": bboxes_per_img,
        "rel_areas": rel_areas,
        "samples": samples_for_grid,
    }


def analyze_iranian_snack_yolo() -> dict[str, Any]:
    root = CACHE_ROOT / "iranian-snack-and-chips-detection-yolo" / "Iranian Snack and Chips Detection (YOLO Format)"
    data_yaml = yaml.safe_load((root / "data.yaml").read_text(encoding="utf-8"))
    names = data_yaml["names"]

    imgs: list[Path] = []
    split_counts: Counter[str] = Counter()
    class_counts: Counter[str] = Counter()
    bboxes_per_img: list[int] = []
    rel_areas: list[float] = []
    samples_for_grid: list[tuple[Path, list[tuple[float, float, float, float, str]]]] = []

    for split in ["train", "valid", "test"]:
        s_img_dir = root / split / "images"
        s_lbl_dir = root / split / "labels"
        if not s_img_dir.exists():
            continue
        s_imgs = sorted(s_img_dir.glob("*.jpg"))
        imgs.extend(s_imgs)
        split_counts[split] = len(s_imgs)
        for img_p in s_imgs:
            lbl_p = s_lbl_dir / f"{img_p.stem}.txt"
            cnt = 0
            norm_boxes = []
            if lbl_p.exists():
                for line in lbl_p.read_text(encoding="utf-8").splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 5:
                        cid = int(float(parts[0]))
                        xc, yc, bw, bh = map(float, parts[1:5])
                        cls_name = names[cid] if 0 <= cid < len(names) else str(cid)
                        class_counts[cls_name] += 1
                        rel_areas.append(bw * bh)
                        cnt += 1
                        norm_boxes.append((xc, yc, bw, bh, cls_name))
            bboxes_per_img.append(cnt)
            if split == "valid" and len(samples_for_grid) < 4 and cnt >= 2:
                with Image.open(img_p) as im:
                    iw, ih = im.size
                px_boxes = [
                    ((xc - bw / 2) * iw, (yc - bh / 2) * ih, (xc + bw / 2) * iw, (yc + bh / 2) * ih, cn)
                    for xc, yc, bw, bh, cn in norm_boxes
                ]
                samples_for_grid.append((img_p, px_boxes))

    ws, hs, corrupt = image_dims(imgs)
    return {
        "slug": "iranian-snack-and-chips-detection-yolo",
        "display_name": "Snack & Chips YOLO\n(halfbloodhamed)",
        "kaggle_ref": "halfbloodhamed/iranian-snack-and-chips-detection-yolo-format",
        "task_type": "Detection (YOLO)",
        "annotation_format": "YOLO TXT + data.yaml",
        "disk_mb": round(sum(p.stat().st_size for p in (CACHE_ROOT / "iranian-snack-and-chips-detection-yolo").rglob("*") if p.is_file()) / 1e6, 1),
        "n_images": len(imgs),
        "splits": dict(split_counts),
        "corrupt_images": corrupt,
        "n_classes": len(names),
        "class_counts": dict(class_counts),
        "total_bboxes": sum(bboxes_per_img),
        "widths": ws,
        "heights": hs,
        "aspect_ratios": [w / h for w, h in zip(ws, hs) if h > 0],
        "bboxes_per_img": bboxes_per_img,
        "rel_areas": rel_areas,
        "samples": samples_for_grid,
    }


def analyze_grocery_104() -> dict[str, Any]:
    root = CACHE_ROOT / "grocery-image-classification-104-classes" / "GroceryMerged"
    classes_df = pd.read_csv(root / "classes.csv")
    split_counts = {}
    imgs: list[Path] = []
    for split in ["train", "val", "test"]:
        sdir = root / split
        if sdir.exists():
            s_imgs = [p for p in sdir.rglob("*") if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]
            split_counts[split] = len(s_imgs)
            imgs.extend(s_imgs)

    # Sample 2,000 images for fast resolution/aspect EDA
    ws, hs, corrupt = image_dims(imgs, max_sample=2000)
    class_counts = dict(zip(classes_df["label"], classes_df["n_images"].astype(int)))
    source_counts = classes_df["source"].value_counts().to_dict()
    coarse_counts = classes_df["coarse"].value_counts().to_dict()

    # Pick 4 packaged/diverse samples for grid
    rng = random.Random(42)
    pkg_labels = classes_df[classes_df["coarse"].isin(["Packages", "freiburg"])]["label"].tolist()
    chosen_labels = rng.sample(pkg_labels, min(4, len(pkg_labels)))
    samples_for_grid = []
    for lbl in chosen_labels:
        cand = list((root / "train" / lbl).glob("*"))
        if cand:
            samples_for_grid.append((cand[0], [(0, 0, 0, 0, lbl)]))

    return {
        "slug": "grocery-image-classification-104-classes",
        "display_name": "Grocery 104 Classes\n(Klasson + Freiburg)",
        "kaggle_ref": "mdsifatullahsheikh/grocery-image-classification-104-classes",
        "task_type": "Classification",
        "annotation_format": "Folder-per-class + CSV",
        "disk_mb": round(sum(p.stat().st_size for p in (CACHE_ROOT / "grocery-image-classification-104-classes").rglob("*") if p.is_file()) / 1e6, 1),
        "n_images": len(imgs),
        "splits": split_counts,
        "corrupt_images_sampled": corrupt,
        "n_classes": len(classes_df),
        "class_counts": class_counts,
        "source_counts": source_counts,
        "coarse_counts": coarse_counts,
        "total_bboxes": 0,
        "widths": ws,
        "heights": hs,
        "aspect_ratios": [w / h for w, h in zip(ws, hs) if h > 0],
        "bboxes_per_img": [],
        "rel_areas": [],
        "samples": samples_for_grid,
    }


def plot_datasets_overview(datasets: list[dict[str, Any]]) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(16, 5.2))
    fig.suptitle("Downloaded Kaggle Retail & Grocery Datasets — Comparative Overview", fontsize=14, fontweight="bold", y=1.02)

    names = [d["display_name"] for d in datasets]
    colors = sns.color_palette("Set2", len(datasets))

    # 1. Image counts (log scale)
    n_imgs = [d["n_images"] for d in datasets]
    bars = axes[0].bar(names, n_imgs, color=colors, edgecolor="#333", linewidth=0.6)
    axes[0].set_yscale("log")
    axes[0].set_title("Total Images (Log Scale)", fontweight="bold")
    axes[0].set_ylabel("Images")
    axes[0].tick_params(axis="x", rotation=22, labelsize=8.5)
    for b, v in zip(bars, n_imgs):
        axes[0].text(b.get_x() + b.get_width() / 2, v * 1.18, f"{v:,}", ha="center", fontweight="bold", fontsize=9)
    axes[0].set_ylim(1, max(n_imgs) * 3.5)

    # 2. Class counts
    n_cls = [d["n_classes"] for d in datasets]
    bars2 = axes[1].bar(names, n_cls, color=colors, edgecolor="#333", linewidth=0.6)
    axes[1].set_title("Number of Annotated Classes", fontweight="bold")
    axes[1].set_ylabel("Classes")
    axes[1].tick_params(axis="x", rotation=22, labelsize=8.5)
    for b, v in zip(bars2, n_cls):
        axes[1].text(b.get_x() + b.get_width() / 2, v + 1.8, f"{v}", ha="center", fontweight="bold", fontsize=9)
    axes[1].set_ylim(0, max(n_cls) + 15)

    # 3. Total bounding boxes & disk size
    n_boxes = [d["total_bboxes"] for d in datasets]
    bars3 = axes[2].bar(names, n_boxes, color=colors, edgecolor="#333", linewidth=0.6)
    axes[2].set_title("Total Annotated Bounding Boxes / Polylines", fontweight="bold")
    axes[2].set_ylabel("Instances")
    axes[2].tick_params(axis="x", rotation=22, labelsize=8.5)
    for b, v in zip(bars3, n_boxes):
        lbl = f"{v:,}" if v > 0 else "N/A\n(Classif.)"
        axes[2].text(b.get_x() + b.get_width() / 2, v + max(n_boxes) * 0.025, lbl, ha="center", fontweight="bold", fontsize=8.5)
    axes[2].set_ylim(0, max(n_boxes) * 1.18)

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "kaggle_datasets_overview.png")
    plt.close(fig)


def plot_resolutions_and_aspect(datasets: list[dict[str, Any]]) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.8))
    fig.suptitle("Image Resolution & Aspect Ratio Distributions Across Kaggle Datasets", fontsize=14, fontweight="bold", y=1.02)

    palette = sns.color_palette("tab10", len(datasets))
    for d, col in zip(datasets, palette):
        ws = np.array(d["widths"])
        hs = np.array(d["heights"])
        if len(ws) > 400:
            idx = np.random.default_rng(42).choice(len(ws), 400, replace=False)
            ws, hs = ws[idx], hs[idx]
        axes[0].scatter(ws, hs, alpha=0.55, s=26, color=col, label=d["display_name"].replace("\n", " "), edgecolors="none")

    axes[0].set_xscale("log")
    axes[0].set_yscale("log")
    axes[0].set_title("Image Width vs. Height (Log-Log Scatter)", fontweight="bold")
    axes[0].set_xlabel("Width (px)")
    axes[0].set_ylabel("Height (px)")
    # Reference YOLO 640x640 line
    axes[0].axvline(640, color="#666", linestyle=":", linewidth=1.2, label="YOLO 640px")
    axes[0].axhline(640, color="#666", linestyle=":", linewidth=1.2)
    axes[0].legend(fontsize=8, loc="upper left", frameon=True)

    # Aspect ratio boxplot
    ar_data = [d["aspect_ratios"] for d in datasets]
    short_names = [d["display_name"] for d in datasets]
    bp = axes[1].boxplot(ar_data, tick_labels=short_names, patch_artist=True, showfliers=False)
    for patch, col in zip(bp["boxes"], palette):
        patch.set_facecolor(col)
        patch.set_alpha(0.75)
    axes[1].axhline(1.0, color="#c0392b", linestyle="--", linewidth=1.2, label="1:1 Square")
    axes[1].set_title("Aspect Ratio (Width / Height) Distribution (Outliers Hidden)", fontweight="bold")
    axes[1].set_ylabel("Aspect Ratio (W / H)")
    axes[1].tick_params(axis="x", rotation=22, labelsize=8.5)
    axes[1].legend()

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "kaggle_resolutions_aspect.png")
    plt.close(fig)


def plot_class_distributions(datasets: list[dict[str, Any]]) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(15, 11))
    fig.suptitle("Per-Dataset Class Distributions & Imbalance Analysis", fontsize=15, fontweight="bold", y=1.01)

    ds_map = {d["slug"]: d for d in datasets}

    # (0,0) Grocery 104: Top 15 & Bottom 5
    g104 = ds_map["grocery-image-classification-104-classes"]
    sorted_g104 = sorted(g104["class_counts"].items(), key=lambda x: -x[1])
    top15 = sorted_g104[:15]
    bot5 = sorted_g104[-5:]
    combined = top15 + [("... (84 classes) ...", 0)] + bot5
    labels = [x[0] for x in combined][::-1]
    vals = [x[1] for x in combined][::-1]
    cols = ["#e74c3c"] * 5 + ["#cccccc"] + ["#3498db"] * 15
    axes[0, 0].barh(labels, vals, color=cols, edgecolor="#333", linewidth=0.4)
    axes[0, 0].set_title(f"Grocery 104 Classes (Top 15 Blue vs Bottom 5 Red; Max/Min = {sorted_g104[0][1]/sorted_g104[-1][1]:.1f}x)", fontweight="bold", fontsize=10.5)
    axes[0, 0].set_xlabel("Image Count")
    axes[0, 0].tick_params(axis="y", labelsize=8)

    # (0,1) Iranian Snack YOLO: all 19 classes
    snk = ds_map["iranian-snack-and-chips-detection-yolo"]
    sorted_snk = sorted(snk["class_counts"].items(), key=lambda x: -x[1])
    axes[0, 1].barh([x[0] for x in sorted_snk][::-1], [x[1] for x in sorted_snk][::-1], color=sns.color_palette("mako", len(sorted_snk)), edgecolor="#333", linewidth=0.4)
    axes[0, 1].set_title(f"Iranian Snack & Chips YOLO (All {len(sorted_snk)} Classes; BBox Instances)", fontweight="bold", fontsize=10.5)
    axes[0, 1].set_xlabel("Bounding Box Instances")
    axes[0, 1].tick_params(axis="y", labelsize=8)

    # (1,0) Retail Product Dataset (SEA)
    sea = ds_map["retail-product-dataset"]
    sorted_sea = sorted(sea["class_counts"].items(), key=lambda x: -x[1])
    axes[1, 0].barh([x[0] for x in sorted_sea][::-1], [x[1] for x in sorted_sea][::-1], color=sns.color_palette("flare", len(sorted_sea)), edgecolor="#333", linewidth=0.5)
    axes[1, 0].set_title(f"Retail Product Dataset — SEA/Indonesian ({len(sorted_sea)} Classes)", fontweight="bold", fontsize=10.5)
    axes[1, 0].set_xlabel("Bounding Box Instances")
    for idx, (_, v) in enumerate(sorted_sea[::-1]):
        axes[1, 0].text(v + 2, idx, str(v), va="center", fontsize=8.5, fontweight="bold")

    # (1,1) Supermarket Shelves + Grocery Shelves class counts
    sup = ds_map["supermarket-shelves-dataset"]
    gs = ds_map["grocery-shelves"]
    comb_labels = [f"SupermarketShelves:\n{k}" for k in sup["class_counts"]] + [f"GroceryShelves:\n{k}" for k in gs["class_counts"]]
    comb_vals = list(sup["class_counts"].values()) + list(gs["class_counts"].values())
    bars = axes[1, 1].bar(comb_labels, comb_vals, color=["#2ecc71", "#f39c12", "#9b59b6"][:len(comb_labels)], edgecolor="#333", linewidth=0.6)
    axes[1, 1].set_title("Shelf Detection Datasets — Class Annotation Counts", fontweight="bold", fontsize=10.5)
    axes[1, 1].set_ylabel("Total Annotated Instances")
    for b, v in zip(bars, comb_vals):
        axes[1, 1].text(b.get_x() + b.get_width() / 2, v + max(comb_vals) * 0.02, f"{v:,}", ha="center", fontweight="bold")
    axes[1, 1].set_ylim(0, max(comb_vals) * 1.15)

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "kaggle_class_distributions.png")
    plt.close(fig)


def plot_bbox_analysis(datasets: list[dict[str, Any]]) -> None:
    det_ds = [d for d in datasets if d["total_bboxes"] > 0]
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.6))
    fig.suptitle("Detection Datasets — Object Density & Relative Bounding Box Area", fontsize=14, fontweight="bold", y=1.02)

    palette = sns.color_palette("Set2", len(det_ds))
    names = [d["display_name"] for d in det_ds]

    # 1. Boxes per image (boxplot, log y)
    bpi_data = [d["bboxes_per_img"] for d in det_ds]
    bp1 = axes[0].boxplot(bpi_data, tick_labels=names, patch_artist=True, showfliers=True)
    for patch, col in zip(bp1["boxes"], palette):
        patch.set_facecolor(col)
        patch.set_alpha(0.8)
    axes[0].set_yscale("log")
    axes[0].set_title("Bounding Boxes per Image (Log Scale)", fontweight="bold")
    axes[0].set_ylabel("Objects / Image")
    axes[0].tick_params(axis="x", rotation=18, labelsize=8.5)
    for i, vals in enumerate(bpi_data, 1):
        med = np.median(vals)
        axes[0].text(i, med * 1.12, f"med={med:.0f}", ha="center", fontsize=8.5, fontweight="bold", color="#222")

    # 2. Relative bbox area (% of image area, log y)
    area_data = [[a * 100.0 for a in d["rel_areas"] if a > 0] for d in det_ds]
    bp2 = axes[1].boxplot(area_data, tick_labels=names, patch_artist=True, showfliers=False)
    for patch, col in zip(bp2["boxes"], palette):
        patch.set_facecolor(col)
        patch.set_alpha(0.8)
    axes[1].set_yscale("log")
    axes[1].set_title("Relative BBox Area (% of Image Area, Log Scale)", fontweight="bold")
    axes[1].set_ylabel("BBox Area (% of Image)")
    axes[1].tick_params(axis="x", rotation=18, labelsize=8.5)
    for i, vals in enumerate(area_data, 1):
        med = np.median(vals)
        axes[1].text(i, med * 1.25, f"med={med:.2f}%", ha="center", fontsize=8.5, fontweight="bold", color="#222")

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "kaggle_bbox_analysis.png")
    plt.close(fig)


def plot_samples_grid(datasets: list[dict[str, Any]]) -> None:
    rows = len(datasets)
    cols = 4
    fig, axes = plt.subplots(rows, cols, figsize=(16, 3.6 * rows))
    fig.suptitle("Visual Sample Grid — 4 Real Samples per Kaggle Dataset (with Ground-Truth Boxes)", fontsize=15, fontweight="bold", y=1.005)

    for r_idx, d in enumerate(datasets):
        samples = d["samples"]
        for c_idx in range(cols):
            ax = axes[r_idx, c_idx]
            if c_idx >= len(samples):
                ax.axis("off")
                continue
            img_p, boxes = samples[c_idx]
            with Image.open(img_p) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                orig_w, orig_h = im.size
                # Resize thumbnail for crisp, lightweight PNG output
                max_side = 480
                scale = min(1.0, max_side / max(orig_w, orig_h))
                if scale < 1.0:
                    im = im.resize((int(orig_w * scale), int(orig_h * scale)), Image.Resampling.LANCZOS)
                ax.imshow(im)

            if d["total_bboxes"] > 0:
                lw = 0.55 if len(boxes) > 50 else 1.2
                for (x1, y1, x2, y2, lbl) in boxes:
                    col = "#2ecc71" if lbl in ("Product", "Box") else ("#f39c12" if lbl == "Price" else "#e74c3c")
                    rect = patches.Rectangle(
                        (x1 * scale, y1 * scale),
                        (x2 - x1) * scale,
                        (y2 - y1) * scale,
                        linewidth=lw,
                        edgecolor=col,
                        facecolor="none",
                    )
                    ax.add_patch(rect)
                subtitle = f"{orig_w}×{orig_h} | {len(boxes)} boxes"
            else:
                cls_lbl = boxes[0][4] if boxes else img_p.parent.name
                subtitle = f"{cls_lbl[:28]} ({orig_w}×{orig_h})"

            ax.set_title(subtitle, fontsize=8.5)
            ax.set_xticks([])
            ax.set_yticks([])
            if c_idx == 0:
                ax.set_ylabel(d["display_name"], fontsize=9.5, fontweight="bold")

    plt.tight_layout()
    plt.savefig(CHARTS_DIR / "kaggle_samples_grid.png", dpi=130)
    plt.close(fig)


def main() -> None:
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    print("1/6 Analyzing 100-SKU VN catalog...")
    catalog_summary = analyze_catalog()

    print("2/6 Analyzing 5 downloaded Kaggle datasets...")
    ds_list = [
        analyze_supermarket_shelves(),
        analyze_grocery_shelves(),
        analyze_retail_product_dataset(),
        analyze_iranian_snack_yolo(),
        analyze_grocery_104(),
    ]

    print("3/6 Plotting datasets overview...")
    plot_datasets_overview(ds_list)

    print("4/6 Plotting resolutions & aspect ratios...")
    plot_resolutions_and_aspect(ds_list)

    print("5/6 Plotting class distributions & bbox analysis...")
    plot_class_distributions(ds_list)
    plot_bbox_analysis(ds_list)

    print("6/6 Plotting visual sample grid...")
    plot_samples_grid(ds_list)

    # Save clean summary JSON (strip raw lists/paths for readability)
    clean_datasets = []
    for d in ds_list:
        entry = {
            "slug": d["slug"],
            "kaggle_ref": d["kaggle_ref"],
            "task_type": d["task_type"],
            "annotation_format": d["annotation_format"],
            "disk_mb": d["disk_mb"],
            "n_images": d["n_images"],
            "splits": d.get("splits", {}),
            "n_classes": d["n_classes"],
            "total_bboxes": d["total_bboxes"],
            "width_stats": summarize_array(d["widths"]),
            "height_stats": summarize_array(d["heights"]),
            "aspect_ratio_stats": summarize_array(d["aspect_ratios"]),
            "bboxes_per_img_stats": summarize_array(d["bboxes_per_img"]),
            "rel_area_pct_stats": summarize_array([a * 100.0 for a in d["rel_areas"]]),
            "top_classes": sorted(d["class_counts"].items(), key=lambda x: -x[1])[:20],
        }
        if "product_bboxes_per_img" in d:
            entry["product_bboxes_per_img_stats"] = summarize_array(d["product_bboxes_per_img"])
        if "source_counts" in d:
            entry["source_counts"] = d["source_counts"]
            entry["coarse_counts"] = d["coarse_counts"]
        clean_datasets.append(entry)

    summary = {"catalog": catalog_summary, "kaggle_datasets": clean_datasets}
    out_json = CACHE_ROOT / "eda_summary.json"
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nEDA complete! Summary written to {out_json}")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
