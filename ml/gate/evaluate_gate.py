#!/usr/bin/env python3
"""Zero-PyTorch, contract-driven, model-agnostic ONNX accuracy gate evaluator (#491).

Depends ONLY on: onnxruntime, onnx, numpy, pillow, pyyaml, huggingface_hub.
No PyTorch, Ultralytics, Transformers, or scikit-learn required.

Exit codes:
  0 = PASS (all contract checks, acceptance thresholds, and regression gates passed)
  1 = GATE FAILED (accuracy, latency, size, or baseline regression gate failed)
  2 = CONTRACT / SCHEMA / EXECUTION ERROR (invalid ONNX, wrong tensor shapes/names, missing files)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import sys
import tarfile
import time
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image

try:
    from .contract import (
        DEFAULT_REGISTRY_PATH,
        ContractVerificationError,
        ContractVerificationResult,
        DetectorContract,
        EmbedderContract,
        create_ort_session,
        load_registry,
        resolve_detector_contract,
        resolve_embedder_contract,
        verify_detector_contract,
        verify_embedder_contract,
    )
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from contract import (  # type: ignore[no-redef]
        DEFAULT_REGISTRY_PATH,
        ContractVerificationError,
        ContractVerificationResult,
        DetectorContract,
        EmbedderContract,
        create_ort_session,
        load_registry,
        resolve_detector_contract,
        resolve_embedder_contract,
        verify_detector_contract,
        verify_embedder_contract,
    )

DEFAULT_THRESHOLDS_PATH = Path(__file__).resolve().parent / "thresholds.yaml"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "taphoa-gate"

EXIT_PASS = 0
EXIT_GATE_FAIL = 1
EXIT_CONTRACT_ERROR = 2


# ---------------------------------------------------------------------------
# Artifact & Dataset Resolution (content-addressed caching)
# ---------------------------------------------------------------------------


def _parse_hf_uri(uri: str) -> tuple[str, str, str | None]:
    """Parse ``hf://<owner>/<repo>/<path>[@rev]`` into ``(repo_id, filename, revision)``."""
    raw = uri[len("hf://") :]
    revision: str | None = None
    if "@" in raw:
        raw, revision = raw.rsplit("@", 1)
    parts = raw.split("/", 2)
    if len(parts) < 3 or not parts[2]:
        raise ContractVerificationError(
            f"Invalid hf:// URI (expected hf://<owner>/<repo>/<path>[@rev]): {uri}"
        )
    repo_id = f"{parts[0]}/{parts[1]}"
    filename = parts[2]
    return repo_id, filename, revision


def _resolve_file_uri(
    uri: str,
    cache_dir: Path,
    repo_type: str = "model",
) -> Path:
    """Resolve a local path, https:// URL, or hf:// URI to a cached local file path."""
    if uri.startswith("hf://"):
        from huggingface_hub import hf_hub_download

        repo_id, filename, revision = _parse_hf_uri(uri)
        token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
        hf_cache = cache_dir / "hf_hub"
        hf_cache.mkdir(parents=True, exist_ok=True)
        local_path = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            revision=revision,
            repo_type=repo_type,
            token=token,
            cache_dir=str(hf_cache),
        )
        return Path(local_path)

    if uri.startswith("https://") or uri.startswith("http://"):
        url_hash = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:16]
        ext = "".join(Path(uri.split("?")[0]).suffixes[-2:]) or ".bin"
        dest_dir = cache_dir / "http" / url_hash
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / f"artifact{ext}"
        if not dest_file.exists():
            tmp_file = dest_file.with_suffix(dest_file.suffix + ".tmp")
            urllib.request.urlretrieve(uri, tmp_file)
            tmp_file.replace(dest_file)
        return dest_file

    local = Path(uri).expanduser()
    if not local.exists():
        raise ContractVerificationError(f"Local artifact not found: {local}")
    return local


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            target = (dest_dir / member.name).resolve()
            if not str(target).startswith(str(resolved_dest)):
                raise ContractVerificationError(
                    f"Unsafe tar path traversal detected: {member.name}"
                )
        tf.extractall(dest_dir)


def resolve_dataset_dir(
    dataset_arg: str,
    cache_dir: Path,
    registry: dict[str, Any],
    need_detector: bool,
    need_embedder: bool,
) -> Path:
    """Resolve a local dataset directory, registry dataset profile, or remote archive URI."""
    local_candidate = Path(dataset_arg).expanduser()
    if local_candidate.exists() and local_candidate.is_dir():
        return local_candidate

    datasets_reg = registry.get("datasets", {})
    if dataset_arg in datasets_reg:
        profile = datasets_reg[dataset_arg]
        ds_hash = hashlib.sha256(
            json.dumps(profile, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        ds_root = cache_dir / "datasets" / f"{dataset_arg}_{ds_hash}"
        ds_root.mkdir(parents=True, exist_ok=True)

        if need_detector and "detector_archive" in profile:
            marker = ds_root / ".detector.ok"
            if not marker.exists():
                arc = _resolve_file_uri(
                    profile["detector_archive"], cache_dir=cache_dir, repo_type="dataset"
                )
                _safe_extract_tar(arc, ds_root)
                marker.write_text("ok", encoding="utf-8")

        if need_embedder and "embedder_archive" in profile:
            marker = ds_root / ".embedder.ok"
            if not marker.exists():
                arc = _resolve_file_uri(
                    profile["embedder_archive"], cache_dir=cache_dir, repo_type="dataset"
                )
                _safe_extract_tar(arc, ds_root)
                marker.write_text("ok", encoding="utf-8")

        if "sku_splits" in profile and not (ds_root / "sku_splits.json").exists():
            splits_file = _resolve_file_uri(
                profile["sku_splits"], cache_dir=cache_dir, repo_type="dataset"
            )
            shutil.copy2(splits_file, ds_root / "sku_splits.json")
        return ds_root

    # Single archive URI (hf:// or https:// or local .tar.gz)
    arc = _resolve_file_uri(dataset_arg, cache_dir=cache_dir, repo_type="dataset")
    if arc.is_dir():
        return arc
    arc_hash = hashlib.sha256(str(dataset_arg).encode("utf-8")).hexdigest()[:12]
    ds_root = cache_dir / "datasets" / f"archive_{arc_hash}"
    marker = ds_root / ".extracted.ok"
    if not marker.exists():
        _safe_extract_tar(arc, ds_root)
        marker.write_text("ok", encoding="utf-8")
    return ds_root


# ---------------------------------------------------------------------------
# Pure-NumPy Image Preprocessing & Augmentations (matches crop.rs / embed.rs)
# ---------------------------------------------------------------------------


def crop_with_padding(img: Image.Image, bbox: list[float], pad: float = 0.08) -> Image.Image:
    """Exact match to ``crop.rs::crop_with_padding`` (bbox = [x, y, w, h] in pixels)."""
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


def letterbox_pil(
    img: Image.Image, side: int, bg_rgb: tuple[int, int, int]
) -> tuple[Image.Image, float, int, int]:
    """Aspect-preserving resize centered on a square canvas."""
    rgb = img.convert("RGB")
    scale = float(side) / float(max(rgb.width, rgb.height, 1))
    nw = max(1, int(round(rgb.width * scale)))
    nh = max(1, int(round(rgb.height * scale)))
    resized = rgb.resize((nw, nh), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (side, side), bg_rgb)
    left = (side - nw) // 2
    top = (side - nh) // 2
    canvas.paste(resized, (left, top))
    return canvas, scale, left, top


def index_augmentations(img: Image.Image, enabled: bool = True) -> list[Image.Image]:
    """Exact 7-view enrollment augmentation matching ``crop.rs::index_augmentations``."""
    rgb = img.convert("RGB")
    if not enabled:
        return [rgb]
    w, h = rgb.size
    ratio = math.sqrt(0.7)
    cw = max(1, int(round(w * ratio)))
    ch = max(1, int(round(h * ratio)))
    fw, fh = fit_dimensions(w, h, min(max(w, h), 48))
    small = rgb.resize((fw, fh), Image.Resampling.BICUBIC)
    far48 = small.resize((w, h), Image.Resampling.BICUBIC)
    return [
        rgb,
        rgb.transpose(Image.Transpose.ROTATE_270),
        rgb.transpose(Image.Transpose.ROTATE_180),
        rgb.transpose(Image.Transpose.ROTATE_90),
        rgb.crop((0, 0, cw, ch)),
        rgb.crop((w - cw, h - ch, w, h)),
        far48,
    ]


def preprocess_embedder_batch(
    images: list[Image.Image], contract: EmbedderContract
) -> np.ndarray:
    """Convert PIL RGB images to float32 NCHW tensor matching EmbedderContract."""
    side = contract.side
    mean_arr = np.asarray(contract.mean, dtype=np.float32).reshape(1, 1, 3)
    std_arr = np.asarray(contract.std, dtype=np.float32).reshape(1, 1, 3)
    bg_rgb = contract.resolved_pad_rgb()

    batch = np.empty((len(images), 3, side, side), dtype=np.float32)
    for i, img in enumerate(images):
        rgb = img.convert("RGB")
        if contract.letterbox:
            proc, _, _, _ = letterbox_pil(rgb, side, bg_rgb=bg_rgb)
        elif rgb.width == side and rgb.height == side:
            proc = rgb
        else:
            proc = rgb.resize((side, side), Image.Resampling.BICUBIC)
        arr = np.asarray(proc, dtype=np.float32) / 255.0
        arr = (arr - mean_arr) / std_arr
        batch[i] = np.transpose(arr, (2, 0, 1))
    return batch


def l2_normalize_rows(x: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(x, axis=-1, keepdims=True)
    norms = np.where((norms > 0) & np.isfinite(norms), norms, 1.0)
    return (x / norms).astype(np.float32)


def preprocess_detector_image(
    img: Image.Image, contract: DetectorContract
) -> tuple[np.ndarray, dict[str, float]]:
    """Preprocess PIL image to float32 [1, 3, imgsz, imgsz] plus coordinate transform meta."""
    rgb = img.convert("RGB")
    orig_w, orig_h = float(rgb.width), float(rgb.height)
    imgsz = contract.imgsz

    if contract.preprocess == "letterbox_114":
        canvas, scale, pad_x, pad_y = letterbox_pil(rgb, imgsz, bg_rgb=(114, 114, 114))
        meta = {
            "mode": 0.0,  # letterbox
            "scale": float(scale),
            "pad_x": float(pad_x),
            "pad_y": float(pad_y),
            "orig_w": orig_w,
            "orig_h": orig_h,
            "imgsz": float(imgsz),
        }
    else:
        canvas = rgb.resize((imgsz, imgsz), Image.Resampling.BILINEAR)
        meta = {
            "mode": 1.0,  # resize
            "scale": 1.0,
            "pad_x": 0.0,
            "pad_y": 0.0,
            "orig_w": orig_w,
            "orig_h": orig_h,
            "imgsz": float(imgsz),
        }

    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    tensor = np.transpose(arr, (2, 0, 1))[None, ...].astype(np.float32)
    return tensor, meta


# ---------------------------------------------------------------------------
# Pure-NumPy Detector Decoding, Greedy NMS & Exact COCO-style mAP@50
# ---------------------------------------------------------------------------


def _sigmoid(x: np.ndarray) -> np.ndarray:
    x_clip = np.clip(x, -60.0, 60.0)
    return 1.0 / (1.0 + np.exp(-x_clip))


def _box_iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    """Pairwise IoU between ``boxes_a [M, 4]`` and ``boxes_b [N, 4]`` in xyxy."""
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float32)
    xa1 = np.maximum(boxes_a[:, None, 0], boxes_b[None, :, 0])
    ya1 = np.maximum(boxes_a[:, None, 1], boxes_b[None, :, 1])
    xa2 = np.minimum(boxes_a[:, None, 2], boxes_b[None, :, 2])
    ya2 = np.minimum(boxes_a[:, None, 3], boxes_b[None, :, 3])
    inter = np.maximum(0.0, xa2 - xa1) * np.maximum(0.0, ya2 - ya1)
    area_a = np.maximum(0.0, boxes_a[:, 2] - boxes_a[:, 0]) * np.maximum(
        0.0, boxes_a[:, 3] - boxes_a[:, 1]
    )
    area_b = np.maximum(0.0, boxes_b[:, 2] - boxes_b[:, 0]) * np.maximum(
        0.0, boxes_b[:, 3] - boxes_b[:, 1]
    )
    union = area_a[:, None] + area_b[None, :] - inter
    return np.where(union > 0.0, inter / union, 0.0).astype(np.float32)


def greedy_nms(
    boxes: np.ndarray,
    scores: np.ndarray,
    iou_threshold: float,
    max_det: int = 64,
    class_ids: np.ndarray | None = None,
    class_agnostic: bool = True,
) -> np.ndarray:
    """Pure-NumPy greedy NMS returning kept indices sorted by descending score."""
    if len(boxes) == 0:
        return np.zeros((0,), dtype=np.int64)
    order = np.argsort(-scores)
    kept: list[int] = []
    while len(order) > 0 and len(kept) < max_det:
        i = int(order[0])
        kept.append(i)
        if len(order) == 1:
            break
        rest = order[1:]
        ious = _box_iou_matrix(boxes[i : i + 1], boxes[rest])[0]
        if not class_agnostic and class_ids is not None:
            same_cls = class_ids[rest] == class_ids[i]
            suppress = same_cls & (ious > iou_threshold)
        else:
            suppress = ious > iou_threshold
        order = rest[~suppress]
    return np.asarray(kept, dtype=np.int64)


def _unmap_boxes_to_orig(xyxy: np.ndarray, meta: dict[str, float]) -> np.ndarray:
    """Map xyxy boxes from model input space back to original image pixels."""
    if len(xyxy) == 0:
        return xyxy.reshape(0, 4)
    out = xyxy.copy().astype(np.float32)
    if meta["mode"] == 0.0:  # letterbox
        out[:, [0, 2]] = (out[:, [0, 2]] - meta["pad_x"]) / meta["scale"]
        out[:, [1, 3]] = (out[:, [1, 3]] - meta["pad_y"]) / meta["scale"]
    else:  # resize
        sx = meta["orig_w"] / meta["imgsz"]
        sy = meta["orig_h"] / meta["imgsz"]
        out[:, [0, 2]] *= sx
        out[:, [1, 3]] *= sy
    out[:, [0, 2]] = np.clip(out[:, [0, 2]], 0.0, meta["orig_w"])
    out[:, [1, 3]] = np.clip(out[:, [1, 3]], 0.0, meta["orig_h"])
    return out


def decode_detector_outputs(
    outputs: list[np.ndarray],
    contract: DetectorContract,
    meta: dict[str, float],
) -> tuple[np.ndarray, np.ndarray]:
    """Decode raw ONNX detector outputs to ``(boxes_xyxy [K, 4], scores [K])`` in original pixels."""
    fmt = contract.output_format
    conf_th = contract.conf_threshold

    if fmt == "yolo_raw":
        raw = np.asarray(outputs[0], dtype=np.float32)
        if raw.ndim != 3 or raw.shape[0] != 1:
            raise ContractVerificationError(f"Unexpected yolo_raw shape: {list(raw.shape)}")
        # [1, 4+nc, N] -> [N, 4+nc]
        pred = raw[0].T if raw.shape[1] < raw.shape[2] else raw[0]
        if pred.shape[1] < 5:
            raise ContractVerificationError(f"yolo_raw needs >=5 channels, got {pred.shape}")
        cx, cy, bw, bh = pred[:, 0], pred[:, 1], pred[:, 2], pred[:, 3]
        cls_scores = pred[:, 4:]
        # If outputs look like raw logits outside [0, 1], apply sigmoid
        if cls_scores.size > 0 and (float(cls_scores.min()) < -0.05 or float(cls_scores.max()) > 1.05):
            cls_scores = _sigmoid(cls_scores)
        cls_ids = np.argmax(cls_scores, axis=1)
        scores = np.max(cls_scores, axis=1)

        mask = scores >= conf_th
        if not np.any(mask):
            return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        cx, cy, bw, bh = cx[mask], cy[mask], bw[mask], bh[mask]
        scores = scores[mask]
        cls_ids = cls_ids[mask]

        # Handle normalized [0, 1] boxes if a custom export produced them
        if float(max(cx.max(), cy.max(), bw.max(), bh.max())) <= 2.0:
            scale_sz = meta["imgsz"]
            cx, cy, bw, bh = cx * scale_sz, cy * scale_sz, bw * scale_sz, bh * scale_sz

        xyxy = np.stack([cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1)
        xyxy = _unmap_boxes_to_orig(xyxy, meta)
        keep = greedy_nms(
            xyxy,
            scores,
            iou_threshold=contract.nms_iou,
            max_det=contract.max_det,
            class_ids=cls_ids,
            class_agnostic=contract.class_agnostic,
        )
        return xyxy[keep], scores[keep]

    if fmt == "rtdetr":
        if len(outputs) == 2:
            logits = np.asarray(outputs[0], dtype=np.float32)[0]  # [Q, C]
            boxes = np.asarray(outputs[1], dtype=np.float32)[0]  # [Q, 4] cx,cy,w,h
            probs = _sigmoid(logits) if (logits.size > 0 and (logits.min() < 0.0 or logits.max() > 1.0)) else logits
            cls_ids = np.argmax(probs, axis=1)
            scores = np.max(probs, axis=1)
        elif len(outputs) == 1:
            pred = np.asarray(outputs[0], dtype=np.float32)[0]  # [Q, 4+nc]
            boxes = pred[:, :4]
            cls_scores = pred[:, 4:]
            probs = (
                _sigmoid(cls_scores)
                if (cls_scores.size > 0 and (cls_scores.min() < -0.05 or cls_scores.max() > 1.05))
                else cls_scores
            )
            cls_ids = np.argmax(probs, axis=1)
            scores = np.max(probs, axis=1)
        else:
            raise ContractVerificationError(f"rtdetr expects 1 or 2 outputs, got {len(outputs)}")

        mask = scores >= conf_th
        if not np.any(mask):
            return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        boxes = boxes[mask]
        scores = scores[mask]
        cls_ids = cls_ids[mask]

        cx, cy, bw, bh = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        if float(max(cx.max(), cy.max(), bw.max(), bh.max())) <= 2.0:
            # Normalized [0, 1] cx,cy,w,h in input space
            cx = cx * meta["imgsz"]
            cy = cy * meta["imgsz"]
            bw = bw * meta["imgsz"]
            bh = bh * meta["imgsz"]
        xyxy = np.stack([cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1)
        xyxy = _unmap_boxes_to_orig(xyxy, meta)
        keep = greedy_nms(
            xyxy,
            scores,
            iou_threshold=contract.nms_iou,
            max_det=contract.max_det,
            class_ids=cls_ids,
            class_agnostic=contract.class_agnostic,
        )
        return xyxy[keep], scores[keep]

    if fmt == "onnx_nms":
        arr = np.asarray(outputs[0], dtype=np.float32)
        if arr.ndim == 3:
            arr = arr[0]
        if arr.ndim != 2 or arr.shape[1] != 6:
            raise ContractVerificationError(f"Unexpected onnx_nms shape: {list(arr.shape)}")
        scores = arr[:, 4]
        mask = scores >= conf_th
        if not np.any(mask):
            return np.zeros((0, 4), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        xyxy = _unmap_boxes_to_orig(arr[mask, :4], meta)
        scores = scores[mask]
        order = np.argsort(-scores)[: contract.max_det]
        return xyxy[order], scores[order]

    raise ContractVerificationError(f"Unsupported detector output_format: {fmt!r}")


def _load_yolo_gt_boxes(label_path: Path, width: int, height: int) -> tuple[np.ndarray, list[int]]:
    boxes: list[list[float]] = []
    cls_ids: list[int] = []
    if label_path.exists():
        for line in label_path.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split()
            if len(parts) < 5:
                continue
            cid = int(float(parts[0]))
            cx, cy, bw, bh = map(float, parts[1:5])
            x1 = (cx - bw / 2.0) * width
            y1 = (cy - bh / 2.0) * height
            x2 = (cx + bw / 2.0) * width
            y2 = (cy + bh / 2.0) * height
            boxes.append([x1, y1, x2, y2])
            cls_ids.append(cid)
    if not boxes:
        return np.zeros((0, 4), dtype=np.float32), []
    return np.asarray(boxes, dtype=np.float32), cls_ids


def compute_detection_metrics_at_50(
    gt_per_image: list[np.ndarray],
    preds_per_image: list[tuple[np.ndarray, np.ndarray]],
    iou_thresh: float = 0.50,
) -> dict[str, Any]:
    """Exact pure-NumPy COCO 101-point mAP@50, Precision@0.5, Recall@0.5, F1@0.5."""
    total_gt = sum(len(g) for g in gt_per_image)
    flat_preds: list[tuple[float, int, np.ndarray]] = []
    for img_idx, (boxes, scores) in enumerate(preds_per_image):
        for b, s in zip(boxes, scores):
            flat_preds.append((float(s), img_idx, b))

    flat_preds.sort(key=lambda item: -item[0])
    matched_flags = [np.zeros(len(g), dtype=bool) for g in gt_per_image]

    tp = np.zeros(len(flat_preds), dtype=np.float64)
    fp = np.zeros(len(flat_preds), dtype=np.float64)

    for idx, (_score, img_idx, box) in enumerate(flat_preds):
        gt_boxes = gt_per_image[img_idx]
        if len(gt_boxes) == 0:
            fp[idx] = 1.0
            continue
        ious = _box_iou_matrix(box[None, :], gt_boxes)[0]
        ious = np.where(matched_flags[img_idx], -1.0, ious)
        best_g = int(np.argmax(ious))
        if ious[best_g] >= iou_thresh:
            matched_flags[img_idx][best_g] = True
            tp[idx] = 1.0
        else:
            fp[idx] = 1.0

    tp_cum = np.cumsum(tp)
    fp_cum = np.cumsum(fp)
    total_pred = len(flat_preds)

    if total_gt == 0:
        precision = 1.0 if total_pred == 0 else 0.0
        recall = 1.0
        ap50 = 1.0 if total_pred == 0 else 0.0
    elif total_pred == 0:
        precision = 0.0
        recall = 0.0
        ap50 = 0.0
    else:
        prec_curve = tp_cum / np.maximum(1.0, tp_cum + fp_cum)
        rec_curve = tp_cum / float(total_gt)
        precision = float(tp_cum[-1] / total_pred)
        recall = float(tp_cum[-1] / total_gt)

        # Monotonic precision envelope + 101-point COCO interpolation
        mrec = np.concatenate(([0.0], rec_curve, [1.0]))
        mpre = np.concatenate(([0.0], prec_curve, [0.0]))
        for i in range(len(mpre) - 2, -1, -1):
            mpre[i] = max(mpre[i], mpre[i + 1])
        recall_grid = np.linspace(0.0, 1.0, 101)
        idx_grid = np.searchsorted(mrec, recall_grid, side="left")
        idx_grid = np.clip(idx_grid, 0, len(mpre) - 1)
        ap50 = float(np.mean(mpre[idx_grid]))

    f1 = 2.0 * precision * recall / max(1e-9, precision + recall)
    return {
        "map50": round(ap50, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "total_gt": int(total_gt),
        "total_pred": int(total_pred),
        "tp": int(tp.sum()) if len(tp) else 0,
    }


# ---------------------------------------------------------------------------
# Pure-NumPy ROC AUC (Mann-Whitney U with exact tie handling — zero sklearn!)
# ---------------------------------------------------------------------------


def compute_roc_auc_numpy(y_true: np.ndarray, y_score: np.ndarray) -> float:
    """Exact ROC AUC via Mann-Whitney U statistic with average ranks for ties."""
    y_t = np.asarray(y_true, dtype=np.int64).ravel()
    y_s = np.asarray(y_score, dtype=np.float64).ravel()
    n_pos = int(np.sum(y_t == 1))
    n_neg = int(np.sum(y_t == 0))
    if n_pos == 0 or n_neg == 0:
        return 0.0

    order = np.argsort(y_s, kind="mergesort")
    sorted_scores = y_s[order]
    sorted_labels = y_t[order]

    # Assign 1-based average ranks for tied values
    n = len(sorted_scores)
    ranks = np.empty(n, dtype=np.float64)
    i = 0
    while i < n:
        j = i + 1
        while j < n and sorted_scores[j] == sorted_scores[i]:
            j += 1
        avg_rank = 0.5 * (i + 1 + j)
        ranks[i:j] = avg_rank
        i = j

    sum_pos_ranks = float(np.sum(ranks[sorted_labels == 1]))
    u_stat = sum_pos_ranks - n_pos * (n_pos + 1) / 2.0
    return float(u_stat / (n_pos * n_neg))


# ---------------------------------------------------------------------------
# Stratified Deterministic Subsampling
# ---------------------------------------------------------------------------


def _list_images(img_dir: Path) -> list[Path]:
    if not img_dir.exists():
        return []
    return sorted(
        p for p in img_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")
    )


def _sample_deterministic(items: list[Any], limit: int | None, seed: int) -> list[Any]:
    if limit is None or limit <= 0 or len(items) <= limit:
        return list(items)
    rng = random.Random(seed)
    indices = sorted(rng.sample(range(len(items)), limit))
    return [items[i] for i in indices]


def _stratified_sample_queries(
    queries: list[dict[str, Any]], limit: int | None, seed: int
) -> list[dict[str, Any]]:
    """Deterministic stratified sampling across lookalike_group and product_id."""
    if limit is None or limit <= 0 or len(queries) <= limit:
        return list(queries)
    rng = random.Random(seed)
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in queries:
        key = str(q.get("lookalike_group") or q.get("product_id") or "default")
        buckets[key].append(q)

    # Shuffle each bucket deterministically then round-robin pick
    bucket_keys = sorted(buckets.keys())
    for k in bucket_keys:
        rng.shuffle(buckets[k])

    selected: list[dict[str, Any]] = []
    idx = 0
    while len(selected) < limit:
        progressed = False
        for k in bucket_keys:
            if idx < len(buckets[k]):
                selected.append(buckets[k][idx])
                progressed = True
                if len(selected) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    return selected


# ---------------------------------------------------------------------------
# Evaluation Stages: Detector, Embedder, End-to-End
# ---------------------------------------------------------------------------


class OnnxDetectorRunner:
    def __init__(self, model_path: Path, contract: DetectorContract, threads: int = 4):
        self.contract = contract
        self.session = create_ort_session(model_path, threads=threads)
        self.input_names = {inp.name for inp in self.session.get_inputs()}

    def predict(self, img: Image.Image) -> tuple[np.ndarray, np.ndarray]:
        tensor, meta = preprocess_detector_image(img, self.contract)
        feeds: dict[str, Any] = {self.contract.input_name: tensor}
        if "orig_target_sizes" in self.input_names:
            feeds["orig_target_sizes"] = np.array(
                [[int(meta["imgsz"]), int(meta["imgsz"])]], dtype=np.int64
            )
        outputs = self.session.run(self.contract.output_names, feeds)
        return decode_detector_outputs(outputs, self.contract, meta)


class OnnxEmbedderRunner:
    def __init__(self, model_path: Path, contract: EmbedderContract, threads: int = 4):
        self.contract = contract
        self.session = create_ort_session(model_path, threads=threads)

    def embed_images(self, images: list[Image.Image]) -> np.ndarray:
        if not images:
            return np.zeros((0, self.contract.dim), dtype=np.float32)
        bs = max(1, self.contract.batch_size)
        chunks: list[np.ndarray] = []
        for i in range(0, len(images), bs):
            batch_tensor = preprocess_embedder_batch(images[i : i + bs], self.contract)
            raw = self.session.run(
                [self.contract.output_name],
                {self.contract.input_name: batch_tensor},
            )[0]
            arr = np.asarray(raw, dtype=np.float32)
            if self.contract.pooling == "pooled":
                vecs = arr
            elif self.contract.pooling == "cls":
                vecs = arr[:, 0, :]
            elif self.contract.pooling == "mean":
                vecs = arr.mean(axis=1)
            else:
                raise ContractVerificationError(f"Unknown pooling: {self.contract.pooling!r}")
            chunks.append(l2_normalize_rows(vecs))
        return np.concatenate(chunks, axis=0)


def _eval_detector_split(
    runner: OnnxDetectorRunner,
    images_dir: Path,
    labels_dir: Path,
    scene_limit: int | None,
    seed: int,
    prefer_prefix: str | None = None,
) -> dict[str, Any]:
    all_imgs = _list_images(images_dir)
    if prefer_prefix:
        prefixed = [p for p in all_imgs if p.name.startswith(prefer_prefix)]
        if prefixed:
            all_imgs = prefixed
    selected = _sample_deterministic(all_imgs, scene_limit, seed)
    if not selected:
        raise ContractVerificationError(f"No evaluation images found in {images_dir}")

    gt_list: list[np.ndarray] = []
    pred_list: list[tuple[np.ndarray, np.ndarray]] = []
    for img_path in selected:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            gt_boxes, _ = _load_yolo_gt_boxes(labels_dir / f"{img_path.stem}.txt", w, h)
            pred_boxes, pred_scores = runner.predict(rgb)
        gt_list.append(gt_boxes)
        pred_list.append((pred_boxes, pred_scores))

    metrics = compute_detection_metrics_at_50(gt_list, pred_list, iou_thresh=0.50)
    metrics["num_scenes"] = len(selected)
    return metrics


def evaluate_detector(
    model_path: Path,
    contract: DetectorContract,
    verification: ContractVerificationResult,
    dataset_dir: Path,
    tier: str,
    smoke_scenes: int,
    seed: int,
    threads: int,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    runner = OnnxDetectorRunner(model_path, contract, threads=threads)
    det_root = dataset_dir / "detector"
    if not det_root.exists():
        raise ContractVerificationError(f"Detector dataset directory missing: {det_root}")

    scene_limit = smoke_scenes if tier == "smoke" else None

    checkout_res = _eval_detector_split(
        runner=runner,
        images_dir=det_root / "images" / "test",
        labels_dir=det_root / "labels" / "test",
        scene_limit=scene_limit,
        seed=seed,
        prefer_prefix="vn_test_",
    )

    openset_imgs_dir = det_root / "images" / "openset_test"
    openset_lbls_dir = det_root / "labels" / "openset_test"
    openset_res: dict[str, Any] | None = None
    if openset_imgs_dir.exists() and _list_images(openset_imgs_dir):
        openset_res = _eval_detector_split(
            runner=runner,
            images_dir=openset_imgs_dir,
            labels_dir=openset_lbls_dir,
            scene_limit=scene_limit,
            seed=seed + 1,
        )

    metrics: dict[str, Any] = {
        "checkout_map50": checkout_res["map50"],
        "checkout_precision": checkout_res["precision"],
        "checkout_recall": checkout_res["recall"],
        "checkout_f1": checkout_res["f1"],
        "checkout_scenes": checkout_res["num_scenes"],
        "cpu_ms_detector": verification.cpu_4t_mean_ms,
        "onnx_size_mb": verification.onnx_size_mb,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    if openset_res is not None:
        metrics.update(
            {
                "openset_map50": openset_res["map50"],
                "openset_precision": openset_res["precision"],
                "openset_recall": openset_res["recall"],
                "openset_f1": openset_res["f1"],
                "openset_scenes": openset_res["num_scenes"],
            }
        )
    return metrics


def _load_a1_metadata(split_dir: Path, preferred_files: tuple[str, ...]) -> dict[str, Any]:
    for fname in preferred_files:
        p = split_dir / fname
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    raise ContractVerificationError(
        f"None of {preferred_files} found in {split_dir}"
    )


def _load_cropped_item(base_dir: Path, item: dict[str, Any], pad: float) -> Image.Image:
    with Image.open(base_dir / item["image"]) as im:
        rgb = im.convert("RGB")
        if item.get("bbox") is not None:
            return crop_with_padding(rgb, item["bbox"], pad=pad)
        return rgb.copy()


def _eval_a1_split(
    runner: OnnxEmbedderRunner,
    split_dir: Path,
    meta: dict[str, Any],
    use_7view: bool,
    query_limit: int | None,
    seed: int,
) -> dict[str, Any]:
    pad = runner.contract.crop_pad
    refs = meta["references"]
    queries = _stratified_sample_queries(meta["queries"], query_limit, seed)
    unknowns = _sample_deterministic(meta.get("unknown_queries", []), query_limit, seed + 7)

    gallery_imgs: list[Image.Image] = []
    gallery_skus: list[str] = []
    for ref in refs:
        im = _load_cropped_item(split_dir, ref, pad=pad)
        for vimg in index_augmentations(im, enabled=use_7view):
            gallery_imgs.append(vimg)
            gallery_skus.append(ref["product_id"])

    gallery_embs = runner.embed_images(gallery_imgs)
    unique_skus = sorted(set(gallery_skus))
    sku_to_idx = {s: idx for idx, s in enumerate(unique_skus)}
    gallery_sku_indices = np.asarray([sku_to_idx[s] for s in gallery_skus], dtype=np.int64)

    query_imgs = [_load_cropped_item(split_dir, q, pad=pad) for q in queries]
    query_embs = runner.embed_images(query_imgs)

    raw_sims = query_embs @ gallery_embs.T
    sku_sims = np.full((len(queries), len(unique_skus)), -2.0, dtype=np.float32)
    for si in range(len(unique_skus)):
        cols = np.where(gallery_sku_indices == si)[0]
        sku_sims[:, si] = raw_sims[:, cols].max(axis=1)

    order = np.argsort(-sku_sims, axis=1)

    # Multi-SKU look-alike groups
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

    for qi, q in enumerate(queries):
        gt_sku = q["product_id"]
        if gt_sku not in sku_to_idx:
            continue
        gt_idx = sku_to_idx[gt_sku]
        ranked = order[qi]
        top5 = ranked[:5]
        hit1 = int(ranked[0] == gt_idx)
        hit5 = int(gt_idx in top5)
        top1_hits += hit1
        top5_hits += hit5
        if hit5:
            rank_pos = int(np.where(top5 == gt_idx)[0][0]) + 1
            ap5_sum += 1.0 / rank_pos
        grp = q.get("lookalike_group") or ""
        if grp in multi_sku_groups:
            la_total += 1
            la_hits += hit1

    n_q = max(1, len(queries))
    out: dict[str, Any] = {
        "num_skus": len(unique_skus),
        "num_gallery_vectors": len(gallery_imgs),
        "num_queries": len(queries),
        "top1": round(top1_hits / n_q, 4),
        "top5": round(top5_hits / n_q, 4),
        "map5": round(ap5_sum / n_q, 4),
        "lookalike_num_queries": la_total,
        "lookalike_top1": round(la_hits / la_total, 4) if la_total > 0 else None,
    }

    if unknowns:
        unk_imgs = [_load_cropped_item(split_dir, u, pad=pad) for u in unknowns]
        unk_embs = runner.embed_images(unk_imgs)
        unk_max_sim = (unk_embs @ gallery_embs.T).max(axis=1)
        known_max_sim = sku_sims.max(axis=1)
        y_true = np.concatenate([np.ones(len(known_max_sim)), np.zeros(len(unk_max_sim))])
        y_score = np.concatenate([known_max_sim, unk_max_sim])
        out["num_unknown_queries"] = len(unknowns)
        out["unknown_auroc"] = round(compute_roc_auc_numpy(y_true, y_score), 4)

    return out


def evaluate_embedder(
    model_path: Path,
    contract: EmbedderContract,
    verification: ContractVerificationResult,
    dataset_dir: Path,
    tier: str,
    smoke_queries: int,
    use_7view: bool,
    seed: int,
    threads: int,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    runner = OnnxEmbedderRunner(model_path, contract, threads=threads)
    emb_root = dataset_dir / "embedder"
    a1_seen_dir = emb_root / "a1_seen"
    a1_openset_dir = emb_root / "a1_openset"
    if not a1_seen_dir.exists():
        raise ContractVerificationError(f"Embedder a1_seen directory missing: {a1_seen_dir}")

    query_limit = smoke_queries if tier == "smoke" else None
    seen_meta = _load_a1_metadata(a1_seen_dir, ("metadata.json", "manifest.json"))
    seen_res = _eval_a1_split(
        runner=runner,
        split_dir=a1_seen_dir,
        meta=seen_meta,
        use_7view=use_7view,
        query_limit=query_limit,
        seed=seed,
    )

    metrics: dict[str, Any] = {
        "seen_top1": seen_res["top1"],
        "seen_top5": seen_res["top5"],
        "seen_map5": seen_res["map5"],
        "seen_queries": seen_res["num_queries"],
        "use_7view_gallery": use_7view,
        "cpu_ms_per_crop": verification.cpu_4t_mean_ms,
        "onnx_size_mb": verification.onnx_size_mb,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }
    if seen_res["lookalike_top1"] is not None:
        metrics["lookalike_top1"] = seen_res["lookalike_top1"]
        metrics["lookalike_queries"] = seen_res["lookalike_num_queries"]

    if a1_openset_dir.exists():
        openset_meta = _load_a1_metadata(
            a1_openset_dir, ("openset_eval.json", "metadata.json", "manifest.json")
        )
        openset_res = _eval_a1_split(
            runner=runner,
            split_dir=a1_openset_dir,
            meta=openset_meta,
            use_7view=use_7view,
            query_limit=query_limit,
            seed=seed + 13,
        )
        metrics["openset_top1"] = openset_res["top1"]
        metrics["openset_top5"] = openset_res["top5"]
        metrics["openset_queries"] = openset_res["num_queries"]
        if "unknown_auroc" in openset_res:
            metrics["unknown_auroc"] = openset_res["unknown_auroc"]
            metrics["unknown_queries"] = openset_res["num_unknown_queries"]

    return metrics


def evaluate_end_to_end(
    det_path: Path,
    det_contract: DetectorContract,
    det_ver: ContractVerificationResult,
    emb_path: Path,
    emb_contract: EmbedderContract,
    emb_ver: ContractVerificationResult,
    dataset_dir: Path,
    tier: str,
    smoke_scenes: int,
    use_7view: bool,
    seed: int,
    threads: int,
) -> dict[str, Any]:
    """End-to-end Detect-then-Embed Checkout F1 on multiclass checkout test scenes."""
    t0 = time.perf_counter()
    det_runner = OnnxDetectorRunner(det_path, det_contract, threads=threads)
    emb_runner = OnnxEmbedderRunner(emb_path, emb_contract, threads=threads)

    a1_seen_dir = dataset_dir / "embedder" / "a1_seen"
    mc_yaml_path = dataset_dir / "detector" / "data_multiclass.yaml"
    mc_imgs_dir = dataset_dir / "detector" / "multiclass" / "images" / "test"
    mc_lbls_dir = dataset_dir / "detector" / "multiclass" / "labels" / "test"
    if not mc_yaml_path.exists() or not mc_imgs_dir.exists():
        raise ContractVerificationError(
            f"End-to-end multiclass checkout test split missing under {dataset_dir / 'detector'}"
        )

    mc_yaml = yaml.safe_load(mc_yaml_path.read_text(encoding="utf-8"))
    class_names = {int(k): str(v) for k, v in mc_yaml["names"].items()}

    # Build reference gallery
    seen_meta = _load_a1_metadata(a1_seen_dir, ("metadata.json", "manifest.json"))
    gallery_imgs: list[Image.Image] = []
    gallery_skus: list[str] = []
    for ref in seen_meta["references"]:
        im = _load_cropped_item(a1_seen_dir, ref, pad=emb_contract.crop_pad)
        for vimg in index_augmentations(im, enabled=use_7view):
            gallery_imgs.append(vimg)
            gallery_skus.append(ref["product_id"])
    gallery_embs = emb_runner.embed_images(gallery_imgs)
    unique_skus = sorted(set(gallery_skus))
    sku_to_idx = {s: idx for idx, s in enumerate(unique_skus)}
    gallery_sku_indices = np.asarray([sku_to_idx[s] for s in gallery_skus], dtype=np.int64)

    scene_limit = smoke_scenes if tier == "smoke" else None
    img_paths = _sample_deterministic(_list_images(mc_imgs_dir), scene_limit, seed)
    if not img_paths:
        raise ContractVerificationError(f"No multiclass checkout images found in {mc_imgs_dir}")

    total_gt = 0
    total_pred = 0
    box_tp = 0
    e2e_tp = 0

    for img_path in img_paths:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            gt_boxes, gt_cids = _load_yolo_gt_boxes(mc_lbls_dir / f"{img_path.stem}.txt", w, h)
            gt_skus = [class_names[cid] for cid in gt_cids]
            total_gt += len(gt_boxes)

            pred_boxes, pred_scores = det_runner.predict(rgb)
            if len(pred_boxes) == 0:
                continue
            order = np.argsort(-pred_scores)
            pred_boxes = pred_boxes[order]
            total_pred += len(pred_boxes)

            crops = [
                crop_with_padding(
                    rgb,
                    [float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])],
                    pad=emb_contract.crop_pad,
                )
                for b in pred_boxes
            ]
            q_embs = emb_runner.embed_images(crops)
            raw_sims = q_embs @ gallery_embs.T
            sku_sims = np.full((len(crops), len(unique_skus)), -2.0, dtype=np.float32)
            for si in range(len(unique_skus)):
                cols = np.where(gallery_sku_indices == si)[0]
                sku_sims[:, si] = raw_sims[:, cols].max(axis=1)
            pred_skus = [unique_skus[int(i)] for i in np.argmax(sku_sims, axis=1)]

            if len(gt_boxes) == 0:
                continue
            iou_mat = _box_iou_matrix(pred_boxes, gt_boxes)
            matched_gt = np.zeros(len(gt_boxes), dtype=bool)
            for pi in range(len(pred_boxes)):
                ious = np.where(matched_gt, -1.0, iou_mat[pi])
                best_g = int(np.argmax(ious))
                if ious[best_g] >= 0.50:
                    matched_gt[best_g] = True
                    box_tp += 1
                    if pred_skus[pi] == gt_skus[best_g]:
                        e2e_tp += 1

    e2e_prec = e2e_tp / max(1, total_pred)
    e2e_rec = e2e_tp / max(1, total_gt)
    e2e_f1 = 2.0 * e2e_prec * e2e_rec / max(1e-9, e2e_prec + e2e_rec)
    matched_top1 = e2e_tp / max(1, box_tp)
    projected_5crop_ms = det_ver.cpu_4t_mean_ms + 5.0 * emb_ver.cpu_4t_mean_ms

    return {
        "num_scenes": len(img_paths),
        "total_gt_items": int(total_gt),
        "total_detected_boxes": int(total_pred),
        "detector_box_recall_at_50": round(box_tp / max(1, total_gt), 4),
        "matched_box_top1": round(matched_top1, 4),
        "checkout_precision": round(e2e_prec, 4),
        "checkout_recall": round(e2e_rec, 4),
        "checkout_f1": round(e2e_f1, 4),
        "projected_5crop_scan_ms": round(projected_5crop_ms, 2),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


# ---------------------------------------------------------------------------
# Gate Evaluation & Markdown Scorecard Rendering
# ---------------------------------------------------------------------------


def evaluate_checks(
    metrics_by_stage: dict[str, dict[str, Any]],
    thresholds_cfg: dict[str, Any],
    tier: str,
    baseline_metrics: dict[str, Any] | None = None,
    max_regression_pp: float = 1.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """Evaluate threshold gates and baseline regression deltas."""
    tier_cfg = thresholds_cfg.get("tiers", {}).get(tier, {})
    checks: list[dict[str, Any]] = []
    all_passed = True

    for stage, stage_metrics in metrics_by_stage.items():
        stage_rules = tier_cfg.get(stage, {})
        base_stage = {}
        if baseline_metrics:
            if stage in baseline_metrics and isinstance(baseline_metrics[stage], dict):
                base_stage = baseline_metrics[stage]
            elif "metrics" in baseline_metrics and isinstance(
                baseline_metrics["metrics"].get(stage), dict
            ):
                base_stage = baseline_metrics["metrics"][stage]
            else:
                base_stage = baseline_metrics

        for metric_name, rule in stage_rules.items():
            if metric_name not in stage_metrics or stage_metrics[metric_name] is None:
                continue
            val = float(stage_metrics[metric_name])
            threshold_ok = True
            rule_str = ""
            is_higher_better = "min" in rule
            if "min" in rule:
                min_v = float(rule["min"])
                threshold_ok = threshold_ok and (val >= min_v)
                rule_str = f">= {min_v}"
            if "max" in rule:
                max_v = float(rule["max"])
                threshold_ok = threshold_ok and (val <= max_v)
                rule_str = f"<= {max_v}" if not rule_str else f"{rule_str} and <= {max_v}"

            delta: float | None = None
            reg_ok = True
            baseline_val: float | None = None
            if metric_name in base_stage and base_stage[metric_name] is not None:
                baseline_val = float(base_stage[metric_name])
                delta = val - baseline_val
                # Regression check applies to higher-is-better [0, 1] accuracy metrics
                if is_higher_better and (baseline_val - val) * 100.0 > max_regression_pp + 1e-9:
                    reg_ok = False

            passed = threshold_ok and reg_ok
            if not passed:
                all_passed = False

            checks.append(
                {
                    "stage": stage,
                    "metric": metric_name,
                    "value": round(val, 4),
                    "rule": rule_str,
                    "baseline": round(baseline_val, 4) if baseline_val is not None else None,
                    "delta": round(delta, 4) if delta is not None else None,
                    "threshold_passed": threshold_ok,
                    "regression_passed": reg_ok,
                    "passed": passed,
                }
            )

    return all_passed, checks


def render_markdown_scorecard(report: dict[str, Any]) -> str:
    """Render a concise GitHub-flavored Markdown scorecard for $GITHUB_STEP_SUMMARY."""
    status = report["status"]
    badge = "PASS" if status == "PASS" else "FAIL"
    lines: list[str] = [
        f"## ML Accuracy Gate Scorecard — **{badge}**",
        "",
        f"- **Tier**: `{report['tier']}` | **Mode**: `{report['mode']}` | **Seed**: `{report['seed']}` | **Total Time**: `{report['elapsed_sec']}s`",
        f"- **Max Regression Allowed**: `{report['max_regression_pp']} pp` | **ORT Version**: `{report.get('ort_version', 'unknown')}`",
        "",
    ]

    # Contract & Latency Summary
    if report.get("contracts"):
        lines.append("### Model Contracts & Pre-Eval Verification")
        lines.append("")
        lines.append("| Role | Name | Opset | Size (MB) | CPU 4t Latency (ms) | SHA-256 (prefix) |")
        lines.append("| --- | --- | ---: | ---: | ---: | --- |")
        for role, info in report["contracts"].items():
            ver = info["verification"]
            contract = info["contract"]
            lines.append(
                f"| `{role}` | `{contract['name']}` | {ver['opset_version']} | "
                f"{ver['onnx_size_mb']:.2f} | {ver['cpu_4t_mean_ms']:.2f} (med {ver['cpu_4t_median_ms']:.2f}) | "
                f"`{ver['sha256'][:12]}` |"
            )
        lines.append("")

    # Gate Checks Table
    if report.get("checks"):
        lines.append("### Acceptance & Regression Gates")
        lines.append("")
        lines.append("| Stage | Metric | Value | Gate | Baseline | Delta | Status |")
        lines.append("| --- | --- | ---: | --- | ---: | ---: | --- |")
        for c in report["checks"]:
            base_s = f"{c['baseline']:.4f}" if c["baseline"] is not None else "—"
            delta_s = (
                f"{c['delta']:+.4f}" if c["delta"] is not None else "—"
            )
            st = "PASS" if c["passed"] else ("REGRESSION" if not c["regression_passed"] else "FAIL")
            lines.append(
                f"| `{c['stage']}` | `{c['metric']}` | **{c['value']:.4f}** | `{c['rule']}` | "
                f"{base_s} | {delta_s} | **{st}** |"
            )
        lines.append("")

    if report.get("error"):
        lines.append("### Error")
        lines.append("")
        lines.append(f"```\n{report['error']}\n```")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Contract-driven, zero-PyTorch ONNX accuracy gate evaluator (#491)."
    )
    p.add_argument("--detector", type=str, default=None, help="Detector registry key, hf://, https://, or local .onnx path")
    p.add_argument("--detector-preset", type=str, default=None, help="Detector contract preset (e.g. yolo11-nc1-640, rtdetr-nc1-640, custom)")
    p.add_argument("--embedder", type=str, default=None, help="Embedder registry key, hf://, https://, or local .onnx path")
    p.add_argument("--embedder-preset", type=str, default=None, help="Embedder contract preset (e.g. siglip2-b16-224, dinov2-vits14-224, custom)")
    p.add_argument("--contract-override-json", type=str, default=None, help="JSON string overriding any contract field(s)")
    p.add_argument("--dataset", type=str, default="v2", help="Local dataset dir, registry dataset key (e.g. v2), or archive URI")
    p.add_argument("--tier", choices=["smoke", "full"], default="smoke", help="Evaluation tier")
    p.add_argument("--smoke-scenes", type=int, default=48, help="Stratified scene cap per detector split in smoke mode")
    p.add_argument("--smoke-queries", type=int, default=160, help="Stratified query cap per embedder split in smoke mode")
    p.add_argument("--use-7view", action="store_true", default=None, help="Force 7-view enrollment gallery (default: False in smoke, True in full)")
    p.add_argument("--no-7view", action="store_true", default=False, help="Force single-view enrollment gallery")
    p.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS_PATH, help="Path to thresholds.yaml")
    p.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH, help="Path to registry.yaml")
    p.add_argument("--baseline-json", type=Path, default=None, help="Optional baseline metrics JSON for regression gating")
    p.add_argument("--max-regression-pp", type=float, default=None, help="Max allowed accuracy drop vs baseline in percentage points")
    p.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Cache dir for downloaded models & datasets")
    p.add_argument("--threads", type=int, default=4, help="ORT intra-op CPU threads")
    p.add_argument("--seed", type=int, default=42, help="Deterministic seed for stratified sampling")
    p.add_argument("--output-json", type=Path, default=None, help="Write structured JSON report to this path")
    p.add_argument("--output-md", type=Path, default=None, help="Write Markdown scorecard to this path")
    p.add_argument("--no-github-summary", action="store_true", default=False, help="Do not append scorecard to $GITHUB_STEP_SUMMARY")
    return p


def run_gate(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    t_start = time.perf_counter()
    overrides: dict[str, Any] | None = None
    if args.contract_override_json:
        try:
            overrides = json.loads(args.contract_override_json)
        except json.JSONDecodeError as exc:
            raise ContractVerificationError(
                f"Invalid --contract-override-json: {exc}"
            ) from exc

    if not args.detector and not args.embedder:
        raise ContractVerificationError(
            "At least one of --detector or --embedder must be specified"
        )

    mode = (
        "end_to_end"
        if (args.detector and args.embedder)
        else ("detector" if args.detector else "embedder")
    )

    registry = load_registry(args.registry)
    thresholds_cfg = yaml.safe_load(args.thresholds.read_text(encoding="utf-8"))
    max_reg_pp = (
        float(args.max_regression_pp)
        if args.max_regression_pp is not None
        else float(thresholds_cfg.get("max_regression_pp", 1.0))
    )

    baseline_metrics: dict[str, Any] | None = None
    if args.baseline_json is not None:
        if not args.baseline_json.exists():
            raise ContractVerificationError(
                f"Baseline JSON file not found: {args.baseline_json}"
            )
        baseline_metrics = json.loads(args.baseline_json.read_text(encoding="utf-8"))

    args.cache_dir.mkdir(parents=True, exist_ok=True)
    contracts_info: dict[str, Any] = {}
    metrics_by_stage: dict[str, dict[str, Any]] = {}
    ort_version = "unknown"

    det_contract: DetectorContract | None = None
    det_path: Path | None = None
    det_ver: ContractVerificationResult | None = None

    emb_contract: EmbedderContract | None = None
    emb_path: Path | None = None
    emb_ver: ContractVerificationResult | None = None

    # 1. Resolve & strictly verify model contracts BEFORE touching dataset
    if args.detector:
        det_contract = resolve_detector_contract(
            args.detector,
            preset=args.detector_preset,
            overrides=overrides,
            registry=registry,
        )
        det_path = _resolve_file_uri(det_contract.uri, cache_dir=args.cache_dir, repo_type="model")
        det_ver = verify_detector_contract(det_path, det_contract, threads=args.threads)
        ort_version = det_ver.ort_version
        contracts_info["detector"] = {
            "contract": det_contract.to_dict(),
            "verification": det_ver.to_dict(),
        }

    if args.embedder:
        emb_contract = resolve_embedder_contract(
            args.embedder,
            preset=args.embedder_preset,
            overrides=overrides,
            registry=registry,
        )
        emb_path = _resolve_file_uri(emb_contract.uri, cache_dir=args.cache_dir, repo_type="model")
        emb_ver = verify_embedder_contract(emb_path, emb_contract, threads=args.threads)
        ort_version = emb_ver.ort_version
        contracts_info["embedder"] = {
            "contract": emb_contract.to_dict(),
            "verification": emb_ver.to_dict(),
        }

    # 2. Resolve dataset
    dataset_dir = resolve_dataset_dir(
        dataset_arg=args.dataset,
        cache_dir=args.cache_dir,
        registry=registry,
        need_detector=bool(args.detector),
        need_embedder=bool(args.embedder),
    )

    if args.no_7view:
        use_7view = False
    elif args.use_7view:
        use_7view = True
    else:
        use_7view = args.tier == "full"

    # 3. Run requested evaluation stages
    if det_contract and det_path and det_ver:
        metrics_by_stage["detector"] = evaluate_detector(
            model_path=det_path,
            contract=det_contract,
            verification=det_ver,
            dataset_dir=dataset_dir,
            tier=args.tier,
            smoke_scenes=args.smoke_scenes,
            seed=args.seed,
            threads=args.threads,
        )

    if emb_contract and emb_path and emb_ver:
        metrics_by_stage["embedder"] = evaluate_embedder(
            model_path=emb_path,
            contract=emb_contract,
            verification=emb_ver,
            dataset_dir=dataset_dir,
            tier=args.tier,
            smoke_queries=args.smoke_queries,
            use_7view=use_7view,
            seed=args.seed,
            threads=args.threads,
        )

    if det_contract and det_path and det_ver and emb_contract and emb_path and emb_ver:
        mc_yaml = dataset_dir / "detector" / "data_multiclass.yaml"
        if mc_yaml.exists():
            metrics_by_stage["end_to_end"] = evaluate_end_to_end(
                det_path=det_path,
                det_contract=det_contract,
                det_ver=det_ver,
                emb_path=emb_path,
                emb_contract=emb_contract,
                emb_ver=emb_ver,
                dataset_dir=dataset_dir,
                tier=args.tier,
                smoke_scenes=args.smoke_scenes,
                use_7view=use_7view,
                seed=args.seed,
                threads=args.threads,
            )

    passed, checks = evaluate_checks(
        metrics_by_stage=metrics_by_stage,
        thresholds_cfg=thresholds_cfg,
        tier=args.tier,
        baseline_metrics=baseline_metrics,
        max_regression_pp=max_reg_pp,
    )

    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "PASS" if passed else "FAIL",
        "exit_code": EXIT_PASS if passed else EXIT_GATE_FAIL,
        "mode": mode,
        "tier": args.tier,
        "seed": args.seed,
        "ort_version": ort_version,
        "max_regression_pp": max_reg_pp,
        "elapsed_sec": round(time.perf_counter() - t_start, 2),
        "contracts": contracts_info,
        "metrics": metrics_by_stage,
        "checks": checks,
    }
    return report["exit_code"], report


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    t_start = time.perf_counter()
    try:
        exit_code, report = run_gate(args)
    except ContractVerificationError as exc:
        exit_code = EXIT_CONTRACT_ERROR
        report = {
            "schema_version": 1,
            "status": "ERROR",
            "exit_code": EXIT_CONTRACT_ERROR,
            "mode": "unknown",
            "tier": args.tier,
            "seed": args.seed,
            "max_regression_pp": args.max_regression_pp or 1.0,
            "elapsed_sec": round(time.perf_counter() - t_start, 2),
            "error": str(exc),
            "contracts": {},
            "metrics": {},
            "checks": [],
        }
    except Exception as exc:
        exit_code = EXIT_CONTRACT_ERROR
        report = {
            "schema_version": 1,
            "status": "ERROR",
            "exit_code": EXIT_CONTRACT_ERROR,
            "mode": "unknown",
            "tier": args.tier,
            "seed": args.seed,
            "max_regression_pp": args.max_regression_pp or 1.0,
            "elapsed_sec": round(time.perf_counter() - t_start, 2),
            "error": f"{type(exc).__name__}: {exc}",
            "contracts": {},
            "metrics": {},
            "checks": [],
        }

    md = render_markdown_scorecard(report)

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2), encoding="utf-8")

    if args.output_md:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md, encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary and not args.no_github_summary:
        with open(gh_summary, "a", encoding="utf-8") as f:
            f.write("\n" + md + "\n")

    print(md)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
