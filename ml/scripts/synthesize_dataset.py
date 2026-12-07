#!/usr/bin/env python3
"""Programmatic synthetic Vietnamese tap hoa checkout & shelf dataset generator.

Zero-cost programmatic compositing (no generative AI APIs). Takes product cutouts
and enrollment references from collect_vn_references.py and produces:
  1. YOLO Detection dataset: yolo/images/{train,val,test}, yolo/labels/{train,val,test},
     yolo/data.yaml, yolo/data_multiclass.yaml, yolo/data_class_agnostic.yaml
  2. A1 Few-Shot Retrieval dataset: a1/manifest.json (strictly compatible with
     apps/backend/scripts/embed-accuracy.sh and recognition-evidence.md)
  3. Rich generation telemetry: metadata.json for EDA.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
import shutil
import struct
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml
from PIL import Image, ImageDraw, ImageFilter

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

LIGHTING_PRESETS = [
    "warm_incandescent",
    "cool_fluorescent",
    "dim_evening",
    "bright_daylight",
    "neutral_indoor",
]

BG_TYPES = [
    "wood_counter",
    "tiled_shelf",
    "plastic_table",
    "cardboard_box",
    "cluttered_shelf",
]


def exact_pixel_sha256(img: Image.Image) -> str:
    """Match embed_accuracy.rs fingerprint: SHA256(width_le || height_le || raw_rgb)."""
    rgb = img.convert("RGB")
    h = hashlib.sha256()
    h.update(struct.pack("<II", rgb.width, rgb.height))
    h.update(rgb.tobytes())
    return h.hexdigest()


def crop_with_padding_rust_exact(img: Image.Image, bbox: list[float], pad_frac: float = 0.08) -> Image.Image:
    """Replicate crop::crop_with_padding from taphoa-recognition for duplicate verification."""
    x, y, w, h = bbox
    pad_x = w * pad_frac
    pad_y = h * pad_frac
    x0 = max(0, int(math.floor(x - pad_x)))
    y0 = max(0, int(math.floor(y - pad_y)))
    x1 = min(img.width, int(math.ceil(x + w + pad_x)))
    y1 = min(img.height, int(math.ceil(y + h + pad_y)))
    x1 = max(x0 + 1, x1)
    y1 = max(y0 + 1, y1)
    return img.crop((x0, y0, x1, y1)).convert("RGB")


def generate_background(
    bg_type: str,
    width: int,
    height: int,
    rng: np.random.Generator,
    real_bgs: list[Path],
) -> tuple[np.ndarray, str]:
    """Generate a realistic Vietnamese tap hoa counter/shelf RGB uint8 background."""
    if real_bgs and rng.random() < 0.5:
        bg_path = real_bgs[int(rng.integers(0, len(real_bgs)))]
        try:
            im = Image.open(bg_path).convert("RGB").resize((width, height), Image.Resampling.BILINEAR)
            return np.asarray(im, dtype=np.uint8), "real_bg"
        except Exception:
            pass

    if bg_type == "wood_counter":
        base = np.array([rng.integers(110, 165), rng.integers(75, 118), rng.integers(45, 80)], dtype=np.float32)
        img = np.ones((height, width, 3), dtype=np.float32) * base
        # Horizontal wood grain streaks
        y_freq = rng.uniform(0.04, 0.12)
        ys = np.arange(height, dtype=np.float32)[:, None]
        xs = np.arange(width, dtype=np.float32)[None, :]
        grain = np.sin(ys * y_freq + np.sin(xs * 0.01) * 3.0) * rng.uniform(8, 18)
        fine = rng.normal(0, 4.0, (height, width))
        img += (grain + fine)[:, :, None]
        # Plank seams
        for py in range(int(rng.integers(90, 160)), height, int(rng.integers(120, 200))):
            img[max(0, py - 1) : min(height, py + 2), :, :] *= 0.65
        arr = np.clip(img, 0, 255).astype(np.uint8)

    elif bg_type == "tiled_shelf":
        tile_sz = int(rng.integers(64, 115))
        base = np.array([rng.integers(180, 228), rng.integers(178, 225), rng.integers(168, 218)], dtype=np.float32)
        img = np.ones((height, width, 3), dtype=np.float32) * base
        for r in range(0, height, tile_sz):
            for c in range(0, width, tile_sz):
                jitter = rng.uniform(-14, 14, size=3)
                img[r : r + tile_sz, c : c + tile_sz] += jitter
        # Grout lines
        grout = rng.integers(95, 135)
        for r in range(0, height, tile_sz):
            img[r : min(height, r + 3), :] = grout
        for c in range(0, width, tile_sz):
            img[:, c : min(width, c + 3)] = grout
        img += rng.normal(0, 3.0, (height, width, 3))
        arr = np.clip(img, 0, 255).astype(np.uint8)

    elif bg_type == "plastic_table":
        # Classic Vietnamese blue/green/red plastic table or stainless steel counter
        palettes = [
            np.array([58, 112, 168], dtype=np.float32),
            np.array([52, 138, 108], dtype=np.float32),
            np.array([168, 174, 180], dtype=np.float32),
            np.array([185, 68, 62], dtype=np.float32),
        ]
        base = palettes[int(rng.integers(0, len(palettes)))] + rng.uniform(-15, 15, size=3)
        img = np.ones((height, width, 3), dtype=np.float32) * base
        # Soft overhead specular gradient
        yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
        cx, cy = rng.uniform(0.2, 0.8) * width, rng.uniform(0.2, 0.8) * height
        glow = np.exp(-(((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * (0.45 * width) ** 2))) * 28.0
        img += glow[:, :, None] + rng.normal(0, 3.5, (height, width, 3))
        arr = np.clip(img, 0, 255).astype(np.uint8)

    elif bg_type == "cardboard_box":
        base = np.array([rng.integers(145, 185), rng.integers(112, 148), rng.integers(74, 104)], dtype=np.float32)
        img = np.ones((height, width, 3), dtype=np.float32) * base
        xs = np.arange(width, dtype=np.float32)[None, :]
        ridges = np.sin(xs * rng.uniform(0.4, 0.9)) * 7.0
        img += ridges[:, :, None] + rng.normal(0, 5.0, (height, width, 3))
        # Packing tape strip across counter
        ty = int(rng.integers(height // 4, 3 * height // 4))
        img[ty : min(height, ty + 34), :, :] = img[ty : min(height, ty + 34), :, :] * 0.85 + 32.0
        arr = np.clip(img, 0, 255).astype(np.uint8)

    else:  # cluttered_shelf
        base = np.array([rng.integers(120, 175), rng.integers(115, 165), rng.integers(105, 155)], dtype=np.float32)
        img = np.ones((height, width, 3), dtype=np.float32) * base
        # Blurred colorful shelf blocks in background
        for _ in range(int(rng.integers(12, 26))):
            x0 = int(rng.integers(0, width - 30))
            y0 = int(rng.integers(0, height - 30))
            bw = int(rng.integers(30, 140))
            bh = int(rng.integers(30, 140))
            color = rng.integers(45, 225, size=3).astype(np.float32)
            img[y0 : min(height, y0 + bh), x0 : min(width, x0 + bw)] = color
        arr = cv2.GaussianBlur(np.clip(img, 0, 255).astype(np.uint8), (21, 21), 0)
        # Add shelf horizontal bar
        bar_y = int(rng.integers(height // 3, 2 * height // 3))
        arr[bar_y : min(height, bar_y + 12), :] = np.clip(arr[bar_y : min(height, bar_y + 12), :] * 0.5, 0, 255)

    # Add subtle non-product counter clutter (receipt slip / price sticker / edge)
    pil_bg = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(pil_bg)
    for _ in range(int(rng.integers(0, 3))):
        cx = int(rng.integers(20, width - 60))
        cy = int(rng.integers(20, height - 40))
        cw = int(rng.integers(28, 75))
        ch = int(rng.integers(18, 52))
        col = tuple(int(v) for v in rng.integers(205, 245, size=3))
        draw.rectangle([cx, cy, cx + cw, cy + ch], fill=col, outline=(160, 160, 160))
        for ly in range(cy + 5, cy + ch - 4, 6):
            draw.line([cx + 4, ly, cx + cw - 6, ly], fill=(120, 120, 125), width=1)
    return np.asarray(pil_bg, dtype=np.uint8), bg_type


def transform_cutout(
    cutout: Image.Image,
    target_h: int,
    rng: np.random.Generator,
) -> Image.Image:
    """Apply scale, rotation (-25..+25 deg), perspective warp, and mild color jitter."""
    scale = target_h / max(1, cutout.height)
    new_w = max(20, int(round(cutout.width * scale)))
    new_h = max(20, int(round(cutout.height * scale)))
    resized = cutout.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Rotation -25 to +25 degrees
    angle = float(rng.uniform(-25.0, 25.0))
    rotated = resized.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)

    # Perspective warp
    arr = np.asarray(rotated)
    h, w = arr.shape[:2]
    if min(h, w) >= 24 and rng.random() < 0.75:
        max_dx = w * 0.08
        max_dy = h * 0.08
        src = np.float32([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]])
        dst = np.float32(
            [
                [rng.uniform(0, max_dx), rng.uniform(0, max_dy)],
                [w - 1 - rng.uniform(0, max_dx), rng.uniform(0, max_dy)],
                [w - 1 - rng.uniform(0, max_dx), h - 1 - rng.uniform(0, max_dy)],
                [rng.uniform(0, max_dx), h - 1 - rng.uniform(0, max_dy)],
            ]
        )
        M = cv2.getPerspectiveTransform(src, dst)
        arr = cv2.warpPerspective(arr, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0, 0))

    # Mild per-item brightness/contrast variation
    alpha_ch = arr[:, :, 3]
    rgb = arr[:, :, :3].astype(np.float32)
    rgb = rgb * float(rng.uniform(0.88, 1.12)) + float(rng.uniform(-10, 10))
    arr = np.dstack([np.clip(rgb, 0, 255).astype(np.uint8), alpha_ch])

    # Tight crop to alpha > 16
    ys, xs = np.where(arr[:, :, 3] > 16)
    if len(xs) == 0 or len(ys) == 0:
        return rotated
    cropped = arr[int(ys.min()) : int(ys.max()) + 1, int(xs.min()) : int(xs.max()) + 1]
    return Image.fromarray(cropped, mode="RGBA")


def compute_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0, ix1 - ix0), max(0, iy1 - iy0)
    inter = iw * ih
    if inter == 0:
        return 0.0
    area_a = max(1, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(1, (bx1 - bx0) * (by1 - by0))
    return inter / float(area_a + area_b - inter)


def overlap_min_ratio(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0, ix1 - ix0), max(0, iy1 - iy0)
    inter = iw * ih
    if inter == 0:
        return 0.0
    min_area = max(1, min((ax1 - ax0) * (ay1 - ay0), (bx1 - bx0) * (by1 - by0)))
    return inter / float(min_area)


def would_exceed_cumulative_occlusion(
    cand: tuple[int, int, int, int],
    placed_boxes: list[tuple[int, int, int, int]],
    max_cum_ratio: float = 0.35,
) -> bool:
    """Ensure pasting `cand` on top of `placed_boxes` never hides > max_cum_ratio of any earlier box."""
    for i, prev in enumerate(placed_boxes):
        px0, py0, px1, py1 = prev
        p_area = max(1, (px1 - px0) * (py1 - py0))
        # Sum intersections from all boxes pasted AFTER prev, plus cand
        covered = 0
        for later in placed_boxes[i + 1 :] + [cand]:
            ix0, iy0 = max(px0, later[0]), max(py0, later[1])
            ix1, iy1 = min(px1, later[2]), min(py1, later[3])
            if ix1 > ix0 and iy1 > iy0:
                covered += (ix1 - ix0) * (iy1 - iy0)
        if (covered / float(p_area)) > max_cum_ratio:
            return True
    return False


def generate_hard_negative_background(
    width: int,
    height: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, str]:
    """Generate a pure-background / cluttered-counter hard-negative scene (0 products).

    Includes textured Vietnamese tap hoa counters plus realistic non-product distractors:
    white receipt slips, barcode tags, Vietnamese banknotes, price stickers, and empty basket edges.
    """
    bg_type = BG_TYPES[int(rng.integers(0, len(BG_TYPES)))]
    bg_np, bg_used = generate_background(bg_type, width, height, rng, [])
    pil_bg = Image.fromarray(bg_np, mode="RGB")
    draw = ImageDraw.Draw(pil_bg)

    # 1. White thermal receipt slips & barcode tags (top V1 open-set FP distractor!)
    for _ in range(int(rng.integers(1, 5))):
        rx = int(rng.integers(20, max(25, width - 150)))
        ry = int(rng.integers(20, max(25, height - 180)))
        rw = int(rng.integers(55, 135))
        rh = int(rng.integers(75, 195))
        paper_c = tuple(int(v) for v in rng.integers(222, 250, size=3))
        draw.rectangle([rx, ry, rx + rw, ry + rh], fill=paper_c, outline=(165, 165, 170), width=1)
        # Simulated receipt text lines
        for ly in range(ry + 10, ry + rh - 26, int(rng.integers(7, 11))):
            lw = int(rng.uniform(0.45, 0.88) * (rw - 12))
            draw.line([rx + 6, ly, rx + 6 + lw, ly], fill=(95, 95, 102), width=1)
        # Simulated barcode stripes at bottom of receipt
        bx = rx + 8
        while bx < rx + rw - 10:
            bw = int(rng.integers(1, 4))
            draw.rectangle([bx, ry + rh - 22, bx + bw, ry + rh - 6], fill=(35, 35, 40))
            bx += bw + int(rng.integers(2, 4))

    # 2. Price stickers & Vietnamese polymer banknotes (non-product rectangular clutter)
    banknote_palettes = [
        (172, 206, 224),  # 20k blue
        (216, 178, 196),  # 50k pink
        (178, 212, 166),  # 100k green
        (224, 186, 152),  # 200k terracotta
    ]
    for _ in range(int(rng.integers(0, 3))):
        nx = int(rng.integers(15, max(20, width - 170)))
        ny = int(rng.integers(15, max(20, height - 90)))
        nw = int(rng.integers(110, 165))
        nh = int(rng.integers(50, 74))
        bc = banknote_palettes[int(rng.integers(0, len(banknote_palettes)))]
        draw.rectangle([nx, ny, nx + nw, ny + nh], fill=bc, outline=(110, 115, 120), width=2)
        draw.ellipse([nx + nw // 3, ny + 8, nx + 2 * nw // 3, ny + nh - 8], outline=(90, 95, 100), width=1)

    # 3. Occasional empty basket rim or notebook edge
    if rng.random() < 0.45:
        bx0 = int(rng.integers(10, width // 4))
        by0 = int(rng.integers(10, height // 4))
        bx1 = int(rng.integers(3 * width // 4, width - 10))
        by1 = int(rng.integers(3 * height // 4, height - 10))
        rim_c = tuple(int(v) for v in rng.integers(45, 185, size=3))
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=22, outline=rim_c, width=int(rng.integers(8, 16)))

    lighting = LIGHTING_PRESETS[int(rng.integers(0, len(LIGHTING_PRESETS)))]
    final_rgb, _ = apply_camera_conditions(np.asarray(pil_bg, dtype=np.uint8), lighting, rng)
    return final_rgb, f"hard_neg_{bg_used}"


def apply_camera_conditions(
    rgb: np.ndarray,
    lighting: str,
    rng: np.random.Generator,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply Vietnamese tap hoa lighting casts, blur, sensor noise, and JPEG artifacts."""
    img = rgb.astype(np.float32)

    if lighting == "warm_incandescent":
        gains = np.array([rng.uniform(1.06, 1.18), rng.uniform(0.98, 1.04), rng.uniform(0.76, 0.90)], dtype=np.float32)
        img *= gains
        img *= float(rng.uniform(0.86, 1.02))
    elif lighting == "cool_fluorescent":
        gains = np.array([rng.uniform(0.88, 0.98), rng.uniform(1.00, 1.07), rng.uniform(1.04, 1.15)], dtype=np.float32)
        img *= gains
        img *= float(rng.uniform(0.95, 1.08))
    elif lighting == "dim_evening":
        gamma = float(rng.uniform(1.25, 1.65))
        img = np.power(np.clip(img / 255.0, 0.0, 1.0), gamma) * 255.0
        img *= float(rng.uniform(0.72, 0.92))
    elif lighting == "bright_daylight":
        img = img * float(rng.uniform(1.04, 1.16)) + float(rng.uniform(4, 14))
    else:
        img *= float(rng.uniform(0.94, 1.06))

    img = np.clip(img, 0, 255).astype(np.uint8)

    # Slight Gaussian or handheld motion blur
    blur_kind = "none"
    p_blur = rng.random()
    if p_blur < 0.25:
        k = int(rng.choice([3, 5]))
        img = cv2.GaussianBlur(img, (k, k), 0)
        blur_kind = f"gaussian_{k}"
    elif p_blur < 0.42:
        k = int(rng.choice([3, 5]))
        kernel = np.zeros((k, k), dtype=np.float32)
        if rng.random() < 0.5:
            kernel[k // 2, :] = 1.0 / k
        else:
            kernel[:, k // 2] = 1.0 / k
        img = cv2.filter2D(img, -1, kernel)
        blur_kind = f"motion_{k}"

    # Phone camera sensor noise
    noise_std = float(rng.uniform(1.5, 8.5))
    noisy = img.astype(np.float32) + rng.normal(0.0, noise_std, img.shape).astype(np.float32)
    img = np.clip(noisy, 0, 255).astype(np.uint8)

    # JPEG compression artifacts
    jpeg_q = int(rng.integers(60, 93))
    buf = io.BytesIO()
    Image.fromarray(img, mode="RGB").save(buf, format="JPEG", quality=jpeg_q)
    buf.seek(0)
    final_rgb = np.asarray(Image.open(buf).convert("RGB"), dtype=np.uint8)

    gray = cv2.cvtColor(final_rgb, cv2.COLOR_RGB2GRAY)
    stats = {
        "lighting": lighting,
        "blur": blur_kind,
        "noise_std": round(noise_std, 2),
        "jpeg_quality": jpeg_q,
        "mean_brightness": round(float(np.mean(gray)), 2),
        "contrast_std": round(float(np.std(gray)), 2),
    }
    return final_rgb, stats


def paste_with_shadow(
    canvas: Image.Image,
    cutout: Image.Image,
    x: int,
    y: int,
    rng: np.random.Generator,
) -> None:
    """Composite cutout onto canvas with a realistic soft drop shadow."""
    alpha = cutout.split()[3]
    shadow_opacity = float(rng.uniform(0.28, 0.52))
    shadow_alpha = alpha.point(lambda p: int(p * shadow_opacity)).filter(ImageFilter.GaussianBlur(radius=float(rng.uniform(4.0, 9.0))))
    shadow = Image.new("RGBA", cutout.size, (18, 16, 14, 0))
    shadow.putalpha(shadow_alpha)
    dx = int(rng.integers(4, 14))
    dy = int(rng.integers(5, 16))
    canvas.alpha_composite(shadow, dest=(x + dx, y + dy))
    canvas.alpha_composite(cutout, dest=(x, y))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Synthesize YOLO + A1 Vietnamese tap hoa dataset.")
    p.add_argument(
        "--references-dir",
        type=Path,
        default=Path("ml/.cache/references"),
        help="Directory produced by collect_vn_references.py containing references_index.json.",
    )
    p.add_argument(
        "--catalog",
        type=Path,
        default=Path("ml/data/catalog_100_vn_skus.json"),
        help="Optional catalog JSON path (used for metadata fallback).",
    )
    p.add_argument(
        "--output-dir",
        type=Path,
        default=Path("ml/.cache/synthetic_dataset"),
        help="Output root for yolo/, a1/, and metadata.json.",
    )
    p.add_argument("--bg-dir", type=Path, default=None, help="Optional folder of real counter/shelf backgrounds.")
    p.add_argument("--num-scenes", type=int, default=600, help="Total synthetic scenes to generate.")
    p.add_argument("--min-items", type=int, default=1, help="Minimum products per scene.")
    p.add_argument("--max-items", type=int, default=8, help="Maximum products per scene.")
    p.add_argument("--img-width", type=int, default=800, help="Synthetic scene width.")
    p.add_argument("--img-height", type=int, default=600, help="Synthetic scene height.")
    p.add_argument("--max-iou", type=float, default=0.30, help="Max pairwise bbox IoU allowed.")
    p.add_argument("--lookalike-prob", type=float, default=0.35, help="Probability of look-alike co-occurrence scene.")
    p.add_argument("--train-ratio", type=float, default=0.70, help="Train split ratio.")
    p.add_argument("--val-ratio", type=float, default=0.15, help="Val split ratio.")
    p.add_argument(
        "--class-agnostic",
        action="store_true",
        help="Write single-class (0: product) labels in yolo/labels instead of multiclass SKU IDs.",
    )
    p.add_argument("--seed", type=int, default=42, help="Deterministic random seed.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.time()

    index_path = args.references_dir / "references_index.json"
    if not index_path.exists():
        raise FileNotFoundError(
            f"Missing {index_path}. Run ml/scripts/collect_vn_references.py first."
        )
    ref_index = json.loads(index_path.read_text(encoding="utf-8"))
    skus_meta: list[dict[str, Any]] = ref_index["skus"]
    sku_ids = [s["id"] for s in skus_meta if s["total_count"] > 0]
    if not sku_ids:
        raise RuntimeError("No SKUs with collected references found in references_index.json")

    sku_to_idx = {sid: i for i, sid in enumerate(sku_ids)}
    sku_info_by_id = {s["id"]: s for s in skus_meta}

    # Group references by SKU
    refs_by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in ref_index["references"]:
        if rec["sku_id"] in sku_to_idx:
            refs_by_sku[rec["sku_id"]].append(rec)

    # Group SKUs by lookalike_group (only groups with >= 2 SKUs)
    lookalike_groups: dict[str, list[str]] = defaultdict(list)
    for sid in sku_ids:
        grp = sku_info_by_id[sid].get("lookalike_group") or ""
        if grp:
            lookalike_groups[grp].append(sid)
    valid_lookalike_groups = [g for g in lookalike_groups.values() if len(g) >= 2]

    # Preload cutouts in memory (small & fast)
    cutout_cache: dict[str, list[Image.Image]] = {}
    for sid in sku_ids:
        imgs: list[Image.Image] = []
        for rec in refs_by_sku[sid]:
            cut_p = args.references_dir / rec["cutout_path"]
            if cut_p.exists():
                imgs.append(Image.open(cut_p).convert("RGBA"))
        if imgs:
            cutout_cache[sid] = imgs

    real_bgs: list[Path] = []
    if args.bg_dir and args.bg_dir.exists():
        real_bgs = sorted(p for p in args.bg_dir.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS)

    # Prepare output directories
    out_dir = args.output_dir
    yolo_dir = out_dir / "yolo"
    a1_dir = out_dir / "a1"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    for split in ("train", "val", "test"):
        (yolo_dir / "images" / split).mkdir(parents=True, exist_ok=True)
        (yolo_dir / "labels" / split).mkdir(parents=True, exist_ok=True)
    (a1_dir / "enroll").mkdir(parents=True, exist_ok=True)
    (a1_dir / "checkout").mkdir(parents=True, exist_ok=True)

    # Deterministic split assignment
    rng = np.random.default_rng(args.seed)
    py_rng = random.Random(args.seed)

    n_total = args.num_scenes
    n_train = max(1, int(round(n_total * args.train_ratio)))
    n_val = max(1, int(round(n_total * args.val_ratio)))
    n_test = max(1, n_total - n_train - n_val)
    if n_train + n_val + n_test > n_total:
        n_train = max(1, n_total - n_val - n_test)

    splits_seq = (["train"] * n_train) + (["val"] * n_val) + (["test"] * n_test)
    # Round-robin SKU scheduling to guarantee balanced class representation across every split
    sku_queue: list[str] = []

    def next_balanced_sku() -> str:
        nonlocal sku_queue
        if not sku_queue:
            sku_queue = list(sku_ids)
            py_rng.shuffle(sku_queue)
        return sku_queue.pop()

    # Copy A1 enrollment references and track exact pixel SHA-256
    a1_references: list[dict[str, Any]] = []
    seen_a1_fingerprints: set[str] = set()
    for sid in sku_ids:
        sku_enroll_dir = a1_dir / "enroll" / sid
        sku_enroll_dir.mkdir(parents=True, exist_ok=True)
        for idx, rec in enumerate(refs_by_sku[sid]):
            src_raw = args.references_dir / rec["raw_path"]
            if not src_raw.exists():
                continue
            dst_raw = sku_enroll_dir / f"{idx:02d}.jpg"
            shutil.copy2(src_raw, dst_raw)
            fp = exact_pixel_sha256(Image.open(dst_raw))
            if fp in seen_a1_fingerprints:
                dst_raw.unlink(missing_ok=True)
                continue
            seen_a1_fingerprints.add(fp)
            a1_references.append(
                {
                    "product_id": sid,
                    "image": f"enroll/{sid}/{idx:02d}.jpg",
                }
            )

    # Generate synthetic scenes
    scenes_meta: list[dict[str, Any]] = []
    a1_queries: list[dict[str, Any]] = []
    test_skus_covered: set[str] = set()

    for scene_idx, split in enumerate(splits_seq):
        scene_id = f"{split}_{scene_idx:05d}"
        bg_choice = BG_TYPES[int(rng.integers(0, len(BG_TYPES)))]
        bg_rgb, bg_used = generate_background(bg_choice, args.img_width, args.img_height, rng, real_bgs)
        canvas = Image.fromarray(bg_rgb, mode="RGB").convert("RGBA")

        n_items = int(rng.integers(args.min_items, args.max_items + 1))
        is_lookalike_scene = bool(valid_lookalike_groups and n_items >= 2 and rng.random() < args.lookalike_prob)

        chosen_skus: list[str] = []
        if is_lookalike_scene:
            grp = valid_lookalike_groups[int(rng.integers(0, len(valid_lookalike_groups)))]
            k_grp = min(len(grp), max(2, min(n_items, int(rng.integers(2, 4)))))
            chosen_skus.extend(py_rng.sample(grp, k_grp))
        while len(chosen_skus) < n_items:
            # In test split, prioritize any SKU not yet covered in A1 queries
            if split == "test":
                missing = [s for s in sku_ids if s not in test_skus_covered]
                if missing:
                    chosen_skus.append(missing[0])
                    test_skus_covered.add(missing[0])
                    continue
            chosen_skus.append(next_balanced_sku())

        placed: list[dict[str, Any]] = []
        placed_boxes: list[tuple[int, int, int, int]] = []

        for item_order, sid in enumerate(chosen_skus):
            variants = cutout_cache.get(sid)
            if not variants:
                continue
            cut = variants[int(rng.integers(0, len(variants)))]

            # Multi-scale near / mid / far
            scale_tier = rng.choice(["far", "mid", "near"], p=[0.25, 0.50, 0.25])
            if scale_tier == "far":
                target_h = int(args.img_height * rng.uniform(0.16, 0.24))
            elif scale_tier == "mid":
                target_h = int(args.img_height * rng.uniform(0.24, 0.36))
            else:
                target_h = int(args.img_height * rng.uniform(0.36, 0.48))

            item_img = transform_cutout(cut, target_h=target_h, rng=rng)
            iw, ih = item_img.size
            if iw >= args.img_width - 16 or ih >= args.img_height - 16:
                ratio = min((args.img_width - 24) / max(1, iw), (args.img_height - 24) / max(1, ih))
                item_img = item_img.resize((max(16, int(iw * ratio)), max(16, int(ih * ratio))), Image.Resampling.LANCZOS)
                iw, ih = item_img.size

            # Find a valid placement respecting max_iou and lookalike side-by-side hint
            placed_ok = False
            best_xy: tuple[int, int] | None = None
            max_obs_iou = 0.0
            for attempt in range(40):
                if is_lookalike_scene and item_order == 1 and placed_boxes:
                    # Try placing side-by-side near the first look-alike item
                    px0, py0, px1, py1 = placed_boxes[0]
                    side = 1 if (attempt % 2 == 0) else -1
                    x = (px1 + int(rng.integers(-12, 24))) if side > 0 else (px0 - iw - int(rng.integers(-12, 24)))
                    y = py0 + int(rng.integers(-25, 25))
                    x = max(6, min(args.img_width - iw - 6, x))
                    y = max(6, min(args.img_height - ih - 6, y))
                else:
                    x = int(rng.integers(6, max(7, args.img_width - iw - 6)))
                    y = int(rng.integers(6, max(7, args.img_height - ih - 6)))

                cand_box = (x, y, x + iw, y + ih)
                ious = [compute_iou(cand_box, b) for b in placed_boxes]
                overlaps = [overlap_min_ratio(cand_box, b) for b in placed_boxes]
                if not ious or (max(ious) <= args.max_iou and max(overlaps) <= 0.45):
                    best_xy = (x, y)
                    max_obs_iou = max(ious) if ious else 0.0
                    placed_ok = True
                    break

            if not placed_ok or best_xy is None:
                continue

            px, py = best_xy
            paste_with_shadow(canvas, item_img, px, py, rng)
            x0, y0 = max(0, px), max(0, py)
            x1, y1 = min(args.img_width, px + iw), min(args.img_height, py + ih)
            bw, bh = x1 - x0, y1 - y0
            if bw < 8 or bh < 8:
                continue

            placed_boxes.append((x0, y0, x1, y1))
            placed.append(
                {
                    "sku_id": sid,
                    "class_idx": 0 if args.class_agnostic else sku_to_idx[sid],
                    "multiclass_idx": sku_to_idx[sid],
                    "bbox_xywh": [x0, y0, bw, bh],
                    "scale_tier": str(scale_tier),
                    "max_iou": round(float(max_obs_iou), 4),
                    "is_real_source": sku_info_by_id[sid]["real_count"] > 0,
                }
            )
            if split == "test":
                test_skus_covered.add(sid)

        if not placed:
            continue

        lighting = LIGHTING_PRESETS[int(rng.integers(0, len(LIGHTING_PRESETS)))]
        final_rgb, cam_stats = apply_camera_conditions(np.asarray(canvas.convert("RGB")), lighting, rng)

        img_rel = f"images/{split}/{scene_id}.jpg"
        lbl_rel = f"labels/{split}/{scene_id}.txt"
        img_out = yolo_dir / img_rel
        lbl_out = yolo_dir / lbl_rel
        Image.fromarray(final_rgb, mode="RGB").save(img_out, format="JPEG", quality=cam_stats["jpeg_quality"])

        # Write YOLO labels (normalized cx, cy, w, h strictly in [0, 1])
        yolo_lines: list[str] = []
        for item in placed:
            x0, y0, bw, bh = item["bbox_xywh"]
            cx = min(1.0, max(0.0, (x0 + bw / 2.0) / args.img_width))
            cy = min(1.0, max(0.0, (y0 + bh / 2.0) / args.img_height))
            nw = min(1.0, max(1e-6, bw / args.img_width))
            nh = min(1.0, max(1e-6, bh / args.img_height))
            yolo_lines.append(f"{item['class_idx']} {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")
        lbl_out.write_text("\n".join(yolo_lines) + "\n", encoding="utf-8")

        # Populate A1 held-out queries strictly from test split scenes
        if split == "test":
            checkout_dst = a1_dir / "checkout" / f"{scene_id}.jpg"
            shutil.copy2(img_out, checkout_dst)
            saved_test_im = Image.open(checkout_dst).convert("RGB")
            for item in placed:
                bbox_f = [float(v) for v in item["bbox_xywh"]]
                crop_im = crop_with_padding_rust_exact(saved_test_im, bbox_f, pad_frac=0.08)
                fp = exact_pixel_sha256(crop_im)
                if fp in seen_a1_fingerprints:
                    continue
                seen_a1_fingerprints.add(fp)
                a1_queries.append(
                    {
                        "product_id": item["sku_id"],
                        "image": f"checkout/{scene_id}.jpg",
                        "bbox": bbox_f,
                    }
                )

        scenes_meta.append(
            {
                "scene_id": scene_id,
                "split": split,
                "image_rel": img_rel,
                "label_rel": lbl_rel,
                "width": args.img_width,
                "height": args.img_height,
                "bg_type": bg_used,
                "is_lookalike_scene": is_lookalike_scene,
                "num_items": len(placed),
                **cam_stats,
                "items": placed,
            }
        )

    # Write YOLO data YAML files
    multiclass_yaml = {
        "path": str(yolo_dir.resolve()),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "nc": len(sku_ids),
        "names": {i: sid for i, sid in enumerate(sku_ids)},
    }
    agnostic_yaml = {
        "path": str(yolo_dir.resolve()),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "nc": 1,
        "single_cls": True,
        "names": {0: "product"},
    }
    (yolo_dir / "data_multiclass.yaml").write_text(yaml.safe_dump(multiclass_yaml, sort_keys=False), encoding="utf-8")
    (yolo_dir / "data_class_agnostic.yaml").write_text(yaml.safe_dump(agnostic_yaml, sort_keys=False), encoding="utf-8")
    active_yaml = agnostic_yaml if args.class_agnostic else multiclass_yaml
    (yolo_dir / "data.yaml").write_text(yaml.safe_dump(active_yaml, sort_keys=False), encoding="utf-8")

    # Write strict A1 manifest.json (ONLY references & queries — deny_unknown_fields in Rust!)
    a1_manifest = {
        "references": a1_references,
        "queries": a1_queries,
    }
    (a1_dir / "manifest.json").write_text(json.dumps(a1_manifest, indent=2) + "\n", encoding="utf-8")

    # Write generation metadata.json for EDA
    meta = {
        "seed": args.seed,
        "class_agnostic": args.class_agnostic,
        "img_width": args.img_width,
        "img_height": args.img_height,
        "max_iou": args.max_iou,
        "lookalike_prob": args.lookalike_prob,
        "elapsed_seconds": round(time.time() - t0, 2),
        "reference_summary": ref_index.get("summary", {}),
        "num_skus": len(sku_ids),
        "sku_ids": sku_ids,
        "num_scenes": len(scenes_meta),
        "split_counts": {
            s: sum(1 for sc in scenes_meta if sc["split"] == s) for s in ("train", "val", "test")
        },
        "total_instances": sum(sc["num_items"] for sc in scenes_meta),
        "a1_references_count": len(a1_references),
        "a1_queries_count": len(a1_queries),
        "scenes": scenes_meta,
    }
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    print(
        f"[synth] Done in {meta['elapsed_seconds']}s: {meta['num_scenes']} scenes "
        f"({meta['split_counts']}), {meta['total_instances']} instances, "
        f"A1 manifest: {len(a1_references)} refs / {len(a1_queries)} queries -> {out_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
