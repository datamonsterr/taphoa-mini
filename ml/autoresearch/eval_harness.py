"""Locked V4 recognition metrics. Use --unlock-test only for the final check."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import platform
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB

MANIFEST = Path(__file__).with_name("benchmark_manifest.json")
BENCHMARK_ROOT = Path.home() / ".cache" / "taphoa-ml" / "autoresearch_benchmark"
REFERENCES = BENCHMARK_ROOT.parent / "references_100_v2"
SPLITS = ("photoreal_train", "val_dev", "locked_test", "unseen_index_test")
MATCH_IOU = 0.50

DEFAULT_CONFIG: dict[str, Any] = {
    "detector_conf": 0.25,
    "detector_nms_iou": 0.45,
    "detector_format": "raw_xywh",
    "detector_size": 640,
    "max_detections": 64,
    "min_box_side": 12,
    "crop_pads": [0.08],
    "background_threshold": None,
    "rerank_top_k": 0,
    "rerank_weight": 0.0,
    "embedder_size": 224,
    "embedder_mean": [0.5, 0.5, 0.5],
    "embedder_std": [0.5, 0.5, 0.5],
    "embedder_letterbox": True,
    "embedder_batch": 16,
    "cpu_threads": 4,
}


def sha256_file(path: Path) -> str:
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _check_digest(actual: str, expected: str, label: str) -> None:
    if actual != expected:
        raise ValueError(f"SHA-256 mismatch for {label}")


def _relative_path(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if Path(name).is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError(f"Artifact path escapes its root: {name}")
    return path


def verify_integrity(
    manifest_path: Path = MANIFEST, benchmark_root: Path = BENCHMARK_ROOT
) -> dict[str, Any]:
    """Verify the approved manifest, this harness and all four split manifests."""
    manifest_path, benchmark_root = Path(manifest_path), Path(benchmark_root)
    lock_path = manifest_path.with_suffix(".sha256")
    expected = lock_path.read_text(encoding="utf-8").split()
    if not expected or not re.fullmatch(r"[0-9a-f]{64}", expected[0]):
        raise ValueError(f"Invalid SHA-256 lock: {lock_path}")
    raw = manifest_path.read_bytes()
    _check_digest(hashlib.sha256(raw).hexdigest(), expected[0], manifest_path.name)
    manifest = json.loads(raw)
    if manifest.get("schema_version") != 1 or set(manifest.get("splits", {})) != set(SPLITS):
        raise ValueError("Unsupported benchmark manifest schema or missing splits")
    _check_digest(sha256_file(Path(__file__)), manifest["eval_harness_sha256"], "eval_harness.py")

    seen, unseen = set(manifest["seen_skus"]), set(manifest["unseen_skus"])
    if not seen or not unseen or seen & unseen:
        raise ValueError("Benchmark SKU groups must be nonempty and disjoint")
    families: set[str] = set()
    for name in SPLITS:
        split = manifest["splits"][name]
        ids = set(split["family_ids"])
        if len(ids) != len(split["family_ids"]) or ids & families:
            raise ValueError(f"Duplicate or overlapping family IDs in {name}")
        families.update(ids)
        path = _relative_path(benchmark_root, split["path"])
        _check_digest(sha256_file(path), split["sha256"], name)
    return manifest


def load_split(
    root: Path, manifest: dict[str, Any], name: str, *, unlock_test: bool = False
) -> list[dict[str, Any]]:
    if name == "locked_test" and not unlock_test:
        raise ValueError("locked_test requires --unlock-test")
    meta = manifest["splits"][name]
    raw = _relative_path(root, meta["path"]).read_bytes()
    _check_digest(hashlib.sha256(raw).hexdigest(), meta["sha256"], name)
    rows = json.loads(raw)
    if not rows or {row["family_id"] for row in rows} != set(meta["family_ids"]):
        raise ValueError(f"Family membership differs from manifest in {name}")
    if len({row["scene_id"] for row in rows}) != len(rows):
        raise ValueError(f"Duplicate scene IDs in {name}")
    if Counter(str(len(row["items"])) for row in rows) != Counter(meta["item_count_histogram"]):
        raise ValueError(f"Item count histogram differs from manifest in {name}")
    seen, unseen = set(manifest["seen_skus"]), set(manifest["unseen_skus"])
    unseen_families = set()
    for row in rows:
        skus = {item["sku_id"] for item in row["items"]} | set(row.get("planned_skus", []))
        if skus - (seen | unseen) or (skus & unseen and name != "unseen_index_test"):
            raise ValueError(f"Invalid SKU membership for {row['scene_id']} in {name}")
        if skus & unseen:
            unseen_families.add(row["family_id"])
    if name == "unseen_index_test" and unseen_families != set(meta["family_ids"]):
        raise ValueError("Every unseen_index_test family must contain a planned or annotated unseen SKU")
    return rows


def read_scene(root: Path, scene: dict[str, Any]) -> Image.Image:
    raw = _relative_path(root, scene["image_path"]).read_bytes()
    _check_digest(hashlib.sha256(raw).hexdigest(), scene["image_sha256"], scene["image_path"])
    with Image.open(io.BytesIO(raw)) as image:
        rgb = image.convert("RGB")
    for item in scene["items"]:
        x1, y1, x2, y2 = item["bbox"]
        if not (0 <= x1 < x2 <= rgb.width and 0 <= y1 < y2 <= rgb.height):
            raise ValueError(f"Invalid bounding box in {scene['scene_id']}: {item['bbox']}")
    return rgb


def _iou_matrix(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    first = first.reshape(-1, 4)
    second = second.reshape(-1, 4)
    corner = np.maximum(first[:, None, :2], second[:, :2])
    edge = np.minimum(first[:, None, 2:], second[:, 2:])
    intersection = np.maximum(edge - corner, 0).prod(axis=2)
    area1 = np.maximum(first[:, 2:] - first[:, :2], 0).prod(axis=1)
    area2 = np.maximum(second[:, 2:] - second[:, :2], 0).prod(axis=1)
    union = area1[:, None] + area2 - intersection
    return np.divide(intersection, union, out=np.zeros_like(intersection), where=union > 0)


def _match(ious: np.ndarray, eligible: np.ndarray) -> list[tuple[int, int]]:
    """Maximum-cardinality 1:1 matching, preferring higher IoU among edge choices."""
    order = np.argsort(-ious, axis=1, kind="stable")
    matched: dict[int, int] = {}

    def assign(prediction: int, visited: set[int]) -> bool:
        for truth in order[prediction]:
            if truth in visited or not eligible[prediction, truth]:
                continue
            visited.add(truth)
            if truth not in matched or assign(matched[truth], visited):
                matched[int(truth)] = prediction
                return True
        return False

    # Visit detections in confidence order when confidence is available upstream.
    for prediction in range(len(ious)):
        assign(prediction, set())
    return [(prediction, truth) for truth, prediction in matched.items()]


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def scene_metrics(
    items: list[dict[str, Any]],
    predictions: list[dict[str, Any]],
    *,
    focus_skus: set[str] | None = None,
) -> dict[str, Any]:
    """Score one scene. Focus restricts identity metrics; box/count cover the basket."""
    stats = _scene_counts(items, predictions, focus_skus=focus_skus)
    return _summarize(stats)


def _scene_counts(
    items: list[dict[str, Any]],
    predictions: list[dict[str, Any]],
    *,
    focus_skus: set[str] | None = None,
) -> Counter:
    ious = _iou_matrix(
        np.asarray([p["bbox"] for p in predictions], dtype=float),
        np.asarray([item["bbox"] for item in items], dtype=float),
    )
    localized = _match(ious, ious >= MATCH_IOU)
    gt_skus = [row["sku_id"] for row in items]
    ranked = [row["ranked_skus"] for row in predictions]
    pred_skus = [row[0] if row else None for row in ranked]
    gt_focus = [focus_skus is None or sku in focus_skus for sku in gt_skus]
    pred_focus = [focus_skus is None or sku in focus_skus for sku in pred_skus]
    correct_sku = np.equal.outer(np.asarray(pred_skus, dtype=object), np.asarray(gt_skus, dtype=object))
    correct_sku &= np.logical_and.outer(pred_focus, gt_focus)
    recognized = _match(ious, (ious >= MATCH_IOU) & correct_sku)
    localized_focus = [(p, t) for p, t in localized if gt_focus[t]]
    return Counter(
        scenes=1,
        ground_truth=len(items),
        predictions=len(predictions),
        localized=len(localized),
        identity_ground_truth=sum(gt_focus),
        identity_predictions=sum(pred_focus),
        recognized=len(recognized),
        localized_focus=len(localized_focus),
        top1=sum(pred_skus[p] == gt_skus[t] for p, t in localized_focus),
        top5=sum(gt_skus[t] in ranked[p][:5] for p, t in localized_focus),
        exact_count=int(len(items) == len(predictions)),
        count_error=abs(len(items) - len(predictions)),
    )


def _summarize(c: Counter) -> dict[str, Any]:
    return {
        "scenes": c["scenes"],
        "ground_truth_items": c["ground_truth"],
        "predicted_items": c["predictions"],
        "box_precision": _ratio(c["localized"], c["predictions"]),
        "box_recall": _ratio(c["localized"], c["ground_truth"]),
        "end_to_end_f1": _ratio(2 * c["recognized"], c["identity_ground_truth"] + c["identity_predictions"]),
        "top1": _ratio(c["top1"], c["localized_focus"]),
        "top5": _ratio(c["top5"], c["localized_focus"]),
        "exact_count_rate": _ratio(c["exact_count"], c["scenes"]),
        "count_mae": _ratio(c["count_error"], c["scenes"]),
    }


def unknown_auroc(seen_scores: list[float], unseen_scores: list[float]) -> float | None:
    """Pairwise AUC with half credit for ties. Higher score means more unknown."""
    if not len(seen_scores) or not len(unseen_scores):
        return None
    known = np.sort(seen_scores)
    smaller = np.searchsorted(known, unseen_scores, side="left")
    at_most = np.searchsorted(known, unseen_scores, side="right")
    return float((at_most + smaller).sum() / (2 * len(known) * len(unseen_scores)))


def load_config(path: Path | None) -> dict[str, Any]:
    config = DEFAULT_CONFIG.copy()
    if path is not None:
        raw = path.read_text(encoding="utf-8")
        if path.suffix.lower() in {".yaml", ".yml"}:
            import yaml

            overrides = yaml.safe_load(raw)
        else:
            overrides = json.loads(raw)
        if not isinstance(overrides, dict) or set(overrides) - config.keys():
            raise ValueError("Inference config must be a mapping of supported keys")
        config.update(overrides)

    def bounded(value: Any, low: float, high: float) -> bool:
        return type(value) in {int, float} and math.isfinite(value) and low <= value <= high

    for key in ("detector_conf", "detector_nms_iou", "rerank_weight"):
        if not bounded(config[key], 0, 1):
            raise ValueError(f"{key} must be between 0 and 1")
    threshold = config["background_threshold"]
    if threshold is not None and not bounded(threshold, -1, 1):
        raise ValueError("background_threshold must be null or between -1 and 1")
    for key in ("detector_size", "max_detections", "min_box_side", "embedder_size", "embedder_batch", "cpu_threads"):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if type(config["rerank_top_k"]) is not int or config["rerank_top_k"] < 0:
        raise ValueError("rerank_top_k must be a nonnegative integer")
    if config["detector_format"] not in ("raw_xywh", "xyxy"):
        raise ValueError("detector_format must be raw_xywh or xyxy")
    pads = config["crop_pads"]
    if not isinstance(pads, list) or not pads or not all(bounded(p, 0, 0.5) for p in pads):
        raise ValueError("crop_pads must be a nonempty list of padding fractions from 0 to 0.5")
    for key in ("embedder_mean", "embedder_std"):
        values = config[key]
        low = 0 if key == "embedder_mean" else np.finfo(np.float32).tiny
        if not isinstance(values, list) or len(values) != 3 or not all(bounded(v, low, 1) for v in values):
            raise ValueError(f"{key} must be a list of three valid RGB values")
    if type(config["embedder_letterbox"]) is not bool:
        raise ValueError("embedder_letterbox must be true or false")
    return config


def _resize_canvas(image: Image.Image, width: int, height: int, color: tuple, method: Any):
    scale = min(width / image.width, height / image.height)
    size = max(1, round(image.width * scale)), max(1, round(image.height * scale))
    offset = (width - size[0]) // 2, (height - size[1]) // 2
    canvas = Image.new("RGB", (width, height), color)
    canvas.paste(image.resize(size, method), offset)
    return canvas, scale, offset


def _crop(image: Image.Image, box: list[float] | np.ndarray, pad: float) -> Image.Image:
    x1, y1, x2, y2 = box
    dw, dh = pad * (x2 - x1), pad * (y2 - y1)
    return image.crop((
        max(0, math.floor(x1 - dw)), max(0, math.floor(y1 - dh)),
        min(image.width, math.ceil(x2 + dw)), min(image.height, math.ceil(y2 + dh)),
    ))


def _normalize(rows: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    return rows / np.maximum(norms, 1e-12)


def _onnx_input(session: Any, size: int) -> tuple[str, int, int, int | None]:
    info, = session.get_inputs()
    batch, channels, height, width = info.shape
    if channels != 3 or info.type != "tensor(float)":
        raise ValueError(f"Expected an NCHW RGB float32 ONNX input, received {info.shape} {info.type}")
    return info.name, height if isinstance(height, int) else size, width if isinstance(width, int) else size, (
        batch if isinstance(batch, int) else None
    )


def _detect(session: Any, image: Image.Image, cfg: dict[str, Any]) -> tuple[np.ndarray, float]:
    name, height, width, batch = _onnx_input(session, cfg["detector_size"])
    if batch not in (None, 1):
        raise ValueError("Detector must accept a single image")
    boxed, scale, (xoff, yoff) = _resize_canvas(image, width, height, (114, 114, 114), Image.Resampling.BILINEAR)
    tensor = np.ascontiguousarray(np.asarray(boxed, dtype=np.float32).transpose(2, 0, 1)[None] / 255)
    t0 = time.perf_counter()
    result = session.run(None, {name: tensor})[0]
    milliseconds = (time.perf_counter() - t0) * 1000
    rows = np.asarray(result[0] if result.ndim == 3 and result.shape[0] == 1 else result)
    columns = 5 if cfg["detector_format"] == "raw_xywh" else 6
    if rows.ndim != 2 or columns not in rows.shape:
        raise ValueError(f"Unexpected {cfg['detector_format']} ONNX output shape: {result.shape}")
    if rows.shape[1] != columns:
        rows = rows.T
    rows = rows[np.isfinite(rows).all(axis=1) & (rows[:, 4] >= cfg["detector_conf"])]
    boxes = rows[:, :4].astype(np.float64, copy=True)
    if cfg["detector_format"] == "raw_xywh":
        centers, half_size = boxes[:, :2].copy(), boxes[:, 2:] / 2
        boxes = np.column_stack((centers - half_size, centers + half_size))
    boxes = (boxes - np.array([xoff, yoff, xoff, yoff])) / scale
    boxes = np.clip(boxes, 0, [image.width, image.height, image.width, image.height])
    valid = ((boxes[:, 2:] - boxes[:, :2]) >= cfg["min_box_side"]).all(axis=1)
    order = np.flatnonzero(valid)
    order = order[np.argsort(-rows[order, 4], kind="stable")]
    kept = []
    while len(order) and len(kept) < cfg["max_detections"]:
        first, order = order[0], order[1:]
        kept.append(first)
        order = order[_iou_matrix(boxes[[first]], boxes[order])[0] <= cfg["detector_nms_iou"]]
    return boxes[kept], milliseconds


def _embed(
    session: Any, images: list[Image.Image], cfg: dict[str, Any]
) -> tuple[np.ndarray, float]:
    name, height, width, fixed_batch = _onnx_input(session, cfg["embedder_size"])
    mean, std = (np.asarray(cfg[key], dtype=np.float32) for key in ("embedder_mean", "embedder_std"))
    fill = tuple(round(value * 255) for value in cfg["embedder_mean"])
    tensors = []
    for image in images:
        if cfg["embedder_letterbox"]:
            image, _, _ = _resize_canvas(image, width, height, fill, Image.Resampling.BICUBIC)
        else:
            image = image.resize((width, height), Image.Resampling.BICUBIC)
        pixels = np.asarray(image, dtype=np.float32) / 255
        tensors.append(((pixels - mean) / std).transpose(2, 0, 1))
    batch_size = fixed_batch or cfg["embedder_batch"]
    parts, milliseconds = [], 0.0
    for start in range(0, len(tensors), batch_size):
        tensor = np.stack(tensors[start:start + batch_size])
        count = len(tensor)
        if fixed_batch and count < fixed_batch:
            tensor = np.pad(tensor, ((0, fixed_batch - count), (0, 0), (0, 0), (0, 0)))
        before = time.perf_counter()
        batch = session.run(None, {name: np.ascontiguousarray(tensor)})[0]
        milliseconds += (time.perf_counter() - before) * 1000
        if batch.ndim != 2 or len(batch) != len(tensor) or not np.isfinite(batch).all():
            raise ValueError("Embedder must return one finite vector per crop")
        parts.append(batch[:count].astype(np.float32, copy=False))
    return _normalize(np.concatenate(parts)), milliseconds


def _embed_boxes(
    session: Any, scene: Image.Image, boxes: Any, cfg: dict[str, Any]
) -> tuple[np.ndarray, float]:
    pads = cfg["crop_pads"]
    embeddings, elapsed = _embed(
        session, [_crop(scene, box, pad) for box in boxes for pad in pads], cfg
    )
    return _normalize(embeddings.reshape(len(boxes), len(pads), -1).mean(axis=1)), elapsed


class Gallery:
    def __init__(self, refs: dict[str, np.ndarray]):
        self.refs = refs
        self.skus = list(refs)
        self.centroids = _normalize(np.stack([refs[sku].mean(axis=0) for sku in self.skus]))

    def rank(self, vectors: np.ndarray, cfg: dict[str, Any]):
        similarities = vectors @ self.centroids.T
        ranking = np.argsort(-similarities, axis=1, kind="stable")
        results = []
        for vector, sims, order in zip(vectors, similarities, ranking, strict=True):
            top_k, weight = cfg["rerank_top_k"], cfg["rerank_weight"]
            if top_k > 1 and weight > 0:
                head = order[:top_k]
                adjusted = [
                    (1 - weight) * sims[i] + weight * (self.refs[self.skus[i]] @ vector).max()
                    for i in head
                ]
                order[:top_k] = head[np.argsort(-np.asarray(adjusted), kind="stable")]
            best_score = float(sims.max())
            results.append(([self.skus[i] for i in order], best_score))
        return results


def _enroll(
    session: Any, root: Path, skus: list[str], cfg: dict[str, Any]
) -> tuple[dict[str, np.ndarray], str]:
    index_path = root / "references_index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    by_sku: dict[str, list[dict]] = {sku: [] for sku in sorted(skus)}
    for row in index["references"]:
        if row["sku_id"] in by_sku:
            by_sku[row["sku_id"]].append(row)
    images, sizes = [], []
    fingerprint = hashlib.sha256()
    for sku, refs in by_sku.items():
        count = 0
        refs.sort(key=lambda row: row["source"] == "procedural_fallback")
        for row in refs:
            path = _relative_path(root, row["cutout_path"])
            if not path.is_file():
                path = _relative_path(root, row["raw_path"])
            if not path.is_file():
                continue
            with Image.open(path) as image:
                bg = Image.new("RGBA", image.size, (*LETTERBOX_FILL_RGB, 255))
                bg.alpha_composite(image.convert("RGBA"))
                images.append(bg.convert("RGB"))
            count += 1
            fingerprint.update(f"{sku}\0{sha256_file(path)}\n".encode())
            if count == 4:
                break
        if not count:
            raise ValueError(f"Missing gallery reference for {sku} in {root}")
        sizes.append(count)
    vectors, _ = _embed(session, images, cfg)
    return dict(zip(by_sku, np.split(vectors, np.cumsum(sizes)[:-1]), strict=True)), fingerprint.hexdigest()


def _evaluate_split(
    rows: list[dict[str, Any]], root: Path, detector: Any, embedder: Any,
    gallery: Gallery, cfg: dict[str, Any], *, unseen: set[str] | None = None,
    seen_gallery: Gallery | None = None,
) -> tuple[dict[str, Any], list[float], list[float]]:
    total: Counter = Counter()
    by_count: dict[int, Counter] = {n: Counter() for n in range(1, 6)}
    known_scores, unknown_scores = [], []
    detector_ms = 0.0
    latency_5crop_ms = None
    for row in rows:
        scene, items = read_scene(root, row), row["items"]
        boxes, elapsed = _detect(detector, scene, cfg)
        detector_ms += elapsed
        predictions = []
        if len(boxes):
            embeddings, _ = _embed_boxes(embedder, scene, boxes, cfg)
            threshold = cfg["background_threshold"]
            predictions = [
                {"bbox": box, "ranked_skus": ranked}
                for box, (ranked, score) in zip(boxes, gallery.rank(embeddings, cfg), strict=True)
                if threshold is None or score >= threshold
            ]
        if seen_gallery is not None and items:
            truth_embeddings, _ = _embed_boxes(embedder, scene, [item["bbox"] for item in items], cfg)
            best_seen = (truth_embeddings @ seen_gallery.centroids.T).max(axis=1)
            for item, score in zip(items, best_seen, strict=True):
                cohort = unknown_scores if item["sku_id"] in unseen else known_scores
                cohort.append(1 - float(score))
        if latency_5crop_ms is None:
            box = items[0]["bbox"] if items else [0, 0, scene.width, scene.height]
            _, latency_5crop_ms = _embed_boxes(embedder, scene, [box] * 5, cfg)
        counts = _scene_counts(items, predictions, focus_skus=unseen)
        total.update(counts)
        by_count.setdefault(len(items), Counter()).update(counts)

    report = _summarize(total)
    report["per_basket_size"] = {str(n): _summarize(counts) for n, counts in sorted(by_count.items())}
    report["latency_ms_5crop_est"] = detector_ms / len(rows) + latency_5crop_ms
    return report, known_scores, unknown_scores


def evaluate(
    detector_path: Path, embedder_path: Path, gallery_root: Path, *,
    manifest_path: Path = MANIFEST, benchmark_root: Path = BENCHMARK_ROOT,
    config_path: Path | None = None, include_index_test: bool = False, unlock_test: bool = False,
) -> dict[str, Any]:
    manifest = verify_integrity(manifest_path, benchmark_root)
    cfg = load_config(config_path)
    selected = ["val_dev"]
    if unlock_test:
        selected.append("locked_test")
    if include_index_test:
        selected.append("unseen_index_test")
    splits = {name: load_split(benchmark_root, manifest, name, unlock_test=unlock_test) for name in selected}

    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    detector = ort.InferenceSession(str(detector_path), sess_options=options, providers=["CPUExecutionProvider"])
    embedder = ort.InferenceSession(str(embedder_path), sess_options=options, providers=["CPUExecutionProvider"])
    warmup = Image.new("RGB", (640, 480), (128, 128, 128))
    _detect(detector, warmup, cfg)
    _embed(embedder, [warmup], cfg)

    seen, seen_gallery_sha = _enroll(embedder, gallery_root, manifest["seen_skus"], cfg)
    seen_gallery = Gallery(seen)
    report: dict[str, Any] = {
        "benchmark_manifest_sha256": sha256_file(manifest_path),
        "detector_sha256": sha256_file(detector_path),
        "embedder_sha256": sha256_file(embedder_path),
        "seen_gallery_sha256": seen_gallery_sha,
        "inference_config": cfg,
        "runtime": {"onnxruntime": ort.__version__, "machine": platform.machine(), "provider": "CPUExecutionProvider"},
        "splits": {},
    }
    for name, rows in splits.items():
        if name == "unseen_index_test":
            unseen, unseen_gallery_sha = _enroll(embedder, gallery_root, manifest["unseen_skus"], cfg)
            metrics, known_scores, unknown_scores = _evaluate_split(
                rows, benchmark_root, detector, embedder, Gallery(seen | unseen), cfg,
                unseen=set(unseen), seen_gallery=seen_gallery,
            )
            report.update(
                unseen_gallery_sha256=unseen_gallery_sha,
                unseen_index_top1=metrics["top1"],
                unseen_index_f1=metrics["end_to_end_f1"],
                unknown_auroc=unknown_auroc(known_scores, unknown_scores),
            )
        else:
            metrics, _, _ = _evaluate_split(rows, benchmark_root, detector, embedder, seen_gallery, cfg)
        report["splits"][name] = metrics
    val = report["splits"]["val_dev"]
    report.update(
        val_end_to_end_f1=val["end_to_end_f1"], seen_top1=val["top1"], seen_top5=val["top5"],
        **{key: val[key] for key in (
            "box_precision", "box_recall", "exact_count_rate", "count_mae", "latency_ms_5crop_est",
        )},
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", required=True, type=Path)
    parser.add_argument("--embedder", required=True, type=Path)
    parser.add_argument("--gallery", default=REFERENCES, type=Path, help="V2 reference index directory")
    parser.add_argument("--manifest", default=MANIFEST, type=Path)
    parser.add_argument("--benchmark-root", default=BENCHMARK_ROOT, type=Path)
    parser.add_argument("--config", type=Path, help="JSON or YAML inference config")
    parser.add_argument("--include-index-test", action="store_true")
    parser.add_argument("--unlock-test", action="store_true")
    parser.add_argument("--output", type=Path, help="Write report JSON to this path")
    args = parser.parse_args(argv)
    try:
        report = evaluate(
            args.detector, args.embedder, args.gallery, manifest_path=args.manifest,
            benchmark_root=args.benchmark_root, config_path=args.config,
            include_index_test=args.include_index_test, unlock_test=args.unlock_test,
        )
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    rendered = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    cols = ("end_to_end_f1", "box_precision", "box_recall", "exact_count_rate", "count_mae", "top1", "top5")
    print("\n" + "split".ljust(20) + "".join(key.rjust(18) for key in cols), file=sys.stderr)
    for name, metrics in report["splits"].items():
        print(name.ljust(20) + "".join(f"{metrics[key]:18.4f}" for key in cols), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
