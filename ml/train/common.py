"""Shared utilities for taphoa-mini detector & embedder experiments (#486).

Matches production Rust preprocessing (`apps/backend/crates/recognition/src/crop.rs`
and `embed.rs`) so offline metrics and exported ONNX models align with production.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image
from sklearn.metrics import roc_auc_score

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB, composite_rgb

IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)
SIGLIP2_MEAN = (0.5, 0.5, 0.5)
SIGLIP2_STD = (0.5, 0.5, 0.5)


def set_seed(seed: int = 42) -> None:
    """Set deterministic seeds across Python, NumPy, and PyTorch."""
    os.environ["PYTHONHASHSEED"] = str(seed)
    random.seed(seed)
    np.random.seed(seed)
    try:
        import torch

        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)
    except ImportError:
        pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def crop_with_padding(img: Image.Image, bbox: list[float], pad: float = 0.08) -> Image.Image:
    """Exact match to `crop.rs::crop_with_padding` (bbox = [x, y, w, h] in pixels)."""
    iw, ih = float(img.width), float(img.height)
    x, y, w, h = [float(v) for v in bbox]
    if w <= 0 or h <= 0 or not all(math.isfinite(v) for v in (x, y, w, h)):
        return img.convert("RGB")
    x0 = max(0.0, min(iw, math.floor(x - w * pad)))
    y0 = max(0.0, min(ih, math.floor(y - h * pad)))
    x1 = max(0.0, min(iw, math.ceil(x + w * (1.0 + pad))))
    y1 = max(0.0, min(ih, math.ceil(y + h * (1.0 + pad))))
    if x1 - x0 < 1.0 or y1 - y0 < 1.0:
        return img.convert("RGB")
    return img.convert("RGB").crop((int(x0), int(y0), int(x1), int(y1)))


def fit_dimensions(width: int, height: int, longest: int) -> tuple[int, int]:
    scale = float(longest) / float(max(width, height, 1))
    nw = max(1, int(round(width * scale)))
    nh = max(1, int(round(height * scale)))
    return nw, nh


def letterbox_pil(img: Image.Image, side: int, bg_rgb: tuple[int, int, int] = LETTERBOX_FILL_RGB) -> Image.Image:
    """Aspect-preserving resize centered on a square filled with `bg_rgb`."""
    rgb = composite_rgb(img)
    nw, nh = fit_dimensions(rgb.width, rgb.height, side)
    resized = rgb.resize((nw, nh), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (side, side), bg_rgb)
    left = (side - nw) // 2
    top = (side - nh) // 2
    canvas.paste(resized, (left, top))
    return canvas


def preprocess_pil_to_nchw(
    img: Image.Image,
    side: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    letterbox: bool,
) -> np.ndarray:
    """Convert PIL RGB image to float32 NCHW tensor matching `crop.rs`."""
    rgb = composite_rgb(img)
    if letterbox:
        bg = tuple(int(min(255, max(0, round(m * 255.0)))) for m in mean)
        processed = letterbox_pil(rgb, side, bg_rgb=bg)
    else:
        if rgb.width == side and rgb.height == side:
            processed = rgb
        else:
            processed = rgb.resize((side, side), Image.Resampling.BICUBIC)
    arr = np.asarray(processed, dtype=np.float32) / 255.0  # HWC
    mean_arr = np.asarray(mean, dtype=np.float32).reshape(1, 1, 3)
    std_arr = np.asarray(std, dtype=np.float32).reshape(1, 1, 3)
    arr = (arr - mean_arr) / std_arr
    return np.transpose(arr, (2, 0, 1)).astype(np.float32)  # CHW


def index_augmentations(img: Image.Image, enabled: bool = True) -> list[tuple[str, Image.Image]]:
    """Exact 7-view enrollment augmentation matching `crop.rs::index_augmentations`."""
    rgb = composite_rgb(img)
    views: list[tuple[str, Image.Image]] = [("original", rgb)]
    if not enabled:
        return views
    w, h = rgb.size
    ratio = math.sqrt(0.7)
    cw = max(1, int(round(w * ratio)))
    ch = max(1, int(round(h * ratio)))
    fw, fh = fit_dimensions(w, h, min(max(w, h), 48))
    small = rgb.resize((fw, fh), Image.Resampling.BICUBIC)
    far48 = small.resize((w, h), Image.Resampling.BICUBIC)
    # PIL transpose ROTATE_270 == 90 deg clockwise (matches imageops::rotate90)
    views.extend([
        ("rotate90", rgb.transpose(Image.Transpose.ROTATE_270)),
        ("rotate180", rgb.transpose(Image.Transpose.ROTATE_180)),
        ("rotate270", rgb.transpose(Image.Transpose.ROTATE_90)),
        ("occlude_tl", rgb.crop((0, 0, cw, ch))),
        ("occlude_br", rgb.crop((w - cw, h - ch, w, h))),
        ("far48", far48),
    ])
    return views


def l2_normalize_rows(x: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(x, axis=-1, keepdims=True)
    norms = np.where((norms > 0) & np.isfinite(norms), norms, 1.0)
    return (x / norms).astype(np.float32)


def load_a1_items(
    a1_dir: Path,
    metadata_filename: str,
    pad: float = 0.08,
) -> dict[str, Any]:
    """Load A1 benchmark metadata (references, queries, optional unknown_queries)."""
    meta = json.loads((a1_dir / metadata_filename).read_text(encoding="utf-8"))
    return {
        "dir": a1_dir,
        "meta": meta,
        "references": meta["references"],
        "queries": meta["queries"],
        "unknown_queries": meta.get("unknown_queries", []),
        "pad": pad,
    }


def load_cropped_image(base_dir: Path, item: dict[str, Any], pad: float = 0.08) -> Image.Image:
    with Image.open(base_dir / item["image"]) as source:
        img = composite_rgb(source)
    if "bbox" in item and item["bbox"] is not None:
        return crop_with_padding(img, item["bbox"], pad=pad)
    return img


_A1_CACHE: dict[tuple[str, str, bool, float], dict[str, Any]] = {}


def _get_cached_a1_split(
    split_dir: Path,
    meta_file: str,
    use_7view_gallery: bool,
    pad: float,
) -> dict[str, Any]:
    key = (str(split_dir.resolve()), meta_file, use_7view_gallery, pad)
    if key in _A1_CACHE:
        return _A1_CACHE[key]

    bundle = load_a1_items(split_dir, meta_file, pad=pad)
    refs = bundle["references"]
    queries = bundle["queries"]
    unknowns = bundle["unknown_queries"]

    gallery_imgs: list[Image.Image] = []
    gallery_skus: list[str] = []
    for ref in refs:
        img = load_cropped_image(split_dir, ref, pad=pad)
        for _vname, vimg in index_augmentations(img, enabled=use_7view_gallery):
            gallery_imgs.append(vimg)
            gallery_skus.append(ref["product_id"])

    query_imgs = [load_cropped_image(split_dir, q, pad=pad) for q in queries]
    unk_imgs = [load_cropped_image(split_dir, u, pad=pad) for u in unknowns]

    cached = {
        "refs": refs,
        "queries": queries,
        "unknowns": unknowns,
        "gallery_imgs": gallery_imgs,
        "gallery_skus": gallery_skus,
        "query_imgs": query_imgs,
        "unk_imgs": unk_imgs,
    }
    _A1_CACHE[key] = cached
    return cached


def evaluate_a1_retrieval(
    embed_fn: Callable[[list[Image.Image]], np.ndarray],
    a1_seen_dir: Path,
    a1_openset_dir: Path,
    use_7view_gallery: bool = True,
    pad: float = 0.08,
    batch_size: int = 64,
    return_embeddings: bool = False,
) -> dict[str, Any]:
    """Exact cosine retrieval evaluator for A1 Seen + A1 Open-Set + Unknown AUROC."""

    def embed_all(images: list[Image.Image]) -> np.ndarray:
        chunks = []
        for i in range(0, len(images), batch_size):
            emb = embed_fn(images[i : i + batch_size])
            chunks.append(l2_normalize_rows(np.asarray(emb, dtype=np.float32)))
        if not chunks:
            return np.zeros((0, 1), dtype=np.float32)
        return np.concatenate(chunks, axis=0)

    def eval_split(split_dir: Path, meta_file: str) -> dict[str, Any]:
        c = _get_cached_a1_split(split_dir, meta_file, use_7view_gallery, pad)
        refs = c["refs"]
        queries = c["queries"]
        unknowns = c["unknowns"]
        gallery_imgs = c["gallery_imgs"]
        gallery_skus = c["gallery_skus"]
        query_imgs = c["query_imgs"]
        unk_imgs = c["unk_imgs"]

        gallery_embs = embed_all(gallery_imgs)
        unique_skus = sorted(set(gallery_skus))
        sku_to_idx = {s: idx for idx, s in enumerate(unique_skus)}
        gallery_sku_indices = np.array([sku_to_idx[s] for s in gallery_skus], dtype=np.int64)

        query_embs = embed_all(query_imgs)

        # Cosine similarity matrix: [N_q, N_g] -> max per SKU -> [N_q, N_sku]
        raw_sims = query_embs @ gallery_embs.T
        sku_sims = np.full((len(queries), len(unique_skus)), -2.0, dtype=np.float32)
        for sku_i in range(len(unique_skus)):
            cols = np.where(gallery_sku_indices == sku_i)[0]
            sku_sims[:, sku_i] = raw_sims[:, cols].max(axis=1)

        # Rank SKUs descending
        order = np.argsort(-sku_sims, axis=1)

        # Look-alike groups that actually have >= 2 distinct SKUs in this split
        group_to_skus: dict[str, set[str]] = defaultdict(set)
        for r in refs:
            grp = r.get("lookalike_group") or ""
            if grp:
                group_to_skus[grp].add(r["product_id"])
        multi_sku_groups = {g for g, skus in group_to_skus.items() if len(skus) >= 2}

        top1_hits = 0
        top5_hits = 0
        ap5_sum = 0.0
        la_total = 0
        la_hits = 0
        per_group_hits: dict[str, list[int]] = defaultdict(list)
        confused_pairs: Counter[tuple[str, str]] = Counter()
        pos_sims: list[float] = []
        hard_neg_sims: list[float] = []
        margins: list[float] = []

        for qi, q in enumerate(queries):
            gt_sku = q["product_id"]
            gt_idx = sku_to_idx[gt_sku]
            ranked = order[qi]
            top5 = ranked[:5]
            pred_sku = unique_skus[int(ranked[0])]
            hit1 = int(ranked[0] == gt_idx)
            hit5 = int(gt_idx in top5)
            top1_hits += hit1
            top5_hits += hit5
            if hit5:
                rank_pos = int(np.where(top5 == gt_idx)[0][0]) + 1
                ap5_sum += 1.0 / rank_pos

            pos_sim = float(sku_sims[qi, gt_idx])
            neg_row = sku_sims[qi].copy()
            neg_row[gt_idx] = -2.0
            hard_neg = float(neg_row.max())
            pos_sims.append(pos_sim)
            hard_neg_sims.append(hard_neg)
            margins.append(pos_sim - hard_neg)

            if not hit1:
                confused_pairs[(gt_sku, pred_sku)] += 1

            grp = q.get("lookalike_group") or ""
            if grp in multi_sku_groups:
                la_total += 1
                la_hits += hit1
                per_group_hits[grp].append(hit1)

        n_q = max(1, len(queries))
        res: dict[str, Any] = {
            "num_skus": len(unique_skus),
            "num_references": len(refs),
            "num_gallery_vectors": len(gallery_imgs),
            "num_queries": len(queries),
            "top1": round(top1_hits / n_q, 4),
            "top5": round(top5_hits / n_q, 4),
            "map5": round(ap5_sum / n_q, 4),
            "lookalike_num_queries": la_total,
            "lookalike_top1": round(la_hits / la_total, 4) if la_total > 0 else None,
            "lookalike_group_accuracy": {
                g: {
                    "top1": round(sum(v) / len(v), 4),
                    "correct": int(sum(v)),
                    "total": len(v),
                }
                for g, v in sorted(per_group_hits.items())
            },
            "top_confused_pairs": [
                {"gt_sku": a, "pred_sku": b, "count": int(c)}
                for (a, b), c in confused_pairs.most_common(15)
            ],
            "margin_stats": {
                "mean_pos_sim": round(float(np.mean(pos_sims)), 4),
                "mean_hard_neg_sim": round(float(np.mean(hard_neg_sims)), 4),
                "mean_margin": round(float(np.mean(margins)), 4),
                "median_margin": round(float(np.median(margins)), 4),
                "pct_margin_gt_005": round(float(np.mean(np.array(margins) > 0.05)), 4),
                "margins_sample": [round(float(m), 4) for m in margins],
            },
        }

        # Unknown rejection AUROC (if unknown_queries exist)
        if unknowns:
            unk_embs = embed_all(unk_imgs)
            unk_max_sim = (unk_embs @ gallery_embs.T).max(axis=1)
            known_max_sim = sku_sims.max(axis=1)
            y_true = np.concatenate([np.ones(len(known_max_sim)), np.zeros(len(unk_max_sim))])
            y_score = np.concatenate([known_max_sim, unk_max_sim])
            res["num_unknown_queries"] = len(unknowns)
            res["unknown_auroc"] = round(float(roc_auc_score(y_true, y_score)), 4)
            res["known_mean_max_sim"] = round(float(np.mean(known_max_sim)), 4)
            res["unknown_mean_max_sim"] = round(float(np.mean(unk_max_sim)), 4)

        if return_embeddings:
            res["_query_embs"] = query_embs
            res["_queries"] = queries

        return res

    seen_res = eval_split(a1_seen_dir, "metadata.json")
    openset_res = eval_split(a1_openset_dir, "openset_eval.json")
    return {"seen": seen_res, "openset": openset_res}


def verify_embedder_onnx(
    onnx_path: Path,
    pytorch_embed_tensor_fn: Callable[[np.ndarray], np.ndarray],
    test_images: list[Image.Image],
    side: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    letterbox: bool,
    expected_output_name: str,
    expected_dim: int,
    pooling: str = "pooled",  # "pooled" or "cls"
    num_threads: int = 4,
) -> dict[str, Any]:
    """Mandatory ONNX parity gate (§3.4) + 4-thread CPU latency benchmark."""
    import onnx
    import onnxruntime as ort

    model_proto = onnx.load(str(onnx_path))
    onnx.checker.check_model(model_proto)
    opsets = [op.version for op in model_proto.opset_import if op.domain in ("", "ai.onnx")]
    opset_version = opsets[0] if opsets else -1

    # Ensure single file (no external data files)
    external_files = [
        p.name for p in onnx_path.parent.glob(f"{onnx_path.name}*") if p.name != onnx_path.name
    ]

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = num_threads
    sess_opts.inter_op_num_threads = 1
    sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    session = ort.InferenceSession(
        str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"]
    )

    in_names = [i.name for i in session.get_inputs()]
    out_names = [o.name for o in session.get_outputs()]
    assert "pixel_values" in in_names, f"Missing 'pixel_values' input: {in_names}"
    assert expected_output_name in out_names, f"Missing '{expected_output_name}' output: {out_names}"

    # Build test batch (16 images)
    batch_arr = np.stack(
        [preprocess_pil_to_nchw(im, side, mean, std, letterbox) for im in test_images[:16]], axis=0
    )

    pt_raw = np.asarray(pytorch_embed_tensor_fn(batch_arr), dtype=np.float32)
    ort_raw = session.run([expected_output_name], {"pixel_values": batch_arr})[0]
    if pooling == "cls":
        assert ort_raw.ndim == 3 and ort_raw.shape[2] == expected_dim, f"Bad shape {ort_raw.shape}"
        ort_vec = ort_raw[:, 0, :]
    else:
        assert ort_raw.ndim == 2 and ort_raw.shape[1] == expected_dim, f"Bad shape {ort_raw.shape}"
        ort_vec = ort_raw

    pt_l2 = l2_normalize_rows(pt_raw)
    ort_l2 = l2_normalize_rows(ort_vec)
    cos_sims = np.sum(pt_l2 * ort_l2, axis=1)
    min_cos = float(np.min(cos_sims))
    mean_cos = float(np.mean(cos_sims))
    max_abs_diff = float(np.max(np.abs(pt_l2 - ort_l2)))

    # Benchmark 4-thread CPU latency (batch=1)
    single = batch_arr[:1]
    for _ in range(3):
        session.run([expected_output_name], {"pixel_values": single})
    times_ms = []
    for _ in range(15):
        t0 = time.perf_counter()
        session.run([expected_output_name], {"pixel_values": single})
        times_ms.append((time.perf_counter() - t0) * 1000.0)

    passed = (
        opset_version == 17
        and len(external_files) == 0
        and min_cos >= 0.9999
        and max_abs_diff < 1e-4
    )
    return {
        "onnx_path": str(onnx_path.name),
        "size_mb": round(onnx_path.stat().st_size / (1024 * 1024), 2),
        "sha256": sha256_file(onnx_path),
        "opset": opset_version,
        "external_data_files": external_files,
        "input_names": in_names,
        "output_names": out_names,
        "output_shape_sample": list(ort_raw.shape),
        "min_cosine_sim": round(min_cos, 6),
        "mean_cosine_sim": round(mean_cos, 6),
        "max_abs_diff": float(f"{max_abs_diff:.2e}"),
        "cpu_4t_mean_ms": round(float(np.mean(times_ms)), 2),
        "cpu_4t_median_ms": round(float(np.median(times_ms)), 2),
        "cpu_4t_p95_ms": round(float(np.percentile(times_ms, 95)), 2),
        "ort_version": ort.__version__,
        "parity_gate_passed": bool(passed),
    }


def verify_detector_onnx(
    onnx_path: Path,
    pytorch_raw_fn: Callable[[np.ndarray], np.ndarray] | None,
    imgsz: int = 640,
    num_threads: int = 4,
) -> dict[str, Any]:
    """Verify YOLO11 ONNX export (opset 17, [1, 5, 8400]) + 4-thread CPU latency."""
    import onnx
    import onnxruntime as ort

    model_proto = onnx.load(str(onnx_path))
    onnx.checker.check_model(model_proto)
    opsets = [op.version for op in model_proto.opset_import if op.domain in ("", "ai.onnx")]
    opset_version = opsets[0] if opsets else -1

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = num_threads
    sess_opts.inter_op_num_threads = 1
    sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    session = ort.InferenceSession(
        str(onnx_path), sess_options=sess_opts, providers=["CPUExecutionProvider"]
    )

    in_name = session.get_inputs()[0].name
    out_name = session.get_outputs()[0].name

    rng = np.random.default_rng(42)
    dummy = rng.random((1, 3, imgsz, imgsz), dtype=np.float32)
    ort_out = session.run([out_name], {in_name: dummy})[0]

    max_abs_diff = None
    if pytorch_raw_fn is not None:
        pt_out = np.asarray(pytorch_raw_fn(dummy), dtype=np.float32)
        if pt_out.shape == ort_out.shape:
            max_abs_diff = float(np.max(np.abs(pt_out - ort_out)))

    for _ in range(5):
        session.run([out_name], {in_name: dummy})
    times_ms = []
    for _ in range(25):
        t0 = time.perf_counter()
        session.run([out_name], {in_name: dummy})
        times_ms.append((time.perf_counter() - t0) * 1000.0)

    expected_shape = [1, 5, 8400]
    passed = (
        opset_version == 17
        and list(ort_out.shape) == expected_shape
        and (max_abs_diff is None or max_abs_diff < 1e-3)
    )
    return {
        "onnx_path": str(onnx_path.name),
        "size_mb": round(onnx_path.stat().st_size / (1024 * 1024), 2),
        "sha256": sha256_file(onnx_path),
        "opset": opset_version,
        "input_name": in_name,
        "output_name": out_name,
        "output_shape": list(ort_out.shape),
        "max_abs_diff": float(f"{max_abs_diff:.2e}") if max_abs_diff is not None else None,
        "cpu_4t_mean_ms": round(float(np.mean(times_ms)), 2),
        "cpu_4t_median_ms": round(float(np.median(times_ms)), 2),
        "cpu_4t_p95_ms": round(float(np.percentile(times_ms, 95)), 2),
        "ort_version": ort.__version__,
        "parity_gate_passed": bool(passed),
    }
