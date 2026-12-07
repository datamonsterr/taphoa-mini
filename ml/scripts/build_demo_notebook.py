#!/usr/bin/env python3
"""Build and optionally execute the V2 Best Model 10-Example Showcase Notebook.

Generates `ml/notebooks/taphoa_best_model_demo_10_examples.ipynb`, a self-contained,
Colab-ready, zero-PyTorch ONNX Runtime showcase of:
  - Detector: D2_v2_yolo11s_nc1.onnx (optional fast switch: D1_v2_yolo11n_nc1.onnx)
  - Embedder: E7_v2_siglip2_dora_balanced.onnx (768-d pooled, opset 17)
"""

from __future__ import annotations

import argparse
from pathlib import Path

import nbformat as nbf


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NOTEBOOK = REPO_ROOT / "ml" / "notebooks" / "taphoa_best_model_demo_10_examples.ipynb"


CURATED_EXAMPLES = [
    {
        "idx": 1,
        "title": "Example 1 — Multi-Item VN Checkout (Beverages, Noodles & Snacks)",
        "tag": "Seen Test · Iconic Basket",
        "split": "test",
        "stem": "vn_test_0087",
        "note": "5 classic Vietnamese convenience-store staples (Hảo Hảo, Sting Vàng, Tea+ Oolong, Xylitol, Chacheer).",
    },
    {
        "idx": 2,
        "title": "Example 2 — Multi-Item VN Checkout (Condiments, Sauces & Household)",
        "tag": "Seen Test · Condiments & Household",
        "split": "test",
        "stem": "vn_test_0014",
        "note": "4 pantry & household items (Nam Ngư fish sauce, Ông Thọ condensed milk, Energizer AA, Dầu Gió Xanh).",
    },
    {
        "idx": 3,
        "title": "Example 3 — Crowded Checkout Basket with Overlap (7 Items)",
        "tag": "Seen Test · Crowded & Overlapping",
        "split": "test",
        "stem": "vn_test_0145",
        "note": "7 diverse SKUs packed closely on the counter with box overlap (cooking oil, sausage, candy, soda, snacks, canned fish).",
    },
    {
        "idx": 4,
        "title": "Example 4 — Challenging Low-Light / Dark Counter Scene",
        "tag": "Seen Test · Low-Light Counter",
        "split": "test",
        "stem": "vn_test_0058",
        "note": "Low-brightness checkout counter (mean luminance ~72/255) with 5 mixed beverages, milk, noodles, and canned fish.",
    },
    {
        "idx": 5,
        "title": "Example 5 — Singular (1-Object) Quick Checkout Scan",
        "tag": "Seen Test · Single-Item Scan",
        "split": "test",
        "stem": "vn_test_0021",
        "note": "Single-item quick scan (Sữa Milo 180ml) verifying zero false-positive detections and high cosine margin.",
    },
    {
        "idx": 6,
        "title": "Example 6 — Hard VN Look-Alikes #1 (Fish Sauce Trio: Chin-Su vs Nam Ngư 750ml vs Đệ Nhị 900ml)",
        "tag": "Hard Look-Alike · Fish Sauce Family",
        "split": "test",
        "stem": "vn_test_0137",
        "note": "All 3 fine-grained Vietnamese fish sauce bottles in the same checkout basket — tests DoRA + Balanced SubCenter ArcFace discrimination.",
    },
    {
        "idx": 7,
        "title": "Example 7 — Hard VN Look-Alikes #2 (Pepsi Original vs Pepsi Black + Milk & Beer)",
        "tag": "Hard Look-Alike · Cola Can Family",
        "split": "test",
        "stem": "vn_test_0084",
        "note": "Pepsi Original vs Pepsi Black 320ml cans side-by-side with TH True Milk and Bia 333.",
    },
    {
        "idx": 8,
        "title": "Example 8 — Real-World RPC Asian Retail Checkout Tray",
        "tag": "Real-World Photo · RPC Checkout",
        "split": "rpc",
        "stem": "rpc_checkout_scenes_val_00045",
        "note": "Real camera photograph from the RPC retail checkout benchmark — class-agnostic detection + nearest VN catalog retrieval.",
    },
    {
        "idx": 9,
        "title": "Example 9 — Open-Set Unseen SKUs #1 (Zero Training Exposures: Beverages, Noodles & Bakery)",
        "tag": "Open-Set · 15 Held-Out Unseen SKUs",
        "split": "openset",
        "stem": "vn_openset_0052",
        "note": "4 SKUs completely held out from training (Bia Saigon Special, Hảo Hảo Mì Xào, 7Up, Bánh Mì Kinh Đô) matched purely via enrollment photos.",
    },
    {
        "idx": 10,
        "title": "Example 10 — Open-Set Unseen SKUs #2 (Zero Training Exposures: Seasoning Look-Alike Trio)",
        "tag": "Open-Set · Unseen Look-Alikes",
        "split": "openset",
        "stem": "vn_openset_0002",
        "note": "3 unseen Vietnamese seasoning pouches (Aji-Ngon, Ajinomoto, Knorr) never seen during training — zero-shot retrieval from 100-SKU gallery.",
    },
]


CELL_1_MD = """\
# Tạp Hóa Mini — Best V2 Detector + Embedder Live Showcase (10 Curated Examples)

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/datamonsterr/taphoa-mini/blob/main/ml/notebooks/taphoa_best_model_demo_10_examples.ipynb)

This self-contained, **zero-PyTorch** notebook runs our production **V2 ONNX models** live from HuggingFace Hub using pure `onnxruntime` + `numpy`, matching the exact Rust preprocessing contract in `apps/backend/crates/recognition/` (`crop.rs` + `embed.rs`).

### Best V2 Model Lineup ([`datamonsterr/taphoa-vn-recognition-models`](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models))

| Stage | Model Artifact | Architecture / Contract | Key V2 Benchmark Metrics |
| :--- | :--- | :--- | :--- |
| **Detector (Default)** | `experiments/D2_v2_yolo11s_nc1/D2_v2_yolo11s_nc1.onnx` | YOLO11s (`nc=1` class-agnostic, 640×640, `[1, 5, 8400]`) | Checkout **mAP50 = 98.92%**, **mAP50-95 = 94.67%**, Recall **98.64%**, Open-set mAP50 **94.33%** |
| **Detector (Fast Switch)** | `experiments/D1_v2_yolo11n_nc1/D1_v2_yolo11n_nc1.onnx` | YOLO11n (`nc=1` class-agnostic, 640×640, `[1, 5, 8400]`) | Checkout **mAP50 = 98.86%**, **mAP50-95 = 93.69%**, Recall **98.64%**, Open-set mAP50 **94.13%** |
| **Embedder (Best V2)** | `experiments/E7_v2_siglip2_dora_balanced/E7_v2_siglip2_dora_balanced.onnx` | SigLIP2-B/16-224 + DoRA (`r=16`), 768-d pooled, opset 17 | Seen Top-1 **99.85%**, Look-Alike Top-1 **99.84%**, Open-Set Top-1 **100.0%**, Unknown AUROC **99.78%** |

- **Dataset**: [`datamonsterr/taphoa-vn-100sku-dataset`](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset) (85 seen SKUs + 15 held-out open-set SKUs + real RPC checkout trays).
- **What's below**: End-to-end detection + 100-SKU gallery retrieval across **10 curated real test scenes** (multi-item baskets, crowded overlap, low light, single item, hard Vietnamese look-alikes, real RPC tray, and zero-shot open-set unseen SKUs), plus a combined **2×5 summary contact sheet**.
"""


CELL_2_CODE = """\
# Cell 2 — Lightweight Zero-PyTorch Setup & Dataset Resolution (Local or Google Colab)
import io
import json
import os
import subprocess
import sys
import tarfile
import warnings
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
warnings.filterwarnings("ignore", message="IProgress not found")

IN_COLAB = "google.colab" in sys.modules
if IN_COLAB:
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "-q", "onnxruntime", "huggingface_hub", "pillow", "numpy", "matplotlib"]
    )

from IPython.display import Image as IPyImage, display
import matplotlib
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from PIL import Image

# Clean typography supporting Vietnamese diacritics
plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "axes.edgecolor": "#cbd5e1",
    "figure.facecolor": "white",
})

MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
MODEL_CACHE_DIR = Path.home() / ".cache" / "taphoa-demo-models"
MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Locate repository root (if running locally inside the repo)
CWD = Path.cwd().resolve()
REPO_ROOT = None
for cand in [CWD, CWD.parent, CWD.parent.parent]:
    if (cand / "ml" / "data" / "catalog_100_vn_skus.json").exists():
        REPO_ROOT = cand
        break

# Locate V2 dataset locally, or fetch V2 archives from HuggingFace Hub on Colab
LOCAL_DATASET = Path("/home/dat/.cache/taphoa-ml/final_dataset_v2")
if LOCAL_DATASET.exists() and (LOCAL_DATASET / "detector").exists():
    DATA_ROOT = LOCAL_DATASET
    print(f"Using local V2 dataset: {DATA_ROOT}")
else:
    DATA_ROOT = Path("/content/taphoa_v2_data") if IN_COLAB else (Path.home() / ".cache" / "taphoa-demo-data")
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    if not (DATA_ROOT / "detector").exists():
        print("Downloading v2/detector_v2.tar.gz from HuggingFace Hub...")
        det_tar = hf_hub_download(DATASET_REPO, "v2/detector_v2.tar.gz", repo_type="dataset")
        with tarfile.open(det_tar, "r:gz") as tf:
            tf.extractall(DATA_ROOT)
    if not (DATA_ROOT / "embedder").exists():
        print("Downloading v2/embedder_v2.tar.gz from HuggingFace Hub...")
        emb_tar = hf_hub_download(DATASET_REPO, "v2/embedder_v2.tar.gz", repo_type="dataset")
        with tarfile.open(emb_tar, "r:gz") as tf:
            tf.extractall(DATA_ROOT)
    if not (DATA_ROOT / "sku_splits.json").exists():
        sp = hf_hub_download(DATASET_REPO, "v2/sku_splits.json", repo_type="dataset")
        (DATA_ROOT / "sku_splits.json").write_bytes(Path(sp).read_bytes())
    print(f"Prepared V2 dataset from HuggingFace Hub: {DATA_ROOT}")

# Load 100-SKU Vietnamese catalog metadata
if REPO_ROOT is not None:
    CATALOG_PATH = REPO_ROOT / "ml" / "data" / "catalog_100_vn_skus.json"
else:
    CATALOG_PATH = Path(hf_hub_download(DATASET_REPO, "catalog_100_vn_skus.json", repo_type="dataset"))

CATALOG_DATA = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
SKU_META = {s["id"]: s for s in CATALOG_DATA["skus"]}
SKU_SPLITS = json.loads((DATA_ROOT / "sku_splits.json").read_text(encoding="utf-8"))
SEEN_SKUS = set(SKU_SPLITS["seen_skus"])
OPENSET_SKUS = set(SKU_SPLITS["openset_skus"])

# Parse multiclass YOLO class-id -> product_id mapping (for vn_test ground truth)
MULTICLASS_NAMES = {}
in_names = False
for line in (DATA_ROOT / "detector" / "data_multiclass.yaml").read_text(encoding="utf-8").splitlines():
    if line.strip() == "names:":
        in_names = True
        continue
    if in_names and ":" in line:
        k, v = line.strip().split(":", 1)
        MULTICLASS_NAMES[int(k.strip())] = v.strip()

# Load open-set ground-truth boxes from openset_eval.json
OPENSET_EVAL = json.loads((DATA_ROOT / "embedder" / "a1_openset" / "openset_eval.json").read_text(encoding="utf-8"))
OPENSET_GT_BY_STEM = {}
for q in OPENSET_EVAL["queries"]:
    stem = Path(q["image"]).stem
    x, y, w, h = q["bbox"]
    OPENSET_GT_BY_STEM.setdefault(stem, []).append({"sku": q["product_id"], "box": [x, y, x + w, y + h]})

print(f"Loaded catalog: {len(SKU_META)} SKUs ({len(SEEN_SKUS)} seen + {len(OPENSET_SKUS)} open-set)")
print(f"ONNX Runtime: {ort.__version__} | Available providers: {ort.get_available_providers()}")
"""


CELL_3_CODE = """\
# Cell 3 — Download & Load Best V2 ONNX Models from HuggingFace Hub
DETECTOR_VARIANT = "D2"  # "D2" = YOLO11s (best accuracy), "D1" = YOLO11n (ultra-fast)

DETECTOR_FILES = {
    "D2": "experiments/D2_v2_yolo11s_nc1/D2_v2_yolo11s_nc1.onnx",
    "D1": "experiments/D1_v2_yolo11n_nc1/D1_v2_yolo11n_nc1.onnx",
}
EMBEDDER_FILE = "experiments/E7_v2_siglip2_dora_balanced/E7_v2_siglip2_dora_balanced.onnx"

det_path = hf_hub_download(MODEL_REPO, DETECTOR_FILES[DETECTOR_VARIANT], cache_dir=str(MODEL_CACHE_DIR))
emb_path = hf_hub_download(MODEL_REPO, EMBEDDER_FILE, cache_dir=str(MODEL_CACHE_DIR))

sess_opts = ort.SessionOptions()
sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
sess_opts.intra_op_num_threads = min(4, os.cpu_count() or 4)
sess_opts.inter_op_num_threads = 1

det_sess = ort.InferenceSession(det_path, sess_options=sess_opts, providers=["CPUExecutionProvider"])
emb_sess = ort.InferenceSession(emb_path, sess_options=sess_opts, providers=["CPUExecutionProvider"])

DET_INPUT_NAME = det_sess.get_inputs()[0].name
DET_OUTPUT_NAME = det_sess.get_outputs()[0].name
EMB_INPUT_NAME = emb_sess.get_inputs()[0].name
EMB_OUTPUT_NAME = emb_sess.get_outputs()[0].name

print(f"Detector ({DETECTOR_VARIANT}): {Path(det_path).name} ({os.path.getsize(det_path)/1e6:.1f} MB)")
print(f"  IN : {DET_INPUT_NAME} {det_sess.get_inputs()[0].shape} -> OUT: {DET_OUTPUT_NAME} {det_sess.get_outputs()[0].shape}")
print(f"Embedder (E7): {Path(emb_path).name} ({os.path.getsize(emb_path)/1e6:.1f} MB)")
print(f"  IN : {EMB_INPUT_NAME} {emb_sess.get_inputs()[0].shape} -> OUT: {EMB_OUTPUT_NAME} {emb_sess.get_outputs()[0].shape}")
"""


CELL_4_CODE = """\
# Cell 4 — Pure ONNX Runtime + NumPy Inference Pipeline (Exact Rust `crop.rs` + `embed.rs` Contract)
import time


def short_vi_name(sku_id: str, max_len: int = 28) -> str:
    meta = SKU_META.get(sku_id)
    name = meta["name_vi"] if meta else sku_id
    # Strip verbose prefixes for compact box labels
    for prefix in ("Nước ngọt ", "Nước tăng lực ", "Nước mắm ", "Nước tương ", "Mì ăn liền ", "Bánh ", "Kẹo ", "Sữa tươi ", "Sữa "):
        if name.startswith(prefix) and len(name) > max_len:
            name = name[len(prefix):]
            break
    return name if len(name) <= max_len else name[: max_len - 1] + "…"


def letterbox_yolo(img: Image.Image, side: int = 640):
    \"\"\"YOLO 640x640 aspect-preserving letterbox with gray (114, 114, 114) padding.\"\"\"
    w, h = img.size
    scale = min(side / w, side / h)
    nw, nh = int(round(w * scale)), int(round(h * scale))
    resized = img.resize((nw, nh), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (side, side), (114, 114, 114))
    pad_x = (side - nw) // 2
    pad_y = (side - nh) // 2
    canvas.paste(resized, (pad_x, pad_y))
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    tensor = np.transpose(arr, (2, 0, 1))[None, ...]  # [1, 3, 640, 640]
    return np.ascontiguousarray(tensor), scale, pad_x, pad_y


def box_iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float32)
    xa1 = np.maximum(boxes_a[:, None, 0], boxes_b[None, :, 0])
    ya1 = np.maximum(boxes_a[:, None, 1], boxes_b[None, :, 1])
    xa2 = np.minimum(boxes_a[:, None, 2], boxes_b[None, :, 2])
    ya2 = np.minimum(boxes_a[:, None, 3], boxes_b[None, :, 3])
    inter = np.maximum(0.0, xa2 - xa1) * np.maximum(0.0, ya2 - ya1)
    area_a = np.maximum(0.0, boxes_a[:, 2] - boxes_a[:, 0]) * np.maximum(0.0, boxes_a[:, 3] - boxes_a[:, 1])
    area_b = np.maximum(0.0, boxes_b[:, 2] - boxes_b[:, 0]) * np.maximum(0.0, boxes_b[:, 3] - boxes_b[:, 1])
    union = area_a[:, None] + area_b[None, :] - inter
    return np.where(union > 0, inter / union, 0.0)


def nms_numpy(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.55) -> list[int]:
    order = np.argsort(-scores)
    keep = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        ious = box_iou_matrix(boxes[i : i + 1], boxes[order[1:]])[0]
        order = order[1:][ious <= iou_thresh]
    return keep


def detect_items(img: Image.Image, conf_thresh: float = 0.25, iou_thresh: float = 0.55):
    \"\"\"Run YOLO11 nc=1 ONNX detector and decode [1, 5, 8400] output.\"\"\"
    tensor, scale, pad_x, pad_y = letterbox_yolo(img, side=640)
    t0 = time.perf_counter()
    raw = det_sess.run([DET_OUTPUT_NAME], {DET_INPUT_NAME: tensor})[0]
    det_ms = (time.perf_counter() - t0) * 1000.0

    preds = raw[0].T  # [8400, 5] -> cx, cy, w, h, conf
    confs = preds[:, 4]
    mask = confs >= conf_thresh
    if not np.any(mask):
        return [], det_ms

    preds = preds[mask]
    confs = confs[mask]
    cx, cy, bw, bh = preds[:, 0], preds[:, 1], preds[:, 2], preds[:, 3]
    x1 = np.clip((cx - bw / 2.0 - pad_x) / scale, 0.0, img.width)
    y1 = np.clip((cy - bh / 2.0 - pad_y) / scale, 0.0, img.height)
    x2 = np.clip((cx + bw / 2.0 - pad_x) / scale, 0.0, img.width)
    y2 = np.clip((cy + bh / 2.0 - pad_y) / scale, 0.0, img.height)
    boxes = np.stack([x1, y1, x2, y2], axis=1)

    keep = nms_numpy(boxes, confs, iou_thresh=iou_thresh)
    # Sort detections left-to-right, top-to-bottom for clean visual numbering [1], [2], ...
    dets = [{"box": boxes[i].tolist(), "conf": float(confs[i])} for i in keep]
    dets.sort(key=lambda d: (round(d["box"][1] / 120.0), d["box"][0]))
    return dets, det_ms


def crop_with_padding(img: Image.Image, box_xyxy: list[float], pad: float = 0.08) -> Image.Image:
    \"\"\"Exact match to `apps/backend/crates/recognition/src/crop.rs::crop_with_padding`.\"\"\"
    x1, y1, x2, y2 = box_xyxy
    bw, bh = x2 - x1, y2 - y1
    px0 = int(max(0, np.floor(x1 - bw * pad)))
    py0 = int(max(0, np.floor(y1 - bh * pad)))
    px1 = int(min(img.width, np.ceil(x2 + bw * pad)))
    py1 = int(min(img.height, np.ceil(y2 + bh * pad)))
    return img.crop((px0, py0, max(px0 + 1, px1), max(py0 + 1, py1)))


def preprocess_siglip2(crop: Image.Image, side: int = 224) -> np.ndarray:
    \"\"\"Exact match to `crop.rs::normalize_with_stats` + `embed.rs::ModelSpec::siglip2()`.\"\"\"
    # Letterbox onto rounded mean=(0.5, 0.5, 0.5) -> RGB (128, 128, 128)
    w, h = crop.size
    scale = side / max(w, h, 1)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    resized = crop.resize((nw, nh), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (side, side), (128, 128, 128))
    canvas.paste(resized, ((side - nw) // 2, (side - nh) // 2))
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    arr = (arr - 0.5) / 0.5
    return np.transpose(arr, (2, 0, 1))  # [3, 224, 224]


def embed_crops(crops: list[Image.Image], batch_size: int = 16):
    \"\"\"Batched ONNX inference on E7 SigLIP2-DoRA -> L2-normalized 768-d vectors.\"\"\"
    if not crops:
        return np.zeros((0, 768), dtype=np.float32), 0.0
    tensors = np.stack([preprocess_siglip2(c) for c in crops], axis=0).astype(np.float32)
    outs = []
    t0 = time.perf_counter()
    for start in range(0, len(tensors), batch_size):
        batch = np.ascontiguousarray(tensors[start : start + batch_size])
        out = emb_sess.run([EMB_OUTPUT_NAME], {EMB_INPUT_NAME: batch})[0]
        outs.append(out)
    emb_ms = (time.perf_counter() - t0) * 1000.0
    embs = np.concatenate(outs, axis=0)
    norms = np.linalg.norm(embs, axis=1, keepdims=True)
    embs = embs / np.maximum(norms, 1e-12)
    return embs.astype(np.float32), emb_ms


def match_gallery(embs: np.ndarray, gallery_embs: np.ndarray, gallery_skus: list[str], top_k: int = 3):
    \"\"\"Max-cosine aggregation per SKU across the 100-SKU enrollment gallery.\"\"\"
    if len(embs) == 0:
        return []
    sims = embs @ gallery_embs.T  # [N_det, N_ref]
    sku_to_indices = {}
    for idx, sku in enumerate(gallery_skus):
        sku_to_indices.setdefault(sku, []).append(idx)
    unique_skus = list(sku_to_indices.keys())

    results = []
    for row in sims:
        sku_scores = [(sku, float(np.max(row[idxs]))) for sku, idxs in sku_to_indices.items()]
        sku_scores.sort(key=lambda x: -x[1])
        top = sku_scores[:top_k]
        margin = top[0][1] - top[1][1] if len(top) >= 2 else top[0][1]
        results.append({"top_k": top, "margin": margin})
    return results


def load_scene_and_gt(split: str, stem: str):
    if split == "openset":
        img_path = DATA_ROOT / "detector" / "images" / "openset_test" / f"{stem}.jpg"
        img = Image.open(img_path).convert("RGB")
        gt_items = OPENSET_GT_BY_STEM.get(stem, [])
        return img, gt_items, True
    elif split == "rpc":
        img_path = DATA_ROOT / "detector" / "images" / "test" / f"{stem}.jpg"
        img = Image.open(img_path).convert("RGB")
        # RPC has class-agnostic GT boxes (no VN SKU IDs)
        lbl_path = DATA_ROOT / "detector" / "labels" / "test" / f"{stem}.txt"
        gt_items = []
        if lbl_path.exists():
            for line in lbl_path.read_text().splitlines():
                parts = line.strip().split()
                if len(parts) == 5:
                    cx, cy, bw, bh = map(float, parts[1:5])
                    gt_items.append({
                        "sku": None,
                        "box": [(cx - bw / 2) * img.width, (cy - bh / 2) * img.height, (cx + bw / 2) * img.width, (cy + bh / 2) * img.height],
                    })
        return img, gt_items, False
    else:
        img_path = DATA_ROOT / "detector" / "images" / "test" / f"{stem}.jpg"
        img = Image.open(img_path).convert("RGB")
        lbl_path = DATA_ROOT / "detector" / "multiclass" / "labels" / "test" / f"{stem}.txt"
        gt_items = []
        for line in lbl_path.read_text().splitlines():
            parts = line.strip().split()
            if len(parts) == 5:
                cid = int(parts[0])
                cx, cy, bw, bh = map(float, parts[1:5])
                gt_items.append({
                    "sku": MULTICLASS_NAMES[cid],
                    "box": [(cx - bw / 2) * img.width, (cy - bh / 2) * img.height, (cx + bw / 2) * img.width, (cy + bh / 2) * img.height],
                })
        return img, gt_items, True


def match_dets_to_gt(dets: list[dict], gt_items: list[dict], iou_thresh: float = 0.45):
    \"\"\"Greedy 1-to-1 IoU matching between detections and GT boxes.\"\"\"
    det_boxes = np.array([d["box"] for d in dets], dtype=np.float32) if dets else np.zeros((0, 4), dtype=np.float32)
    gt_boxes = np.array([g["box"] for g in gt_items], dtype=np.float32) if gt_items else np.zeros((0, 4), dtype=np.float32)
    ious = box_iou_matrix(det_boxes, gt_boxes)

    # Match in descending IoU order
    matched_gt_for_det = [None] * len(dets)
    used_gt = set()
    pairs = []
    for di in range(len(dets)):
        for gi in range(len(gt_items)):
            if ious[di, gi] >= iou_thresh:
                pairs.append((float(ious[di, gi]), di, gi))
    pairs.sort(key=lambda x: -x[0])
    for iou_val, di, gi in pairs:
        if matched_gt_for_det[di] is None and gi not in used_gt:
            matched_gt_for_det[di] = (gi, iou_val)
            used_gt.add(gi)
    return matched_gt_for_det


def draw_annotated_scene(ax, img: Image.Image, items: list[dict], compact: bool = False):
    \"\"\"Draw annotated bounding boxes onto a matplotlib Axes.\"\"\"
    ax.imshow(img)
    ax.set_xticks([])
    ax.set_yticks([])
    color_map = {"correct": "#16a34a", "unlabeled": "#ea580c", "wrong": "#dc2626"}
    lw = 1.8 if compact else 2.6
    fs = 7.0 if compact else 8.2

    for item in items:
        x1, y1, x2, y2 = item["box"]
        color = color_map[item["status"]]
        rect = patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=lw, edgecolor=color, facecolor="none")
        ax.add_patch(rect)
        top1_sku, top1_cos = item["top_k"][0]
        if compact:
            label = f"[{item['num']}]"
        else:
            label = f"[{item['num']}] {short_vi_name(top1_sku, 22)} ({top1_cos:.2f})"
        ty = max(6, y1 - 4)
        va = "bottom" if y1 > 26 else "top"
        if va == "top":
            ty = y1 + 4
        ax.text(
            x1 + 2,
            ty,
            label,
            color="white",
            fontsize=fs,
            fontweight="bold",
            va=va,
            ha="left",
            bbox=dict(boxstyle="round,pad=0.22", facecolor=color, edgecolor="none", alpha=0.90),
        )


RESULTS = []


def showcase_example(idx: int, title: str, tag: str, split: str, stem: str, note: str):
    \"\"\"Run full E2E pipeline on one scene, render 2-panel visual, print Top-3 table, and record metrics.\"\"\"
    img, gt_items, has_sku_gt = load_scene_and_gt(split, stem)
    dets, det_ms = detect_items(img, conf_thresh=0.25, iou_thresh=0.55)
    crops = [crop_with_padding(img, d["box"], pad=0.08) for d in dets]
    embs, emb_ms = embed_crops(crops)
    matches = match_gallery(embs, GALLERY_EMBS, GALLERY_SKUS, top_k=3)
    gt_links = match_dets_to_gt(dets, gt_items, iou_thresh=0.45)

    items = []
    n_correct = 0
    n_gt_matched = 0
    for i, (det, crop, m, gl) in enumerate(zip(dets, crops, matches, gt_links), start=1):
        top1_sku, top1_cos = m["top_k"][0]
        if not has_sku_gt:
            status = "unlabeled"
            gt_sku = None
            gt_iou = gl[1] if gl is not None else 0.0
            if gl is not None:
                n_gt_matched += 1
        elif gl is not None:
            gi, gt_iou = gl
            gt_sku = gt_items[gi]["sku"]
            n_gt_matched += 1
            if top1_sku == gt_sku:
                status = "correct"
                n_correct += 1
            else:
                status = "wrong"
        else:
            status = "wrong"
            gt_sku = None
            gt_iou = 0.0
        items.append({
            "num": i,
            "box": det["box"],
            "det_conf": det["conf"],
            "crop": crop,
            "top_k": m["top_k"],
            "margin": m["margin"],
            "gt_sku": gt_sku,
            "gt_iou": gt_iou,
            "status": status,
        })

    n_gt = len(gt_items)
    total_ms = det_ms + emb_ms
    mean_cos = float(np.mean([it["top_k"][0][1] for it in items])) if items else 0.0
    mean_margin = float(np.mean([it["margin"] for it in items])) if items else 0.0

    # --- Render 2-panel figure ---
    n_rows = max(len(items), 1)
    fig_h = max(5.6, min(8.2, 1.3 + 0.92 * n_rows))
    fig = plt.figure(figsize=(14.5, fig_h), dpi=115)
    outer = fig.add_gridspec(1, 2, width_ratios=[1.12, 1.0], wspace=0.06)

    # Left panel: annotated checkout scene
    ax_img = fig.add_subplot(outer[0, 0])
    draw_annotated_scene(ax_img, img, items, compact=False)
    if has_sku_gt:
        score_str = f"Top-1: {n_correct}/{n_gt} ({100.0 * n_correct / max(n_gt, 1):.0f}%)"
    else:
        score_str = f"Detected: {len(items)} items (GT boxes: {n_gt})"
    ax_img.set_title(
        f"{tag}  |  {stem}.jpg\\n{score_str}  ·  Det {det_ms:.0f} ms + Emb {emb_ms:.0f} ms = {total_ms:.0f} ms",
        fontsize=9.5,
        fontweight="bold",
        pad=8,
        color="#0f172a",
    )

    # Right panel: cropped thumbnails + Top-1 / Top-2 / Top-3 + GT status
    right_gs = outer[0, 1].subgridspec(n_rows + 1, 2, width_ratios=[0.22, 0.78], height_ratios=[0.38] + [1.0] * n_rows, hspace=0.22, wspace=0.06)

    ax_hdr = fig.add_subplot(right_gs[0, :])
    ax_hdr.axis("off")
    hdr_txt = (
        f"Per-Item 100-SKU Gallery Predictions  |  Mean cos={mean_cos:.3f}  ·  Mean margin=+{mean_margin:.3f}"
    )
    ax_hdr.text(0.0, 0.35, hdr_txt, fontsize=9.2, fontweight="bold", color="#1e293b", va="center")
    ax_hdr.plot([0, 1], [0.02, 0.02], color="#cbd5e1", lw=1.0, transform=ax_hdr.transAxes)

    color_map = {"correct": "#16a34a", "unlabeled": "#ea580c", "wrong": "#dc2626"}
    for r, it in enumerate(items, start=1):
        ax_thumb = fig.add_subplot(right_gs[r, 0])
        ax_thumb.imshow(it["crop"])
        ax_thumb.set_xticks([])
        ax_thumb.set_yticks([])
        c = color_map[it["status"]]
        for sp in ax_thumb.spines.values():
            sp.set_edgecolor(c)
            sp.set_linewidth(2.2)
        ax_thumb.text(
            0.04, 0.96, f"[{it['num']}]", transform=ax_thumb.transAxes,
            fontsize=8.0, fontweight="bold", color="white", va="top", ha="left",
            bbox=dict(boxstyle="round,pad=0.16", facecolor=c, edgecolor="none", alpha=0.92),
        )

        ax_txt = fig.add_subplot(right_gs[r, 1])
        ax_txt.axis("off")
        t1_sku, t1_cos = it["top_k"][0]
        t2_sku, t2_cos = it["top_k"][1] if len(it["top_k"]) > 1 else ("-", 0.0)
        t3_sku, t3_cos = it["top_k"][2] if len(it["top_k"]) > 2 else ("-", 0.0)

        line1 = f"[{it['num']}] {short_vi_name(t1_sku, 34)}  (cos={t1_cos:.3f}, Δ=+{it['margin']:.3f}, det={it['det_conf']:.2f})"
        line2 = f"     #2 {short_vi_name(t2_sku, 24)} ({t2_cos:.3f})   |   #3 {short_vi_name(t3_sku, 22)} ({t3_cos:.3f})"
        if not has_sku_gt:
            line3 = f"     Real RPC tray (unlabeled VN catalog) · GT box IoU={it['gt_iou']:.2f}"
        elif it["status"] == "correct":
            os_tag = " [OPEN-SET]" if it["gt_sku"] in OPENSET_SKUS else ""
            line3 = f"     ✓ GT Match: {short_vi_name(it['gt_sku'], 34)}{os_tag} (IoU={it['gt_iou']:.2f})"
        elif it["gt_sku"] is not None:
            line3 = f"     ✗ GT Mismatch: true={short_vi_name(it['gt_sku'], 34)} (IoU={it['gt_iou']:.2f})"
        else:
            line3 = "     ✗ Unmatched FP detection (no GT box IoU >= 0.45)"

        ax_txt.text(0.0, 0.80, line1, fontsize=8.5, fontweight="bold", color="#0f172a", va="center")
        ax_txt.text(0.0, 0.46, line2, fontsize=7.6, color="#475569", va="center")
        ax_txt.text(0.0, 0.14, line3, fontsize=7.9, fontweight="bold", color=c, va="center")

    fig.suptitle(title, fontsize=11.5, fontweight="bold", color="#0f172a", y=0.99)
    fig.subplots_adjust(left=0.02, right=0.98, top=0.89, bottom=0.03)
    buf = io.BytesIO()
    fig.savefig(buf, format="jpeg", dpi=115, bbox_inches="tight", facecolor="white", pil_kwargs={"quality": 86, "optimize": True})
    plt.close(fig)
    display(IPyImage(data=buf.getvalue(), format="jpeg"))

    # Print clean text table for readability in git/CLI viewers
    print(f"Scene: {stem}.jpg ({tag}) — {note}")
    print(f"Latency: Detector={det_ms:.1f} ms | Embedder={emb_ms:.1f} ms ({len(items)} crops) | Total={total_ms:.1f} ms")
    print(f"{'#':>2}  {'Top-1 SKU':<36} {'Cos':>6} {'Margin':>7}  {'Top-2 SKU':<30} {'Cos2':>6}  {'Status'}")
    print("-" * 112)
    for it in items:
        t1_sku, t1_cos = it["top_k"][0]
        t2_sku, t2_cos = it["top_k"][1] if len(it["top_k"]) > 1 else ("-", 0.0)
        st = "✓ MATCH" if it["status"] == "correct" else ("RPC-DET" if it["status"] == "unlabeled" else f"✗ GT={it['gt_sku']}")
        print(f"{it['num']:>2}  {t1_sku:<36} {t1_cos:>6.3f} {it['margin']:>+7.3f}  {t2_sku:<30} {t2_cos:>6.3f}  {st}")

    rec = {
        "idx": idx,
        "title": title,
        "tag": tag,
        "split": split,
        "stem": stem,
        "has_sku_gt": has_sku_gt,
        "n_gt": n_gt,
        "n_det": len(items),
        "n_gt_matched": n_gt_matched,
        "n_correct": n_correct,
        "det_ms": det_ms,
        "emb_ms": emb_ms,
        "total_ms": total_ms,
        "mean_cos": mean_cos,
        "mean_margin": mean_margin,
        "img": img,
        "items": items,
    }
    RESULTS.append(rec)
    return rec

print("Inference pipeline ready (matching Rust crop.rs 8% pad + SigLIP2 224px letterbox mean=0.5/std=0.5).")
"""


CELL_5_CODE = """\
# Cell 5 — Build 100-SKU Enrollment Reference Gallery (85 Seen + 15 Open-Set, 1 Clean View / Ref)
t_gal = time.perf_counter()
ref_crops = []
GALLERY_SKUS = []

for subset_dir in ["a1_seen", "a1_openset"]:
    manifest_path = DATA_ROOT / "embedder" / subset_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for ref in manifest["references"]:
        img_p = DATA_ROOT / "embedder" / subset_dir / ref["image"]
        ref_crops.append(Image.open(img_p).convert("RGB"))
        GALLERY_SKUS.append(ref["product_id"])

GALLERY_EMBS, gal_emb_ms = embed_crops(ref_crops, batch_size=16)
gal_total_s = time.perf_counter() - t_gal

unique_gallery_skus = set(GALLERY_SKUS)
print(
    f"Built 100-SKU enrollment gallery: {len(GALLERY_SKUS)} reference images across {len(unique_gallery_skus)} unique SKUs "
    f"({len(unique_gallery_skus & SEEN_SKUS)} seen + {len(unique_gallery_skus & OPENSET_SKUS)} open-set)"
)
print(f"Gallery embedding shape: {GALLERY_EMBS.shape} | Total build time: {gal_total_s:.2f}s (ONNX: {gal_emb_ms/1000:.2f}s)")
"""


CELL_16_CODE = """\
# Cell 16 — Summary Scorecard Across All 10 Curated Examples + 2×5 Contact Sheet
labeled = [r for r in RESULTS if r["has_sku_gt"]]
total_gt_labeled = sum(r["n_gt"] for r in labeled)
total_det_labeled = sum(r["n_det"] for r in labeled)
total_matched_labeled = sum(r["n_gt_matched"] for r in labeled)
total_correct_labeled = sum(r["n_correct"] for r in labeled)

total_gt_all = sum(r["n_gt"] for r in RESULTS)
total_det_all = sum(r["n_det"] for r in RESULTS)
total_matched_all = sum(r["n_gt_matched"] for r in RESULTS)

seen_labeled = [r for r in labeled if r["split"] == "test"]
openset_labeled = [r for r in labeled if r["split"] == "openset"]

seen_correct = sum(r["n_correct"] for r in seen_labeled)
seen_gt = sum(r["n_gt"] for r in seen_labeled)
os_correct = sum(r["n_correct"] for r in openset_labeled)
os_gt = sum(r["n_gt"] for r in openset_labeled)

mean_det_ms = float(np.mean([r["det_ms"] for r in RESULTS]))
mean_emb_ms = float(np.mean([r["emb_ms"] for r in RESULTS]))
mean_tot_ms = float(np.mean([r["total_ms"] for r in RESULTS]))
all_items = [it for r in RESULTS for it in r["items"]]
mean_cos_all = float(np.mean([it["top_k"][0][1] for it in all_items]))
mean_margin_all = float(np.mean([it["margin"] for it in all_items]))
labeled_items = [it for r in labeled for it in r["items"]]
mean_margin_labeled = float(np.mean([it["margin"] for it in labeled_items]))

print("=" * 98)
print(f"  TẠP HÓA MINI V2 BEST-MODEL SHOWCASE SCORECARD  ({DETECTOR_VARIANT} YOLO11 + E7 SigLIP2-DoRA)")
print("=" * 98)
print(f"{'Ex':>2}  {'Scene':<30} {'Category':<34} {'GT':>3} {'Det':>3} {'Top1':>6} {'Margin':>7} {'Lat(ms)':>8}")
print("-" * 98)
for r in RESULTS:
    top1_str = f"{r['n_correct']}/{r['n_gt']}" if r["has_sku_gt"] else "RPC"
    print(
        f"{r['idx']:>2}  {r['stem']:<30} {r['tag']:<34} "
        f"{r['n_gt']:>3} {r['n_det']:>3} {top1_str:>6} {r['mean_margin']:>+7.3f} {r['total_ms']:>8.1f}"
    )
print("-" * 98)
print(f"Labeled VN Scenes (9 scenes)   : {total_correct_labeled}/{total_gt_labeled} Top-1 exact ({100.0*total_correct_labeled/max(total_gt_labeled,1):.2f}%) | Box Recall: {total_matched_labeled}/{total_gt_labeled} ({100.0*total_matched_labeled/max(total_gt_labeled,1):.2f}%)")
print(f"  - Seen + Look-Alike (7 scenes): {seen_correct}/{seen_gt} Top-1 exact ({100.0*seen_correct/max(seen_gt,1):.2f}%)")
print(f"  - Open-Set Unseen   (2 scenes): {os_correct}/{os_gt} Top-1 exact ({100.0*os_correct/max(os_gt,1):.2f}%)")
print(f"All 10 Scenes (incl. Real RPC) : {total_det_all} detected boxes vs {total_gt_all} GT boxes ({total_matched_all}/{total_gt_all} matched)")
print(f"Embedding Confidence           : Mean Top-1 cos = {mean_cos_all:.3f} | Mean margin (labeled) = +{mean_margin_labeled:.3f} (all: +{mean_margin_all:.3f})")
print(f"CPU Latency (4 threads, ONNX)  : Detector = {mean_det_ms:.1f} ms | Embedder = {mean_emb_ms:.1f} ms | Total E2E = {mean_tot_ms:.1f} ms / scene")
print("=" * 98)

# Render & save 2×5 contact sheet
fig, axes = plt.subplots(2, 5, figsize=(20.0, 8.6), dpi=135)
for ax, r in zip(axes.flat, RESULTS):
    draw_annotated_scene(ax, r["img"], r["items"], compact=True)
    if r["has_sku_gt"]:
        badge = f"Top-1 {r['n_correct']}/{r['n_gt']} ✓" if r["n_correct"] == r["n_gt"] else f"Top-1 {r['n_correct']}/{r['n_gt']}"
        bcolor = "#15803d" if r["n_correct"] == r["n_gt"] else "#b91c1c"
    else:
        badge = f"{r['n_det']} det (Real RPC)"
        bcolor = "#c2410c"
    ax.set_title(f"#{r['idx']} {r['tag']}\\n{badge} · {r['total_ms']:.0f} ms", fontsize=8.5, fontweight="bold", color=bcolor, pad=5)

fig.suptitle(
    f"Tạp Hóa Mini Best V2 Models ({DETECTOR_VARIANT} YOLO11s + E7 SigLIP2-DoRA) — 10 Curated Examples  |  "
    f"Labeled Top-1: {total_correct_labeled}/{total_gt_labeled} ({100.0*total_correct_labeled/max(total_gt_labeled,1):.1f}%)  ·  "
    f"Mean Latency: {mean_tot_ms:.0f} ms/scene",
    fontsize=12.5,
    fontweight="bold",
    color="#0f172a",
    y=0.985,
)
fig.subplots_adjust(left=0.015, right=0.985, top=0.89, bottom=0.02, wspace=0.06, hspace=0.22)

if REPO_ROOT is not None:
    grid_path = REPO_ROOT / "ml" / "reports" / "charts" / "demo" / "best_model_10_examples_grid.png"
else:
    grid_path = Path("best_model_10_examples_grid.png")
grid_path.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(grid_path, dpi=135, bbox_inches="tight", facecolor="white")
print(f"Saved 2x5 contact sheet to: {grid_path} ({grid_path.stat().st_size / 1024:.1f} KB)")
buf = io.BytesIO()
fig.savefig(buf, format="jpeg", dpi=125, bbox_inches="tight", facecolor="white", pil_kwargs={"quality": 86, "optimize": True})
plt.close(fig)
display(IPyImage(data=buf.getvalue(), format="jpeg"))
"""


def build_notebook(output_path: Path) -> Path:
    nb = nbf.v4.new_notebook()
    nb.metadata = {
        "kernelspec": {
            "display_name": "Python 3",
            "language": "python",
            "name": "python3",
        },
        "language_info": {
            "name": "python",
            "version": "3.12",
        },
        "colab": {
            "name": "taphoa_best_model_demo_10_examples.ipynb",
            "provenance": [],
        },
    }

    cells = [
        nbf.v4.new_markdown_cell(CELL_1_MD),
        nbf.v4.new_code_cell(CELL_2_CODE),
        nbf.v4.new_code_cell(CELL_3_CODE),
        nbf.v4.new_code_cell(CELL_4_CODE),
        nbf.v4.new_code_cell(CELL_5_CODE),
    ]

    for ex in CURATED_EXAMPLES:
        code = (
            f"# Cell {5 + ex['idx']} — {ex['title']}\n"
            f"_ = showcase_example(\n"
            f"    idx={ex['idx']},\n"
            f"    title={ex['title']!r},\n"
            f"    tag={ex['tag']!r},\n"
            f"    split={ex['split']!r},\n"
            f"    stem={ex['stem']!r},\n"
            f"    note={ex['note']!r},\n"
            f")\n"
        )
        cells.append(nbf.v4.new_code_cell(code))

    cells.append(nbf.v4.new_code_cell(CELL_16_CODE))
    nb.cells = cells

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        nbf.write(nb, f)
    print(f"Wrote {len(cells)} cells to {output_path}")
    return output_path


def execute_notebook(notebook_path: Path, timeout: int = 600) -> None:
    from nbclient import NotebookClient

    with notebook_path.open("r", encoding="utf-8") as f:
        nb = nbf.read(f, as_version=4)

    client = NotebookClient(
        nb,
        timeout=timeout,
        kernel_name="python3",
        resources={"metadata": {"path": str(notebook_path.parent)}},
    )
    client.execute()

    with notebook_path.open("w", encoding="utf-8") as f:
        nbf.write(nb, f)
    print(f"Executed and saved {notebook_path} ({notebook_path.stat().st_size / (1024 * 1024):.2f} MB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build (and optionally execute) the 10-example V2 showcase notebook.")
    parser.add_argument("--output", type=Path, default=DEFAULT_NOTEBOOK)
    parser.add_argument("--execute", action="store_true", help="Execute the notebook in-place via nbclient.")
    args = parser.parse_args()

    nb_path = build_notebook(args.output)
    if args.execute:
        execute_notebook(nb_path)


if __name__ == "__main__":
    main()
