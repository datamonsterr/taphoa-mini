#!/usr/bin/env python3
"""Build ml/notebooks/taphoa_detector_embedder_tuning.ipynb with 4 visual walkthrough sections
plus the preserved Colab GPU training workflow (Issue #493, Parent Epic #481).

Usage:
    python3 ml/scripts/build_walkthrough_notebook.py
"""
from __future__ import annotations

from pathlib import Path
import nbformat as nbf


REPO_ROOT = Path(__file__).resolve().parents[2]
NOTEBOOK_PATH = REPO_ROOT / "ml" / "notebooks" / "taphoa_detector_embedder_tuning.ipynb"


def md(text: str) -> nbf.NotebookNode:
    return nbf.v4.new_markdown_cell(text.strip() + "\n")


def code(text: str) -> nbf.NotebookNode:
    return nbf.v4.new_code_cell(text.strip() + "\n")


def build_notebook() -> nbf.NotebookNode:
    nb = nbf.v4.new_notebook()
    nb.metadata = {
        "kernelspec": {
            "display_name": "Python 3",
            "language": "python",
            "name": "python3",
        },
        "language_info": {
            "name": "python",
            "version": "3.11.0",
        },
        "accelerator": "GPU",
        "gpuClass": "standard",
    }

    cells: list[nbf.NotebookNode] = []

    # ── Title & Overview ──────────────────────────────────────────────────────
    cells.append(md("""
# taphoa-mini: Vietnamese Tạp Hóa Detector & Embedder Visual Walkthrough + Tuning Pipeline (#493 / #486)

**Parent Epic**: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481) · **Tracking Issue**: [#493](https://github.com/datamonsterr/taphoa-mini/issues/493) · **HF Models**: [`datamonsterr/taphoa-vn-recognition-models`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models) · **HF Dataset**: [`datamonsterr/taphoa-vn-100sku-dataset`](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset)

This self-contained, executed notebook provides an end-to-end visual walkthrough of the **V2 `taphoa-mini` recognition stack** (pure `onnxruntime` CPU inference — no GPU required to inspect Sections 1–4) followed by the reproducible Colab GPU training workflow (Section 5):

1. **Section 1 — Train, Val, and Test Samples Visualized**: Exact dataset split breakdown (0-object hard-negatives, 1-object singular, 2+-object multi-item scenes) + annotated grids for Train, Val/Test (VN + RPC + SKU-110K + Open-Set 15 unseen SKUs), and A1 Embedder Reference vs Query pairs.
2. **Section 2 — Step-by-Step Augmentation & Synthetic Data Pipeline**: Live 6-step storyboard calling `ml/scripts/synthesize_dataset.py` (raw photo → RGBA cutout → cluttered *tạp hóa* canvas → multi-item compositing with shadows & `IoU <= 0.35` → Vietnamese shop lighting & camera degradations → YOLO GT + 8%-padded crops) + Embedder training augmentation strip (**No Horizontal Flip**).
3. **Section 3 — Segmentation & Object Detection Test Results for EACH Model**: Full benchmark table (MobileSAM `1,600 ms` segmentation baseline, V1 `D0`/`D1`/`D2`, V2 `D1_v2` YOLO11n, `D2_v2` YOLO11s, `D3_v2` RT-DETR-L) + real ONNX visual predictions side-by-side across VN multi-item, real RPC checkout tray, and Open-Set unseen SKU scenes.
4. **Section 4 — Overview of 5 Random End-to-End Test Scenes Visualized**: Reproducible random sample (`seed=42`) of 5 held-out Vietnamese multi-item test scenes run through **`D2_v2_yolo11s_nc1.onnx` → 8%-pad crop → 224px letterbox → `E7_v2_siglip2_dora_balanced.onnx` → 100-SKU cosine retrieval**, with color-coded boxes, predicted vs GT SKU tables, cosine similarity, margin `Δ`, and CPU latency.
5. **Section 5 — Reproducible Colab GPU Training Reference**: Original Track A (Detector), Track B (Embedder), and Track C (End-to-End) training & ONNX export cells (set `RUN_COLAB_TRAINING = True` on a Colab GPU runtime).
"""))

    # ── Setup Cell ────────────────────────────────────────────────────────────
    cells.append(md("## 0. Setup, Paths & Pure-ONNX Inference Helpers"))
    cells.append(code("""
import io
import json
import math
import os
import random
import sys
import time
from pathlib import Path

import cv2
import matplotlib
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download, snapshot_download
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from IPython.display import Image as IPyImage, display

# Clean visual style & compact DPI (105) so embedded notebook PNGs stay crisp and < 5 MB total
plt.rcParams.update({
    "figure.facecolor": "white",
    "axes.facecolor": "#f8fafc",
    "axes.edgecolor": "#cbd5e1",
    "font.size": 8.5,
    "axes.titlesize": 9.5,
    "axes.titleweight": "bold",
})
SAVE_DPI = 105

def save_and_display_fig(fig: plt.Figure, out_path: Path | None = None, dpi: int = SAVE_DPI, max_colors: int | None = None) -> Path | None:
    \"\"\"Save figure with max PNG compression (optional quantization for compact .ipynb) and display inline.\"\"\"
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    im = Image.open(buf).convert("RGB")
    if out_path is not None:
        im.save(out_path, format="PNG", optimize=True, compress_level=9)
    disp_buf = io.BytesIO()
    im_disp = im.quantize(colors=max_colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE) if max_colors else im
    im_disp.save(disp_buf, format="PNG", optimize=True, compress_level=9)
    display(IPyImage(data=disp_buf.getvalue()))
    return out_path

# Locate repository root (works locally from ml/notebooks or repo root, and on Colab)
CWD = Path.cwd().resolve()
REPO_ROOT = CWD
for candidate in [CWD, CWD.parent, CWD.parent.parent]:
    if (candidate / "ml" / "scripts").exists():
        REPO_ROOT = candidate
        break

CHARTS_OUT = REPO_ROOT / "ml" / "reports" / "charts" / "walkthrough"
CHARTS_OUT.mkdir(parents=True, exist_ok=True)

MODEL_CACHE = Path("/tmp/taphoa_walkthrough_models")
MODEL_CACHE.mkdir(parents=True, exist_ok=True)

# Locate V2 dataset (local cache first, fallback to HuggingFace dataset on Colab)
LOCAL_DS_CANDIDATES = [
    Path("/home/dat/.cache/taphoa-ml/final_dataset_v2"),
    Path.home() / ".cache" / "taphoa-ml" / "final_dataset_v2",
    Path("/content/final_dataset_v2"),
]
DATASET_ROOT = next((p for p in LOCAL_DS_CANDIDATES if (p / "detector").exists()), None)
if DATASET_ROOT is None:
    print("Local final_dataset_v2 not found — downloading from HuggingFace datamonsterr/taphoa-vn-100sku-dataset...")
    DATASET_ROOT = Path(
        snapshot_download(
            repo_id="datamonsterr/taphoa-vn-100sku-dataset",
            repo_type="dataset",
            local_dir="/tmp/taphoa_dataset_v2",
        )
    )

REF_ROOT_CANDIDATES = [
    Path("/home/dat/.cache/taphoa-ml/references_100"),
    Path.home() / ".cache" / "taphoa-ml" / "references_100",
]
REF_ROOT = next((p for p in REF_ROOT_CANDIDATES if p.exists()), None)

HF_MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
ORT_THREADS = min(4, os.cpu_count() or 4)

def make_ort_session(onnx_path: Path) -> ort.InferenceSession:
    so = ort.SessionOptions()
    so.intra_op_num_threads = ORT_THREADS
    so.inter_op_num_threads = 1
    return ort.InferenceSession(str(onnx_path), sess_options=so, providers=["CPUExecutionProvider"])

def fetch_hf_file(rel_path: str) -> Path:
    local = MODEL_CACHE / rel_path
    if local.exists():
        return local
    return Path(hf_hub_download(HF_MODEL_REPO, rel_path, local_dir=str(MODEL_CACHE)))

def load_yolo_boxes(label_path: Path, img_w: int, img_h: int) -> list[tuple[int, float, float, float, float]]:
    \"\"\"Return list of (cls_id, x1, y1, x2, y2) in pixel coordinates.\"\"\"
    if not label_path.exists():
        return []
    boxes = []
    for line in label_path.read_text().splitlines():
        parts = line.strip().split()
        if len(parts) < 5:
            continue
        cls_id = int(float(parts[0]))
        cx, cy, bw, bh = [float(v) for v in parts[1:5]]
        x1 = (cx - bw / 2.0) * img_w
        y1 = (cy - bh / 2.0) * img_h
        x2 = (cx + bw / 2.0) * img_w
        y2 = (cy + bh / 2.0) * img_h
        boxes.append((cls_id, x1, y1, x2, y2))
    return boxes

def crop_with_padding(img: Image.Image, bbox_xywh: list[float], pad: float = 0.08) -> Image.Image:
    \"\"\"Exact match to apps/backend/crates/recognition/src/crop.rs::crop_with_padding.\"\"\"
    iw, ih = float(img.width), float(img.height)
    x, y, w, h = [float(v) for v in bbox_xywh]
    x0 = max(0, int(math.floor(x - w * pad)))
    y0 = max(0, int(math.floor(y - h * pad)))
    x1 = min(int(iw), int(math.ceil(x + w * (1.0 + pad))))
    y1 = min(int(ih), int(math.ceil(y + h * (1.0 + pad))))
    return img.convert("RGB").crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)))

def letterbox_pil(img: Image.Image, side: int = 224, pad_rgb: tuple[int, int, int] = (114, 114, 114)) -> tuple[Image.Image, float, int, int]:
    rgb = img.convert("RGB")
    scale = float(side) / float(max(rgb.width, rgb.height, 1))
    nw = max(1, int(round(rgb.width * scale)))
    nh = max(1, int(round(rgb.height * scale)))
    resized = rgb.resize((nw, nh), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (side, side), pad_rgb)
    left = (side - nw) // 2
    top = (side - nh) // 2
    canvas.paste(resized, (left, top))
    return canvas, scale, left, top

def box_iou_xyxy(a: np.ndarray, b: np.ndarray) -> float:
    ix1, iy1 = max(float(a[0]), float(b[0])), max(float(a[1]), float(b[1]))
    ix2, iy2 = min(float(a[2]), float(b[2])), min(float(a[3]), float(b[3]))
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)

def nms_xyxy(boxes: np.ndarray, scores: np.ndarray, iou_thr: float = 0.45) -> list[int]:
    if len(boxes) == 0:
        return []
    order = np.argsort(-scores)
    keep = []
    while len(order) > 0:
        i = int(order[0])
        keep.append(i)
        if len(order) == 1:
            break
        rest = order[1:]
        ious = np.array([box_iou_xyxy(boxes[i], boxes[j]) for j in rest], dtype=np.float32)
        order = rest[ious <= iou_thr]
    return keep

def run_yolo11_onnx(sess: ort.InferenceSession, img: Image.Image, conf_thr: float = 0.25, iou_thr: float = 0.45) -> tuple[np.ndarray, np.ndarray, float]:
    \"\"\"Run YOLO11 nc=1 ONNX ([1,3,640,640] -> [1,5,8400]) and return (boxes_xyxy, scores, latency_ms).\"\"\"
    lb, scale, left, top = letterbox_pil(img, side=640, pad_rgb=(114, 114, 114))
    arr = np.asarray(lb, dtype=np.float32) / 255.0
    inp = np.transpose(arr, (2, 0, 1))[None]
    in_name = sess.get_inputs()[0].name
    t0 = time.perf_counter()
    out = sess.run(None, {in_name: inp})[0][0]  # (5, 8400)
    ms = (time.perf_counter() - t0) * 1000.0
    preds = out.T  # (8400, 5): cx, cy, w, h, conf
    scores = preds[:, 4]
    mask = scores >= conf_thr
    preds = preds[mask]
    scores = scores[mask]
    if len(preds) == 0:
        return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32), ms
    cx, cy, bw, bh = preds[:, 0], preds[:, 1], preds[:, 2], preds[:, 3]
    x1 = np.clip((cx - bw / 2.0 - left) / scale, 0, img.width)
    y1 = np.clip((cy - bh / 2.0 - top) / scale, 0, img.height)
    x2 = np.clip((cx + bw / 2.0 - left) / scale, 0, img.width)
    y2 = np.clip((cy + bh / 2.0 - top) / scale, 0, img.height)
    boxes = np.stack([x1, y1, x2, y2], axis=1).astype(np.float32)
    keep = nms_xyxy(boxes, scores, iou_thr=iou_thr)
    return boxes[keep], scores[keep], ms

def run_rtdetr_onnx(sess: ort.InferenceSession, img: Image.Image, conf_thr: float = 0.45) -> tuple[np.ndarray, np.ndarray, float]:
    \"\"\"Run RT-DETR-L nc=1 ONNX ([1,3,640,640] -> [1,300,6], NMS-free) and return (boxes_xyxy, scores, latency_ms).\"\"\"
    resized = img.convert("RGB").resize((640, 640), Image.Resampling.BILINEAR)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    inp = np.transpose(arr, (2, 0, 1))[None]
    in_name = sess.get_inputs()[0].name
    t0 = time.perf_counter()
    out = sess.run(None, {in_name: inp})[0][0]  # (300, 6): cx_n, cy_n, w_n, h_n, conf, cls
    ms = (time.perf_counter() - t0) * 1000.0
    scores = out[:, 4]
    mask = scores >= conf_thr
    preds = out[mask]
    scores = scores[mask]
    if len(preds) == 0:
        return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32), ms
    cx, cy, bw, bh = preds[:, 0] * img.width, preds[:, 1] * img.height, preds[:, 2] * img.width, preds[:, 3] * img.height
    x1 = np.clip(cx - bw / 2.0, 0, img.width)
    y1 = np.clip(cy - bh / 2.0, 0, img.height)
    x2 = np.clip(cx + bw / 2.0, 0, img.width)
    y2 = np.clip(cy + bh / 2.0, 0, img.height)
    boxes = np.stack([x1, y1, x2, y2], axis=1).astype(np.float32)
    order = np.argsort(-scores)
    return boxes[order], scores[order], ms

def embed_crops_siglip2(sess: ort.InferenceSession, crops: list[Image.Image], batch_size: int = 16) -> tuple[np.ndarray, float]:
    \"\"\"Embed PIL crops with SigLIP2-B/16 ONNX (224px letterbox, mean=0.5, std=0.5, L2-normalized).\"\"\"
    if not crops:
        return np.zeros((0, 768), dtype=np.float32), 0.0
    tensors = []
    for c in crops:
        lb, _, _, _ = letterbox_pil(c, side=224, pad_rgb=(128, 128, 128))
        arr = (np.asarray(lb, dtype=np.float32) / 255.0 - 0.5) / 0.5
        tensors.append(np.transpose(arr, (2, 0, 1)))
    x_all = np.stack(tensors, axis=0)
    in_name = sess.get_inputs()[0].name
    outs = []
    t0 = time.perf_counter()
    for i in range(0, len(x_all), batch_size):
        emb = sess.run(None, {in_name: x_all[i : i + batch_size]})[0]
        outs.append(emb)
    ms = (time.perf_counter() - t0) * 1000.0
    embs = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.linalg.norm(embs, axis=1, keepdims=True)
    embs = embs / np.clip(norms, 1e-8, None)
    return embs, ms

def pretty_sku(sku_id: str, max_len: int = 24) -> str:
    s = sku_id.replace("-", " ").title()
    return s if len(s) <= max_len else s[: max_len - 1] + "…"

print(f"REPO_ROOT   : {REPO_ROOT}")
print(f"DATASET_ROOT: {DATASET_ROOT}")
print(f"REF_ROOT    : {REF_ROOT}")
print(f"CHARTS_OUT  : {CHARTS_OUT}")
print(f"ORT_THREADS : {ORT_THREADS} (ONNX Runtime {ort.__version__})")
"""))

    # ── SECTION 1 ─────────────────────────────────────────────────────────────
    cells.append(md("""
---
## Section 1: Train, Val, and Test Samples Visualized

We inspect `final_dataset_v2` (100 Vietnamese *tạp hóa* SKUs: **85 seen** + **15 held-out open-set**, combined with real **RPC** checkout trays, **SKU-110K** dense shelves, and **150 0-object cluttered hard-negative backgrounds**):
- Exact split distribution table (`0-obj`, `1-obj singular`, `2+-obj multi-item`, and A1 embedder `references` vs `queries`).
- Visual Grid 1A: **Train samples (2×4)** across all 5 training regimes.
- Visual Grid 1B: **Val & Test samples (2×4)** including Open-Set 15 unseen SKUs.
- Visual Grid 1C: **A1 Embedder Reference vs Checkout Query crop pairs** for iconic Vietnamese SKUs.
"""))

    cells.append(code("""
# 1.1 Exact Dataset Split Summary Table (Detector + A1 Embedder)
det_img_root = DATASET_ROOT / "detector" / "images"
det_lbl_root = DATASET_ROOT / "detector" / "labels"

split_rows = []
for split in ["train", "val", "test", "openset_test"]:
    imgs = sorted((det_img_root / split).glob("*"))
    n0 = n1 = n2 = total_boxes = 0
    src_counts = {"vn": 0, "hardneg": 0, "rpc": 0, "sku110k": 0}
    for p in imgs:
        name = p.stem
        if name.startswith("vn_hardneg"):
            src_counts["hardneg"] += 1
        elif name.startswith("rpc_"):
            src_counts["rpc"] += 1
        elif name.startswith("sku110k_"):
            src_counts["sku110k"] += 1
        else:
            src_counts["vn"] += 1
        lbl = det_lbl_root / split / f"{name}.txt"
        lines = [l for l in lbl.read_text().splitlines() if l.strip()] if lbl.exists() else []
        k = len(lines)
        total_boxes += k
        if k == 0:
            n0 += 1
        elif k == 1:
            n1 += 1
        else:
            n2 += 1
    split_rows.append((split, len(imgs), n0, n1, n2, total_boxes, src_counts))

print("=== DETECTOR SPLITS (final_dataset_v2) ===")
hdr = f"{'Split':<14} {'Images':>7} {'0-obj HN':>9} {'1-obj':>7} {'2+-obj':>8} {'GT Boxes':>9} | Sources (VN / HN / RPC / SKU110K)"
print(hdr)
print("-" * len(hdr))
for split, total, n0, n1, n2, boxes, sc in split_rows:
    print(f"{split:<14} {total:>7,d} {n0:>9,d} {n1:>7,d} {n2:>8,d} {boxes:>9,d} | {sc['vn']} / {sc['hardneg']} / {sc['rpc']} / {sc['sku110k']}")

# A1 Embedder splits
seen_m = json.loads((DATASET_ROOT / "embedder" / "a1_seen" / "manifest.json").read_text())
os_m = json.loads((DATASET_ROOT / "embedder" / "a1_openset" / "manifest.json").read_text())
os_eval = json.loads((DATASET_ROOT / "embedder" / "a1_openset" / "openset_eval.json").read_text())
seen_skus = len({r["product_id"] for r in seen_m["references"]})
os_skus = len({r["product_id"] for r in os_m["references"]})
unk_q = len(os_eval.get("unknown_queries", []))

print("\\n=== A1 EMBEDDER EVALUATION SPLITS ===")
print(f"{'Benchmark':<16} {'SKUs':>6} {'References':>11} {'Queries':>9} {'Unknown Q':>10}")
print("-" * 58)
print(f"{'a1_seen':<16} {seen_skus:>6d} {len(seen_m['references']):>11,d} {len(seen_m['queries']):>9,d} {0:>10,d}")
print(f"{'a1_openset':<16} {os_skus:>6d} {len(os_m['references']):>11,d} {len(os_m['queries']):>9,d} {unk_q:>10,d}")
"""))

    cells.append(code("""
# 1.2 Render Visual Grids: Train (2x4), Val & Test (2x4), and A1 Reference vs Query Pairs
def pick_samples(split: str, prefix: str, count: int, min_boxes: int = 0, max_boxes: int = 9999) -> list[tuple[Path, list]]:
    out = []
    for p in sorted((det_img_root / split).glob(f"{prefix}*")):
        lbl = det_lbl_root / split / f"{p.stem}.txt"
        with Image.open(p) as im:
            w, h = im.size
        boxes = load_yolo_boxes(lbl, w, h)
        if min_boxes <= len(boxes) <= max_boxes:
            out.append((p, boxes))
            if len(out) >= count:
                break
    return out

def draw_sample_ax(ax, img_path: Path, boxes: list, title: str, box_color: str = "#16a34a"):
    im = Image.open(img_path).convert("RGB")
    ax.imshow(im)
    for _, x1, y1, x2, y2 in boxes:
        rect = patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=1.6, edgecolor=box_color, facecolor="none")
        ax.add_patch(rect)
    ax.set_title(f"{title}\\n({len(boxes)} GT boxes · {im.width}×{im.height})", fontsize=8.5, pad=4)
    ax.axis("off")

# --- Grid 1A: Train Samples (2x4) ---
train_picks = [
    (pick_samples("train", "vn_train_", 1, min_boxes=4, max_boxes=8)[0], "Train · VN Multi-Item #1", "#16a34a"),
    (pick_samples("train", "vn_train_", 2, min_boxes=3, max_boxes=7)[1], "Train · VN Multi-Item #2", "#16a34a"),
    (pick_samples("train", "vn_train_", 1, min_boxes=1, max_boxes=1)[0], "Train · VN Singular (1-obj)", "#0284c7"),
    (pick_samples("train", "vn_train_", 2, min_boxes=1, max_boxes=1)[1], "Train · VN Singular #2", "#0284c7"),
    (pick_samples("train", "vn_hardneg_", 1, min_boxes=0, max_boxes=0)[0], "Train · 0-obj Hard-Neg #1", "#dc2626"),
    (pick_samples("train", "vn_hardneg_", 2, min_boxes=0, max_boxes=0)[1], "Train · 0-obj Hard-Neg #2", "#dc2626"),
    (pick_samples("train", "rpc_checkout_", 1, min_boxes=3, max_boxes=12)[0], "Train · Real RPC Tray", "#d97706"),
    (pick_samples("train", "sku110k_shelves_", 1, min_boxes=10, max_boxes=250)[0], "Train · Real SKU-110K Shelf", "#7c3aed"),
]

fig_tr, axes = plt.subplots(2, 4, figsize=(12.8, 6.0), dpi=SAVE_DPI)
fig_tr.suptitle("Section 1A — Training Set Samples (VN Multi-Item, VN Singular, 0-obj Hard-Neg, Real RPC & SKU-110K)", fontsize=11.5, fontweight="bold", y=0.98)
for ax, ((p, boxes), title, col) in zip(axes.flat, train_picks):
    draw_sample_ax(ax, p, boxes, title, col)
plt.tight_layout(rect=[0, 0, 1, 0.94])
save_and_display_fig(fig_tr, out_path=None, max_colors=256)

# --- Grid 1B: Val & Test Samples (2x4) ---
val_test_picks = [
    (pick_samples("val", "vn_val_", 1, min_boxes=3, max_boxes=8)[0], "Val · VN Multi-Item", "#16a34a"),
    (pick_samples("val", "vn_val_", 1, min_boxes=1, max_boxes=1)[0], "Val · VN Singular", "#0284c7"),
    (pick_samples("val", "rpc_checkout_", 1, min_boxes=3, max_boxes=15)[0], "Val · Real RPC Tray", "#d97706"),
    (pick_samples("val", "sku110k_shelves_", 1, min_boxes=15, max_boxes=250)[0], "Val · Real SKU-110K Shelf", "#7c3aed"),
    (pick_samples("test", "vn_test_", 1, min_boxes=4, max_boxes=8)[0], "Test · In-Domain VN Multi", "#16a34a"),
    (pick_samples("test", "rpc_checkout_", 1, min_boxes=3, max_boxes=15)[0], "Test · Real RPC Tray", "#d97706"),
    (pick_samples("openset_test", "vn_openset_", 1, min_boxes=3, max_boxes=8)[0], "Test · Open-Set 15 Unseen #1", "#e11d48"),
    (pick_samples("openset_test", "vn_openset_", 2, min_boxes=3, max_boxes=8)[1], "Test · Open-Set 15 Unseen #2", "#e11d48"),
]

fig_vt, axes = plt.subplots(2, 4, figsize=(12.8, 6.0), dpi=SAVE_DPI)
fig_vt.suptitle("Section 1B — Validation (Top) & Held-Out Test / Open-Set 15 Unseen SKUs (Bottom)", fontsize=11.5, fontweight="bold", y=0.98)
for ax, ((p, boxes), title, col) in zip(axes.flat, val_test_picks):
    draw_sample_ax(ax, p, boxes, title, col)
plt.tight_layout(rect=[0, 0, 1, 0.94])
save_and_display_fig(fig_vt, out_path=None, max_colors=256)

# --- Grid 1C: A1 Embedder Reference vs Query Crop Pairs ---
iconic_skus = [
    ("coca-cola-can-320ml", "Coca-Cola 320ml"),
    ("red-bull-can-250ml", "Red Bull 250ml"),
    ("hao-hao-tom-chua-cay-75g", "Hảo Hảo Tôm Chua Cay"),
    ("orion-chocopie-6-cai", "Orion ChocoPie"),
    ("chinsu-tuong-ot-250g", "Chin-Su Tương Ớt"),
    ("c2-tra-xanh-chanh-pet-360ml", "C2 Trà Xanh Chanh"),
    ("number-1-pet-330ml", "Number 1 330ml"),
]
seen_dir = DATASET_ROOT / "embedder" / "a1_seen"
ref_by_sku = {}
for r in seen_m["references"]:
    ref_by_sku.setdefault(r["product_id"], []).append(r)
qry_by_sku = {}
for q in seen_m["queries"]:
    qry_by_sku.setdefault(q["product_id"], []).append(q)

fig_a1, axes = plt.subplots(2, len(iconic_skus), figsize=(12.8, 4.1), dpi=SAVE_DPI)
fig_a1.suptitle("Section 1C — A1 Embedder Enrollment Reference (Top) vs 8%-Padded Checkout Query Crop (Bottom)", fontsize=11, fontweight="bold", y=0.99)
for col_idx, (sku_id, label) in enumerate(iconic_skus):
    ref_item = ref_by_sku[sku_id][0]
    qry_item = qry_by_sku[sku_id][0]
    ref_im = Image.open(seen_dir / ref_item["image"]).convert("RGB")
    qry_scene = Image.open(seen_dir / qry_item["image"]).convert("RGB")
    qry_crop = crop_with_padding(qry_scene, qry_item["bbox"], pad=0.08)

    ax_top = axes[0, col_idx]
    ax_top.imshow(letterbox_pil(ref_im, 200, (248, 250, 252))[0])
    ax_top.set_title(label, fontsize=8.2, fontweight="bold")
    if col_idx == 0:
        ax_top.set_ylabel("Enroll Ref", fontsize=8.5, fontweight="bold", color="#0f172a")
    ax_top.set_xticks([]); ax_top.set_yticks([])

    ax_bot = axes[1, col_idx]
    ax_bot.imshow(letterbox_pil(qry_crop, 200, (248, 250, 252))[0])
    ax_bot.set_xlabel(f"{qry_crop.width}×{qry_crop.height}px", fontsize=7.5, color="#475569")
    if col_idx == 0:
        ax_bot.set_ylabel("Query Crop", fontsize=8.5, fontweight="bold", color="#0284c7")
    ax_bot.set_xticks([]); ax_bot.set_yticks([])

plt.tight_layout(rect=[0, 0, 1, 0.93])
save_and_display_fig(fig_a1, out_path=None, max_colors=256)

# Save combined Section 1 summary chart (Train + Val/Test + A1 pairs) to ml/reports/charts/walkthrough/01_train_val_test_samples.png
fig_s1 = plt.figure(figsize=(16, 11.5), dpi=SAVE_DPI)
gs = fig_s1.add_gridspec(3, 4, height_ratios=[1.0, 1.0, 0.82], hspace=0.28, wspace=0.10)
fig_s1.suptitle("taphoa-mini V2 Dataset Overview — Train, Val/Test & A1 Reference-Query Pairs", fontsize=13.5, fontweight="bold", y=0.985)
s1_row1 = [train_picks[0], train_picks[2], train_picks[4], train_picks[6]]
s1_row2 = [val_test_picks[0], val_test_picks[3], val_test_picks[4], val_test_picks[6]]
for c_idx, ((p, boxes), title, col) in enumerate(s1_row1):
    draw_sample_ax(fig_s1.add_subplot(gs[0, c_idx]), p, boxes, title, col)
for c_idx, ((p, boxes), title, col) in enumerate(s1_row2):
    draw_sample_ax(fig_s1.add_subplot(gs[1, c_idx]), p, boxes, title, col)
gs_bot = gs[2, :].subgridspec(2, len(iconic_skus), wspace=0.08, hspace=0.14)
for c_idx, (sku_id, label) in enumerate(iconic_skus):
    ref_im = Image.open(seen_dir / ref_by_sku[sku_id][0]["image"]).convert("RGB")
    qry_item = qry_by_sku[sku_id][0]
    qry_crop = crop_with_padding(Image.open(seen_dir / qry_item["image"]).convert("RGB"), qry_item["bbox"], pad=0.08)
    a0 = fig_s1.add_subplot(gs_bot[0, c_idx])
    a0.imshow(letterbox_pil(ref_im, 180, (248, 250, 252))[0])
    a0.set_title(label, fontsize=8)
    if c_idx == 0:
        a0.set_ylabel("A1 Ref", fontsize=8.5, fontweight="bold")
    a0.set_xticks([]); a0.set_yticks([])
    a1 = fig_s1.add_subplot(gs_bot[1, c_idx])
    a1.imshow(letterbox_pil(qry_crop, 180, (248, 250, 252))[0])
    if c_idx == 0:
        a1.set_ylabel("A1 Query", fontsize=8.5, fontweight="bold", color="#0284c7")
    a1.set_xticks([]); a1.set_yticks([])
out_01 = CHARTS_OUT / "01_train_val_test_samples.png"
fig_s1.savefig(out_01, dpi=SAVE_DPI, bbox_inches="tight")
plt.close(fig_s1)
print(f"Saved Section 1 summary chart -> {out_01} ({out_01.stat().st_size / 1024:.1f} KB)")
"""))

    # ── SECTION 2 ─────────────────────────────────────────────────────────────
    cells.append(md("""
---
## Section 2: Step-by-Step Augmentation & Synthetic Data Pipeline (Visualized in Images)

We call the **exact production synthesis functions** from `ml/scripts/synthesize_dataset.py` (`generate_background`, `transform_cutout`, `paste_with_shadow`, `apply_camera_conditions`, `crop_with_padding_rust_exact`, `compute_iou`) on real Vietnamese product photos from `references_100/` to render:
1. **6-Step Horizontal Visual Storyboard**:
   - **Step 1**: Real raw Vietnamese product photos
   - **Step 2**: Clean background-removed RGBA cutouts (checkerboard alpha backdrop)
   - **Step 3**: Procedural cluttered Vietnamese *tạp hóa* counter/shelf canvas
   - **Step 4**: Multi-item compositing (scale, `±25°` rotation, perspective warp, soft drop shadows, `IoU <= 0.35` occlusion cap)
   - **Step 5**: Vietnamese shop lighting & camera degradations (warm incandescent cast, blur, sensor noise, JPEG artifacts)
   - **Step 6**: Final labeled checkout scene with exact YOLO ground-truth bounding boxes + extracted 8%-padded A1 query crops
2. **Embedder Training Augmentations Strip**:
   - Original crop → `224px` letterbox (`pad=114`) → ColorJitter → RandomErasing (counter occlusion) → Downscale-Upscale blur (`80px → 224px`), explicitly noting **No Horizontal Flip (preserves Vietnamese brand typography)**.
"""))

    cells.append(code("""
# 2.1 Run Real Functions from ml/scripts/synthesize_dataset.py to Render 6-Step Storyboard + Embedder Aug Strip
if str(REPO_ROOT / "ml" / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "ml" / "scripts"))

import synthesize_dataset as synth

rng = np.random.default_rng(2026)
demo_skus = [
    ("coca-cola-can-320ml", "Coca-Cola 320ml"),
    ("hao-hao-tom-chua-cay-75g", "Hảo Hảo 75g"),
    ("red-bull-can-250ml", "Red Bull 250ml"),
    ("orion-chocopie-6-cai", "ChocoPie"),
]

raw_imgs = []
cutout_imgs = []
for sku_id, _ in demo_skus:
    if REF_ROOT is not None and (REF_ROOT / "raw" / sku_id).exists() and (REF_ROOT / "cutouts" / sku_id).exists():
        raw_p = sorted((REF_ROOT / "raw" / sku_id).glob("*"))[0]
        cut_p = sorted((REF_ROOT / "cutouts" / sku_id).glob("*.png"))[0]
        raw_imgs.append(Image.open(raw_p).convert("RGB"))
        cutout_imgs.append(Image.open(cut_p).convert("RGBA"))
    else:
        # Standalone fallback from a1_seen enroll references
        ref_p = sorted((DATASET_ROOT / "embedder" / "a1_seen" / "enroll" / sku_id).glob("*"))[0]
        im = Image.open(ref_p).convert("RGB")
        raw_imgs.append(im)
        cutout_imgs.append(im.convert("RGBA"))

def make_checkerboard(w: int, h: int, sq: int = 12) -> Image.Image:
    yy, xx = np.mgrid[0:h, 0:w]
    board = (((xx // sq) + (yy // sq)) % 2 == 0).astype(np.uint8)
    rgb = np.where(board[:, :, None] == 1, 235, 198).astype(np.uint8)
    return Image.fromarray(np.repeat(rgb, 3, axis=2), mode="RGB")

def collage_2x2(imgs: list[Image.Image], rgba_checker: bool = False, cell: int = 200) -> Image.Image:
    canvas = Image.new("RGB", (cell * 2, cell * 2), (250, 250, 250))
    for idx, im in enumerate(imgs[:4]):
        r, c = divmod(idx, 2)
        if rgba_checker:
            bg = make_checkerboard(cell, cell)
            scale = min((cell - 16) / max(1, im.width), (cell - 16) / max(1, im.height))
            nw, nh = max(1, int(im.width * scale)), max(1, int(im.height * scale))
            fg = im.resize((nw, nh), Image.Resampling.LANCZOS)
            bg_rgba = bg.convert("RGBA")
            bg_rgba.alpha_composite(fg, ((cell - nw) // 2, (cell - nh) // 2))
            tile = bg_rgba.convert("RGB")
        else:
            tile, _, _, _ = letterbox_pil(im, cell, (248, 250, 252))
        canvas.paste(tile, (c * cell, r * cell))
    draw = ImageDraw.Draw(canvas)
    draw.line([(cell, 0), (cell, cell * 2)], fill=(203, 213, 225), width=2)
    draw.line([(0, cell), (cell * 2, cell)], fill=(203, 213, 225), width=2)
    return canvas

# Step 1 & Step 2
step1_raw = collage_2x2(raw_imgs, rgba_checker=False)
step2_cut = collage_2x2(cutout_imgs, rgba_checker=True)

# Step 3: Procedural cluttered Vietnamese tap hoa counter/shelf canvas
W, H = 800, 600
bg_arr, bg_name = synth.generate_background("wood_counter", W, H, rng, real_bgs=[])
step3_bg = Image.fromarray(bg_arr, mode="RGB")

# Step 4: Multi-item compositing with random scale, rotation, perspective warp, shadows & IoU <= 0.35
canvas_rgba = step3_bg.convert("RGBA")
placed_boxes: list[tuple[int, int, int, int]] = []
placed_names: list[str] = []
target_heights = [235, 215, 220, 210]
for idx, (cut, (_, name)) in enumerate(zip(cutout_imgs, demo_skus)):
    t_cut = synth.transform_cutout(cut, target_heights[idx], rng)
    cw, ch = t_cut.size
    placed = False
    for _ in range(80):
        px = int(rng.integers(30, max(31, W - cw - 30)))
        py = int(rng.integers(30, max(31, H - ch - 30)))
        cand = (px, py, px + cw, py + ch)
        if all(synth.compute_iou(cand, b) <= 0.35 for b in placed_boxes):
            synth.paste_with_shadow(canvas_rgba, t_cut, px, py, rng)
            placed_boxes.append(cand)
            placed_names.append(name)
            placed = True
            break
    if not placed:
        px, py = 40 + idx * 160, 120 + (idx % 2) * 140
        synth.paste_with_shadow(canvas_rgba, t_cut, px, py, rng)
        placed_boxes.append((px, py, min(W, px + cw), min(H, py + ch)))
        placed_names.append(name)
step4_comp = canvas_rgba.convert("RGB")

# Step 5: Vietnamese shop lighting & camera degradations
step5_arr, cam_stats = synth.apply_camera_conditions(np.asarray(step4_comp), "warm_incandescent", rng)
step5_deg = Image.fromarray(step5_arr, mode="RGB")

# Step 6: YOLO GT bounding boxes + extracted 8%-padded A1 query crop
extracted_crops = [
    synth.crop_with_padding_rust_exact(step5_deg, [x0, y0, x1 - x0, y1 - y0], pad_frac=0.08)
    for (x0, y0, x1, y1) in placed_boxes
]

# --- Embedder Training Augmentations Strip ---
orig_crop = extracted_crops[1] if len(extracted_crops) > 1 else extracted_crops[0]
aug_lb, _, _, _ = letterbox_pil(orig_crop, side=224, pad_rgb=(114, 114, 114))

# ColorJitter (brightness/contrast/saturation mimicking VN shop bulbs)
cj = ImageEnhance.Brightness(aug_lb).enhance(1.18)
cj = ImageEnhance.Contrast(cj).enhance(0.86)
cj = ImageEnhance.Color(cj).enhance(1.22)

# RandomErasing (counter/hand occlusion patch)
re_arr = np.asarray(cj).copy()
re_arr[128:188, 122:198] = 114
aug_erasing = Image.fromarray(re_arr, mode="RGB")

# Downscale-Upscale blur (80px -> 224px mimicking distant/small shelf crops)
aug_blur = aug_erasing.resize((80, 80), Image.Resampling.BILINEAR).resize((224, 224), Image.Resampling.BICUBIC)

# --- Render Combined Section 2 Figure ---
fig = plt.figure(figsize=(14.5, 7.2), dpi=SAVE_DPI)
gs = fig.add_gridspec(2, 1, height_ratios=[1.25, 0.92], hspace=0.34)
fig.suptitle("Section 2 — Step-by-Step Synthetic Checkout Pipeline & Embedder Training Augmentations", fontsize=12.5, fontweight="bold", y=0.98)

# Top row: 6-step storyboard
gs_top = gs[0].subgridspec(1, 6, wspace=0.08)
top_steps = [
    (step1_raw, "Step 1: Raw VN Photos\\n(4 real catalog SKUs)"),
    (step2_cut, "Step 2: RGBA Cutouts\\n(alpha background removed)"),
    (step3_bg, f"Step 3: Tạp Hóa Canvas\\n({bg_name} + clutter)"),
    (step4_comp, "Step 4: Compositing\\n(±25° rot, warp, shadow,\\nIoU ≤ 0.35)"),
    (step5_deg, f"Step 5: Shop Camera\\n({cam_stats['lighting']},\\nnoise σ={cam_stats['noise_std']}, Q={cam_stats['jpeg_quality']})"),
    (step5_deg, "Step 6: YOLO GT Boxes\\n+ 8%-Padded A1 Crops"),
]
for idx, (im, title) in enumerate(top_steps):
    ax = fig.add_subplot(gs_top[0, idx])
    ax.imshow(im)
    if idx == 5:
        for b_i, ((x0, y0, x1, y1), nm) in enumerate(zip(placed_boxes, placed_names)):
            rect = patches.Rectangle((x0, y0), x1 - x0, y1 - y0, linewidth=2.0, edgecolor="#16a34a", facecolor="none")
            ax.add_patch(rect)
            ax.text(x0 + 4, max(14, y0 - 4), f"[{b_i+1}] {nm}", color="white", fontsize=6.5, fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.15", facecolor="#16a34a", edgecolor="none", alpha=0.88))
    ax.set_title(title, fontsize=8.2, fontweight="bold", pad=4)
    ax.set_xticks([]); ax.set_yticks([])

# Bottom row: 5-step Embedder Training Augmentations strip
gs_bot = gs[1].subgridspec(1, 5, wspace=0.12)
emb_steps = [
    (orig_crop, f"1. Original 8%-Pad Crop\\n({orig_crop.width}×{orig_crop.height}px)"),
    (aug_lb, "2. 224px Letterbox\\n(pad=114, aspect kept)"),
    (cj, "3. ColorJitter\\n(shop lighting cast)"),
    (aug_erasing, "4. RandomErasing\\n(counter/hand occlusion)"),
    (aug_blur, "5. Downscale-Upscale Blur\\n(80px → 224px small item)"),
]
for idx, (im, title) in enumerate(emb_steps):
    ax = fig.add_subplot(gs_bot[0, idx])
    ax.imshow(im)
    ax.set_title(title, fontsize=8.5, fontweight="bold", pad=4)
    ax.set_xticks([]); ax.set_yticks([])

fig.text(
    0.5, 0.015,
    "CRITICAL DOMAIN RULE — NO HORIZONTAL FLIP: Preserves Vietnamese brand typography (Hảo Hảo, Coca-Cola, Red Bull, Chin-Su) and lookalike SKU orientation!",
    ha="center", va="bottom", fontsize=9.5, fontweight="bold", color="#991b1b",
    bbox=dict(boxstyle="round,pad=0.35", facecolor="#fef2f2", edgecolor="#ef4444", linewidth=1.2),
)

out_02 = CHARTS_OUT / "02_step_by_step_augmentation_synth.png"
save_and_display_fig(fig, out_path=out_02, max_colors=256)
print(f"Camera degradation stats: {cam_stats}")
print(f"Saved Section 2 storyboard -> {out_02} ({out_02.stat().st_size / 1024:.1f} KB)")
"""))

    # ── SECTION 3 ─────────────────────────────────────────────────────────────
    cells.append(md("""
---
## Section 3: Segmentation & Object Detection Test Results for EACH Model

We compare **every segmentation & object detection model** evaluated across the project:
- **MobileSAM (Segmentation Baseline)**: Class-agnostic coarse 4×4 + fine 8×8 point-grid segmentation (`1,600 ms` on 4 vCPU, measured in `docs/specs/recognition-latency.md`).
- **V1 Detectors (`ml/reports/metrics/detector_metrics.json`)**: `D0` (COCO pretrained YOLO11s), `D1` (YOLO11n `nc=1`), `D2` (YOLO11s `nc=1`).
- **V2 Detectors (HF `datamonsterr/taphoa-vn-recognition-models`)**: `D1_v2` (`YOLO11n nc=1`), `D2_v2` (`YOLO11s nc=1`), `D3_v2` (`RT-DETR-L nc=1`, NMS-free transformer).

Below we print the full metrics table directly from the JSON artifacts and run **live ONNX CPU inference** for `D1_v2`, `D2_v2`, and `D3_v2` on 3 diverse held-out test scenes (VN Multi-Item Checkout, Real RPC Checkout Tray, and Open-Set Unseen SKUs).
"""))

    cells.append(code("""
# 3.1 Download V2 ONNX Checkpoints, Run Real Inference Side-by-Side & Print Full Metrics Table
d1_onnx = fetch_hf_file("experiments/D1_v2_yolo11n_nc1/D1_v2_yolo11n_nc1.onnx")
d2_onnx = fetch_hf_file("experiments/D2_v2_yolo11s_nc1/D2_v2_yolo11s_nc1.onnx")
d3_onnx = fetch_hf_file("experiments/D3_v2_rtdetr_l_nc1/D3_v2_rtdetr_l_nc1.onnx")

sess_d1 = make_ort_session(d1_onnx)
sess_d2 = make_ort_session(d2_onnx)
sess_d3 = make_ort_session(d3_onnx)

# Select 3 diverse test scenes: (1) VN multi-item, (2) Real RPC checkout tray, (3) Open-Set unseen SKUs
scene_vn = pick_samples("test", "vn_test_", 1, min_boxes=4, max_boxes=7)[0]
scene_rpc = pick_samples("test", "rpc_checkout_", 1, min_boxes=4, max_boxes=10)[0]
scene_os = pick_samples("openset_test", "vn_openset_", 1, min_boxes=4, max_boxes=7)[0]

diverse_scenes = [
    ("VN Multi-Item Checkout", scene_vn[0], scene_vn[1]),
    ("Real RPC Checkout Tray", scene_rpc[0], scene_rpc[1]),
    ("Open-Set Unseen SKUs (15)", scene_os[0], scene_os[1]),
]

# Warm-up 1 pass each so reported CPU latency reflects steady-state inference
_warm = Image.open(scene_vn[0]).convert("RGB")
_ = run_yolo11_onnx(sess_d1, _warm)
_ = run_yolo11_onnx(sess_d2, _warm)
_ = run_rtdetr_onnx(sess_d3, _warm)

fig, axes = plt.subplots(3, 4, figsize=(13.6, 8.8), dpi=SAVE_DPI)
fig.suptitle("Section 3 — Per-Model ONNX Detection Predictions (GT vs D1_v2 YOLO11n vs D2_v2 YOLO11s vs D3_v2 RT-DETR-L)", fontsize=11.8, fontweight="bold", y=0.985)

col_specs = [
    ("Ground Truth", "#16a34a", None, None),
    ("D1_v2 · YOLO11n nc=1", "#0284c7", ("yolo", sess_d1), "D1_v2_yolo11n_nc1"),
    ("D2_v2 · YOLO11s nc=1", "#7c3aed", ("yolo", sess_d2), "D2_v2_yolo11s_nc1"),
    ("D3_v2 · RT-DETR-L nc=1", "#ea580c", ("rtdetr", sess_d3), "D3_v2_rtdetr_l_nc1"),
]

live_latencies = {"D1_v2_yolo11n_nc1": [], "D2_v2_yolo11s_nc1": [], "D3_v2_rtdetr_l_nc1": []}
for r_idx, (row_label, img_p, gt_boxes) in enumerate(diverse_scenes):
    im = Image.open(img_p).convert("RGB")
    for c_idx, (col_title, color, runner, run_key) in enumerate(col_specs):
        ax = axes[r_idx, c_idx]
        ax.imshow(im)
        if runner is None:
            for _, x1, y1, x2, y2 in gt_boxes:
                ax.add_patch(patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=2.0, edgecolor=color, facecolor="none"))
            sub = f"GT: {len(gt_boxes)} boxes"
        else:
            kind, sess = runner
            if kind == "yolo":
                boxes, scores, ms = run_yolo11_onnx(sess, im, conf_thr=0.25, iou_thr=0.45)
            else:
                boxes, scores, ms = run_rtdetr_onnx(sess, im, conf_thr=0.45)
            live_latencies[run_key].append(ms)
            for (x1, y1, x2, y2), sc in zip(boxes, scores):
                ax.add_patch(patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=1.8, edgecolor=color, facecolor="none"))
                ax.text(x1 + 2, max(12, y1 - 2), f"{sc:.2f}", color="white", fontsize=6.5, fontweight="bold",
                        bbox=dict(boxstyle="square,pad=0.1", facecolor=color, edgecolor="none", alpha=0.85))
            sub = f"Pred: {len(boxes)}/{len(gt_boxes)} · {ms:.0f} ms"
        if r_idx == 0:
            ax.set_title(f"{col_title}\\n{sub}", fontsize=8.8, fontweight="bold", pad=4)
        else:
            ax.set_title(sub, fontsize=8.3, fontweight="bold", pad=3)
        if c_idx == 0:
            ax.set_ylabel(row_label, fontsize=9, fontweight="bold", color="#0f172a")
        ax.set_xticks([]); ax.set_yticks([])

plt.tight_layout(rect=[0, 0, 1, 0.955])
out_03 = CHARTS_OUT / "03_detector_segmentation_per_model.png"
save_and_display_fig(fig, out_path=out_03, max_colors=256)
print(f"Saved Section 3 per-model detection figure -> {out_03} ({out_03.stat().st_size / 1024:.1f} KB)")
"""))

    cells.append(code("""
# 3.2 Complete Per-Model Segmentation & Object Detection Test Results Table
v1_det_path = REPO_ROOT / "ml" / "reports" / "metrics" / "detector_metrics.json"
v1_det = json.loads(v1_det_path.read_text())["runs"] if v1_det_path.exists() else {}

v2_keys = [
    ("D1_v2_yolo11n_nc1", "D1_v2 YOLO11n (nc=1)", d1_onnx.stat().st_size / 1e6),
    ("D2_v2_yolo11s_nc1", "D2_v2 YOLO11s (nc=1)", d2_onnx.stat().st_size / 1e6),
    ("D3_v2_rtdetr_l_nc1", "D3_v2 RT-DETR-L (nc=1)", d3_onnx.stat().st_size / 1e6),
]
v2_metrics = {}
for run_id, _, _ in v2_keys:
    m_path = fetch_hf_file(f"experiments/{run_id}/metrics.json")
    v2_metrics[run_id] = json.loads(m_path.read_text())

def fmt_pct(v):
    return f"{v*100:5.1f}%" if isinstance(v, (int, float)) else "  n/a "

def fmt_num(v):
    return f"{v:6.1f}" if isinstance(v, (int, float)) else "  n/a "

print("=== PER-MODEL SEGMENTATION & OBJECT DETECTION TEST RESULTS ===")
hdr = f"{'Model':<27} {'Type':<10} {'Chk mAP50':>9} {'Chk 50-95':>9} {'Chk Rec':>8} {'Chk Prec':>8} {'InDom mAP':>9} {'Small Rec':>9} {'OS mAP50':>9} {'OS Rec':>8} {'Size MB':>8} {'CPU ms':>7}"
print(hdr)
print("-" * len(hdr))
# Production MobileSAM segmentation baseline (docs/specs/recognition-latency.md)
print(f"{'MobileSAM (Prod Baseline)':<27} {'Segmenter':<10} {'n/a*':>9} {'n/a*':>9} {'n/a*':>8} {'n/a*':>8} {'n/a*':>9} {'n/a*':>9} {'n/a*':>9} {'n/a*':>8} {'40.7':>8} {'1600.0':>7}")

for k, label in [
    ("D0_yolo11s_coco_pretrained", "D0 V1 YOLO11s (COCO 0-shot)"),
    ("D1_yolo11n_nc1_tuned", "D1 V1 YOLO11n (nc=1)"),
    ("D2_yolo11s_nc1_tuned", "D2 V1 YOLO11s (nc=1)"),
]:
    if k not in v1_det:
        continue
    r = v1_det[k]
    ck, ind, os_t = r["checkout_test"], r["in_domain_test"], r["openset_test"]
    sz = r.get("onnx", {}).get("size_mb")
    ms = r.get("onnx", {}).get("cpu_4t_mean_ms")
    print(f"{label:<27} {'V1 Det':<10} {fmt_pct(ck['mAP50']):>9} {fmt_pct(ck['mAP50_95']):>9} {fmt_pct(ck['recall_at_50']):>8} {fmt_pct(ck['precision_at_50']):>8} {fmt_pct(ind['mAP50']):>9} {fmt_pct(ind['small_item_recall_at_50']):>9} {fmt_pct(os_t['mAP50']):>9} {fmt_pct(os_t['recall_at_50']):>8} {fmt_num(sz):>8} {fmt_num(ms):>7}")

for run_id, label, sz_mb in v2_keys:
    r = v2_metrics[run_id]
    ck, ind, os_t = r["checkout_test"], r["in_domain_test"], r["openset_test"]
    ms = float(np.mean(live_latencies[run_id]))
    print(f"{label:<27} {'V2 Det':<10} {fmt_pct(ck['mAP50']):>9} {fmt_pct(ck['mAP50_95']):>9} {fmt_pct(ck['recall_at_50']):>8} {fmt_pct(ck['precision_at_50']):>8} {fmt_pct(ind['mAP50']):>9} {fmt_pct(ind['small_item_recall_at_50']):>9} {fmt_pct(os_t['mAP50']):>9} {fmt_pct(os_t['recall_at_50']):>8} {fmt_num(sz_mb):>8} {fmt_num(ms):>7}")

print(f"*MobileSAM: class-agnostic grid-prompted mask segmenter (1,600 ms on 4 vCPU, docs/specs/recognition-latency.md). V2 CPU ms measured live on {ORT_THREADS}-thread ONNX Runtime.")
"""))

    # ── SECTION 4 ─────────────────────────────────────────────────────────────
    cells.append(md("""
---
## Section 4: Overview of 5 Random End-to-End Test Scenes Visualized

We run the **complete production V2 Detect-then-Embed pipeline** purely in `onnxruntime` CPU:
1. **Detector**: `D2_v2_yolo11s_nc1.onnx` (`640×640`, class-agnostic `nc=1`).
2. **Crop & Preprocess**: Rust-exact **8%-padded crop** → `224×224` aspect-preserving letterbox (`mean=0.5, std=0.5`).
3. **Embedder**: `E7_v2_siglip2_dora_balanced.onnx` (SigLIP2-B/16 + merged DoRA, 768-d L2-normalized embeddings).
4. **Gallery**: All **100 Vietnamese SKUs** (85 seen + 15 open-set, 280 clean enrollment references, max-cosine retrieval per SKU).
5. **Evaluation**: Reproducibly sample **5 random held-out multi-item Vietnamese test scenes** (`random.Random(42).sample(...)`) and visualize every detection color-coded:
   - **Green solid**: Matched GT (`IoU >= 0.5`) AND Top-1 SKU exact match (`✓`)
   - **Red solid**: Matched GT with wrong Top-1 SKU OR False Positive box (`✗`)
   - **Blue dashed**: Missed Ground-Truth item (False Negative)
"""))

    cells.append(code("""
# 4.1 Load E7_v2 SigLIP2 Embedder ONNX & Build 100-SKU Enrollment Reference Gallery
e7_onnx = fetch_hf_file("experiments/E7_v2_siglip2_dora_balanced/E7_v2_siglip2_dora_balanced.onnx")
sess_e7 = make_ort_session(e7_onnx)

# Load class index -> SKU name mapping from data_multiclass.yaml (85 seen SKUs)
mc_yaml = (DATASET_ROOT / "detector" / "data_multiclass.yaml").read_text()
cls_id_to_sku = {}
in_names = False
for line in mc_yaml.splitlines():
    if line.strip() == "names:":
        in_names = True
        continue
    if in_names and ":" in line:
        k, v = line.strip().split(":", 1)
        if k.strip().isdigit():
            cls_id_to_sku[int(k.strip())] = v.strip()

# Build full multi-reference 100-SKU enrollment gallery (all 280 clean refs: 230 seen + 50 open-set)
gallery_skus: list[str] = []
gallery_imgs: list[Image.Image] = []
for split_sub, manifest in [("a1_seen", seen_m), ("a1_openset", os_m)]:
    for r in manifest["references"]:
        p = DATASET_ROOT / "embedder" / split_sub / r["image"]
        gallery_skus.append(r["product_id"])
        gallery_imgs.append(Image.open(p).convert("RGB"))

gallery_embs, gal_ms = embed_crops_siglip2(sess_e7, gallery_imgs, batch_size=16)
unique_skus = sorted(set(gallery_skus))
sku_to_ref_indices = {s: [i for i, g in enumerate(gallery_skus) if g == s] for s in unique_skus}
print(f"Built 100-SKU multi-reference gallery: {len(unique_skus)} SKUs ({len(gallery_skus)} ref vectors), shape={gallery_embs.shape}, embed time={gal_ms/1000:.2f}s ({gal_ms/len(gallery_skus):.1f} ms/ref)")

# Reproducibly sample 5 random held-out multi-item VN test scenes (seed=42)
mc_lbl_dir = DATASET_ROOT / "detector" / "multiclass" / "labels" / "test"
candidates = []
for lbl_p in sorted(mc_lbl_dir.glob("vn_test_*.txt")):
    lines = [l for l in lbl_p.read_text().splitlines() if l.strip()]
    if len(lines) >= 2:
        img_p = det_img_root / "test" / f"{lbl_p.stem}.jpg"
        if img_p.exists():
            candidates.append((img_p, lbl_p))

sampled_5 = random.Random(42).sample(candidates, 5)
print("Sampled 5 random held-out multi-item test scenes (seed=42):", [p.name for p, _ in sampled_5])

# Run End-to-End Detect -> Crop -> Embed -> Retrieve on all 5 scenes
scene_results = []
tot_gt = tot_matched = tot_top1_ok = tot_preds = 0
det_times, emb_times = [], []

for img_p, mc_lbl_p in sampled_5:
    im = Image.open(img_p).convert("RGB")
    gt_raw = load_yolo_boxes(mc_lbl_p, im.width, im.height)
    gt_boxes = np.array([[b[1], b[2], b[3], b[4]] for b in gt_raw], dtype=np.float32)
    gt_skus = [cls_id_to_sku[b[0]] for b in gt_raw]

    pred_boxes, pred_scores, det_ms = run_yolo11_onnx(sess_d2, im, conf_thr=0.25, iou_thr=0.45)
    crops = [crop_with_padding(im, [b[0], b[1], b[2] - b[0], b[3] - b[1]], pad=0.08) for b in pred_boxes]
    q_embs, emb_ms = embed_crops_siglip2(sess_e7, crops, batch_size=16)
    det_times.append(det_ms)
    emb_times.append(emb_ms)

    # Greedy IoU >= 0.5 matching between predicted boxes and GT boxes
    matched_gt = set()
    pred_records = []
    for p_idx in range(len(pred_boxes)):
        sims_raw = q_embs[p_idx] @ gallery_embs.T
        sku_scores = sorted(
            ((float(np.max(sims_raw[idxs])), sku) for sku, idxs in sku_to_ref_indices.items()),
            reverse=True,
        )
        top1_sim, pred_sku = sku_scores[0]
        top2_sim, _ = sku_scores[1]
        margin = top1_sim - top2_sim

        best_iou, best_g = 0.0, -1
        for g_idx in range(len(gt_boxes)):
            if g_idx in matched_gt:
                continue
            iou = box_iou_xyxy(pred_boxes[p_idx], gt_boxes[g_idx])
            if iou >= 0.5 and iou > best_iou:
                best_iou, best_g = iou, g_idx

        if best_g >= 0:
            matched_gt.add(best_g)
            gt_sku = gt_skus[best_g]
            correct = (pred_sku == gt_sku)
            status = "TP_OK" if correct else "TP_WRONG"
        else:
            gt_sku = "(FP)"
            correct = False
            status = "FP"

        pred_records.append({
            "idx": p_idx + 1,
            "box": pred_boxes[p_idx],
            "det_conf": float(pred_scores[p_idx]),
            "pred_sku": pred_sku,
            "gt_sku": gt_sku,
            "sim": top1_sim,
            "margin": margin,
            "status": status,
            "correct": correct,
        })

    missed_gt = [(gt_boxes[g], gt_skus[g]) for g in range(len(gt_boxes)) if g not in matched_gt]
    tot_gt += len(gt_boxes)
    tot_preds += len(pred_boxes)
    tot_matched += len(matched_gt)
    tot_top1_ok += sum(1 for r in pred_records if r["correct"])

    scene_results.append({
        "name": img_p.name,
        "img": im,
        "preds": pred_records,
        "missed": missed_gt,
        "n_gt": len(gt_boxes),
        "n_matched": len(matched_gt),
        "n_correct": sum(1 for r in pred_records if r["correct"]),
        "det_ms": det_ms,
        "emb_ms": emb_ms,
    })

box_recall = tot_matched / max(1, tot_gt)
matched_top1 = tot_top1_ok / max(1, tot_matched)
e2e_prec = tot_top1_ok / max(1, tot_preds)
e2e_rec = tot_top1_ok / max(1, tot_gt)
checkout_f1 = (2 * e2e_prec * e2e_rec / (e2e_prec + e2e_rec)) if (e2e_prec + e2e_rec) > 0 else 0.0
mean_det_ms = float(np.mean(det_times))
mean_emb_ms = float(np.mean(emb_times))
mean_tot_ms = mean_det_ms + mean_emb_ms

print("\\n=== 5 RANDOM E2E TEST SCENES SUMMARY (D2_v2 YOLO11s + E7_v2 SigLIP2 DoRA) ===")
print(f"Box Recall@0.5  : {box_recall*100:.1f}% ({tot_matched}/{tot_gt})")
print(f"Matched Top-1   : {matched_top1*100:.1f}% ({tot_top1_ok}/{tot_matched})")
print(f"Checkout F1     : {checkout_f1*100:.1f}% (P={e2e_prec*100:.1f}%, R={e2e_rec*100:.1f}%)")
print(f"Mean Latency    : {mean_tot_ms:.0f} ms (Det {mean_det_ms:.0f} ms + Emb {mean_emb_ms:.0f} ms, {ORT_THREADS}-thread CPU)")

for sr in scene_results:
    print(f"\\n--- {sr['name']} | GT={sr['n_gt']} Matched={sr['n_matched']} Top1-OK={sr['n_correct']} | Det {sr['det_ms']:.0f}ms + Emb {sr['emb_ms']:.0f}ms ---")
    for r in sr["preds"]:
        mark = "✓" if r["correct"] else "✗"
        print(f"  [{r['idx']}] {mark} Pred={r['pred_sku']:<32} cos={r['sim']:.3f} Δ={r['margin']:+.3f} | GT={r['gt_sku']}")
    for _, gsku in sr["missed"]:
        print(f"  [FN] Missed GT={gsku}")

# 4.2 Render 5-Scene Visual Overview Figure
fig = plt.figure(figsize=(13.8, 15.2), dpi=SAVE_DPI)
gs = fig.add_gridspec(5, 2, width_ratios=[1.16, 1.0], hspace=0.22, wspace=0.06)

banner = (
    f"Section 4 — 5 Random End-to-End Test Scenes (D2_v2 YOLO11s + E7_v2 SigLIP2 DoRA · 100-SKU Gallery)\\n"
    f"Box Recall: {box_recall*100:.1f}% ({tot_matched}/{tot_gt})  ·  "
    f"Matched Top-1: {matched_top1*100:.1f}% ({tot_top1_ok}/{tot_matched})  ·  "
    f"Checkout F1: {checkout_f1*100:.1f}%  ·  "
    f"Mean Latency: {mean_tot_ms:.0f} ms ({mean_det_ms:.0f}ms det + {mean_emb_ms:.0f}ms emb)"
)
fig.suptitle(banner, fontsize=11.8, fontweight="bold", y=0.992,
             bbox=dict(boxstyle="round,pad=0.4", facecolor="#f0fdf4", edgecolor="#16a34a", linewidth=1.2))

for row_i, sr in enumerate(scene_results):
    # Left: Annotated checkout image
    ax_img = fig.add_subplot(gs[row_i, 0])
    ax_img.imshow(sr["img"])
    for r in sr["preds"]:
        x1, y1, x2, y2 = r["box"]
        col = "#16a34a" if r["correct"] else "#dc2626"
        ax_img.add_patch(patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=2.2, edgecolor=col, facecolor="none"))
        tag = f"[{r['idx']}] {pretty_sku(r['pred_sku'], 16)} ({r['sim']:.2f})"
        ax_img.text(x1 + 3, max(16, y1 - 4), tag, color="white", fontsize=7.2, fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.18", facecolor=col, edgecolor="none", alpha=0.9))
    for b_fn, gsku in sr["missed"]:
        x1, y1, x2, y2 = b_fn
        ax_img.add_patch(patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=2.0, linestyle="--", edgecolor="#2563eb", facecolor="none"))
        ax_img.text(x1 + 3, max(16, y1 - 4), f"[FN] {pretty_sku(gsku, 16)}", color="white", fontsize=7.0, fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.16", facecolor="#2563eb", edgecolor="none", alpha=0.88))
    ax_img.set_title(
        f"Scene {row_i+1}: {sr['name']}  |  Matched {sr['n_matched']}/{sr['n_gt']} · Top-1 {sr['n_correct']}/{sr['n_matched']}  |  "
        f"Det {sr['det_ms']:.0f}ms + Emb {sr['emb_ms']:.0f}ms",
        fontsize=9.2, fontweight="bold", loc="left", pad=4,
    )
    ax_img.set_xticks([]); ax_img.set_yticks([])

    # Right: Prediction vs GT breakdown panel
    ax_txt = fig.add_subplot(gs[row_i, 1])
    ax_txt.set_facecolor("#f8fafc")
    ax_txt.set_xlim(0, 1); ax_txt.set_ylim(0, 1)
    ax_txt.set_xticks([]); ax_txt.set_yticks([])
    for spine in ax_txt.spines.values():
        spine.set_edgecolor("#cbd5e1")

    lines = [f"{'#':<4} {'St':<3} {'Predicted SKU':<24} {'cos':>5} {'Δ':>6}  {'Ground Truth SKU'}"]
    lines.append("-" * 74)
    for r in sr["preds"]:
        st = "✓" if r["correct"] else "✗"
        lines.append(f"[{r['idx']:>1}]  {st:<3} {pretty_sku(r['pred_sku'], 23):<24} {r['sim']:>5.2f} {r['margin']:>+6.2f}  {pretty_sku(r['gt_sku'], 23)}")
    for _, gsku in sr["missed"]:
        lines.append(f"[FN] -   {'(missed detection)':<24} {'--':>5} {'--':>6}  {pretty_sku(gsku, 23)}")

    ax_txt.text(0.025, 0.94, "\\n".join(lines), family="monospace", fontsize=7.8, va="top", ha="left", color="#0f172a")
    ax_txt.text(0.025, 0.05, "Legend: Green = GT Matched + Top-1 OK (✓)  |  Red = Wrong Top-1 / FP (✗)  |  Blue dashed = Missed FN",
                fontsize=7.3, color="#475569", style="italic")

plt.subplots_adjust(top=0.935, bottom=0.02, left=0.02, right=0.98)
out_04 = CHARTS_OUT / "04_e2e_5_random_test_overview.png"
save_and_display_fig(fig, out_path=out_04, max_colors=256)
print(f"Saved Section 4 5-scene E2E overview -> {out_04} ({out_04.stat().st_size / 1024:.1f} KB)")
"""))

    # ── SECTION 5: Preserved Colab GPU Training Reference ─────────────────────
    cells.append(md("""
---
## Section 5: Reproducible Colab GPU Training & Benchmark Reference

The cells below preserve the original Google Colab GPU training & evaluation pipeline (`Track A` Detector, `Track B` Embedder, `Track C` End-to-End, and comparison charts).
- By default `RUN_COLAB_TRAINING = False` so this notebook executes end-to-end on CPU for the visual walkthrough.
- To re-train all models from scratch on a Google Colab T4/L4 GPU runtime, flip `RUN_COLAB_TRAINING = True` below.
"""))

    cells.append(code("""
RUN_COLAB_TRAINING = False  # Set True on Google Colab GPU runtime to execute full training

if RUN_COLAB_TRAINING:
    import subprocess, torch
    print("Python:", sys.version.split()[0])
    print("PyTorch:", torch.__version__, "| CUDA available:", torch.cuda.is_available())
    if torch.cuda.is_available():
        print("GPU:", torch.cuda.get_device_name(0), "| VRAM:", round(torch.cuda.get_device_properties(0).total_memory / 1e9, 1), "GB")
else:
    print("Colab GPU training skipped (RUN_COLAB_TRAINING=False). Reference Colab T4 run: PyTorch 2.14.1+cu130, Tesla T4 15.4 GB VRAM.")
"""))

    cells.append(code("""
# Colab GPU Training Commands (Track A Detector, Track B Embedder, Track C End-to-End, Charts)
if RUN_COLAB_TRAINING:
    import subprocess
    WORK_ROOT = Path("/content/orca/taphoa_colab_bundle")
    TRAIN_DIR = WORK_ROOT / "train"
    RESULTS_DIR = WORK_ROOT / "results"
    CHARTS_DIR = WORK_ROOT / "charts"
    DS_TRAIN = WORK_ROOT / "final_dataset_v2"

    # 1) Install pinned ML dependencies
    subprocess.run([
        sys.executable, "-m", "pip", "install", "-q",
        "ultralytics==8.3.96", "transformers==4.51.3", "peft==0.15.1",
        "pytorch-metric-learning==2.8.1", "albumentations==2.0.5",
        "onnx==1.17.0", "onnxslim==0.1.48", "onnxruntime==1.23.2",
        "scikit-learn==1.6.1", "timm==1.0.15", "matplotlib", "seaborn",
    ], check=True)

    env = {**os.environ, "PYTHONPATH": str(TRAIN_DIR)}
    # 2) Track A: Product Detector Experiments (D0, D1, D2, D3 RT-DETR) & ONNX Export
    subprocess.run([
        sys.executable, str(TRAIN_DIR / "run_detector_experiments.py"),
        "--dataset-root", str(DS_TRAIN), "--work-dir", str(WORK_ROOT / "work/detector"),
        "--results-dir", str(RESULTS_DIR), "--epochs-stage1", "20", "--epochs-stage2", "10",
        "--epochs-d4", "20", "--batch-size", "32", "--seed", "42",
    ], env=env, check=True)

    # 3) Track B: Product Embedder Experiments (E0..E7 SigLIP2 DoRA) & ONNX Parity Gate
    subprocess.run([
        sys.executable, str(TRAIN_DIR / "run_embedder_experiments.py"),
        "--dataset-root", str(DS_TRAIN), "--work-dir", str(WORK_ROOT / "work/embedder"),
        "--results-dir", str(RESULTS_DIR), "--epochs", "12", "--batches-per-epoch", "75", "--seed", "42",
    ], env=env, check=True)

    # 4) Track C: End-to-End Detect-then-Embed Evaluation & Comparison Charts
    subprocess.run([
        sys.executable, str(TRAIN_DIR / "run_end_to_end_eval.py"),
        "--dataset-root", str(DS_TRAIN), "--results-dir", str(RESULTS_DIR), "--seed", "42",
    ], env=env, check=True)
    subprocess.run([
        sys.executable, str(TRAIN_DIR / "generate_comparison_charts.py"),
        "--results-dir", str(RESULTS_DIR), "--out-dir", str(CHARTS_DIR),
    ], env=env, check=True)
else:
    print("Reference Training Summary (V2 Best Models on HF datamonsterr/taphoa-vn-recognition-models):")
    print("  - Detector : D2_v2_yolo11s_nc1 -> Checkout mAP50=98.9%, mAP50-95=94.7%, Recall=98.6%, Open-Set Recall=95.2%")
    print("  - Embedder : E7_v2_siglip2_dora_balanced -> Seen@1=99.85%, Lookalike@1=99.84%, OpenSet@1=100.0%, AUROC=99.78%")
"""))

    nb.cells = cells
    return nb


def main() -> None:
    nb = build_notebook()
    NOTEBOOK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with NOTEBOOK_PATH.open("w", encoding="utf-8") as f:
        nbf.write(nb, f)
    print(f"Wrote {NOTEBOOK_PATH} ({len(nb.cells)} cells)")


if __name__ == "__main__":
    main()
