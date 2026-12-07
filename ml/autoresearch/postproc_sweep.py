#!/usr/bin/env python3
"""Sweep inference configs on val_dev from cached detections and crop embeddings.

The sweep reuses eval_harness internals, so a config it ranks first scores the
same when the harness runs it. Use it to choose a post-processing hypothesis,
then record only the harness result. `--joint` adds an exploratory rejection
score, detector_conf**alpha * cosine, that the harness cannot express.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh

PAD = 0.0
MIN_CONF = 0.10
NMS_IOUS = (0.45, 0.55, 0.65)


def detect_all(session, image, cfg):
    """Boxes and scores above MIN_CONF before NMS, in source pixels."""
    name, height, width, _ = eh._onnx_input(session, cfg["detector_size"])
    boxed, scale, (xoff, yoff) = eh._resize_canvas(
        image, width, height, (114, 114, 114), eh.Image.Resampling.BILINEAR
    )
    tensor = np.ascontiguousarray(np.asarray(boxed, dtype=np.float32).transpose(2, 0, 1)[None] / 255)
    result = session.run(None, {name: tensor})[0]
    rows = np.asarray(result[0] if result.ndim == 3 and result.shape[0] == 1 else result)
    columns = 5 if cfg["detector_format"] == "raw_xywh" else 6
    if rows.ndim != 2 or columns not in rows.shape:
        raise ValueError(f"Unexpected {cfg['detector_format']} ONNX output shape: {result.shape}")
    if rows.shape[1] != columns:
        rows = rows.T
    rows = rows[np.isfinite(rows).all(axis=1) & (rows[:, 4] >= MIN_CONF)]
    boxes = rows[:, :4].astype(np.float64, copy=True)
    if cfg["detector_format"] == "raw_xywh":
        centers, half = boxes[:, :2], boxes[:, 2:] / 2
        boxes = np.column_stack((centers - half, centers + half))
    boxes = (boxes - [xoff, yoff, xoff, yoff]) / scale
    boxes = np.clip(boxes, 0, [image.width, image.height, image.width, image.height])
    valid = ((boxes[:, 2:] - boxes[:, :2]) >= cfg["min_box_side"]).all(axis=1)
    order = np.flatnonzero(valid)
    order = order[np.argsort(-rows[order, 4], kind="stable")]
    return boxes[order], rows[order, 4]


def nms(boxes, scores, conf, iou, limit):
    order = np.flatnonzero(scores >= conf)
    kept = []
    while len(order) and len(kept) < limit:
        first, order = order[0], order[1:]
        kept.append(first)
        order = order[eh._iou_matrix(boxes[[first]], boxes[order])[0] <= iou]
    return kept


def build_cache(args, cfg):
    import onnxruntime as ort

    manifest = eh.verify_integrity(eh.MANIFEST, args.benchmark_root)
    rows = eh.load_split(args.benchmark_root, manifest, "val_dev")
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    detector = ort.InferenceSession(str(args.detector), options, providers=["CPUExecutionProvider"])
    embedder = ort.InferenceSession(str(args.embedder), options, providers=["CPUExecutionProvider"])
    refs, _ = eh._enroll(embedder, args.gallery, manifest["seen_skus"], cfg)
    scenes = []
    for row in rows:
        image = eh.read_scene(args.benchmark_root, row)
        boxes, scores = detect_all(detector, image, cfg)
        # For a fixed IoU, increasing confidence can only drop a suffix of
        # the NMS results. Embed the union of boxes the sweep can ever retain.
        min_conf = 0.15 if args.joint else 0.20
        ious = (*NMS_IOUS, cfg["detector_nms_iou"]) if args.joint else NMS_IOUS
        kept = sorted({
            index for iou in ious
            for index in nms(boxes, scores, min_conf, iou, cfg["max_detections"])
        })
        boxes, scores = boxes[kept], scores[kept]
        vectors = eh._embed_boxes(embedder, image, boxes, cfg)[0] if kept else None
        scenes.append({"items": row["items"], "boxes": boxes, "scores": scores, "vectors": vectors})
    return refs, scenes


def score(refs, scenes, cfg, joint_alpha=None, joint_threshold=None):
    gallery = eh.Gallery(refs)
    total = Counter()
    for scene in scenes:
        kept = nms(scene["boxes"], scene["scores"], cfg["detector_conf"], cfg["detector_nms_iou"],
                   cfg["max_detections"])
        predictions = []
        if kept:
            ranked = gallery.rank(scene["vectors"][kept], cfg)
            for index, (skus, best) in zip(kept, ranked):
                if cfg["background_threshold"] is not None and best < cfg["background_threshold"]:
                    continue
                if joint_threshold is not None and (
                    scene["scores"][index] ** joint_alpha * best < joint_threshold
                ):
                    continue
                predictions.append({"bbox": scene["boxes"][index], "ranked_skus": skus})
        total.update(eh._scene_counts(scene["items"], predictions))
    return eh._summarize(total)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--embedder", type=Path, required=True)
    parser.add_argument("--gallery", type=Path, default=eh.BENCHMARK_ROOT / "references")
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--base-config", type=Path, help="Config whose other keys stay fixed")
    parser.add_argument("--joint", action="store_true", help="Also sweep conf**alpha * cosine")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    base = eh.load_config(args.base_config) | {"crop_pads": [PAD]}
    refs, scenes = build_cache(args, base)
    results = []
    grid = itertools.product(
        (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50),
        NMS_IOUS,
        (None, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90),
        ((0, 0.0), (5, 0.25), (5, 0.5), (5, 0.75), (100, 1.0), (100, 0.7), (100, 0.5)),
    )
    for conf, iou, background, (top_k, weight) in grid:
        cfg = base | {"detector_conf": conf, "detector_nms_iou": iou, "background_threshold": background,
                      "rerank_top_k": top_k, "rerank_weight": weight}
        results.append((score(refs, scenes, cfg), cfg, None))
    if args.joint:
        for conf, alpha, threshold, (top_k, weight) in itertools.product(
            (0.15, 0.20, 0.25, 0.30), (0.5, 1.0, 2.0), np.arange(0.15, 0.56, 0.025),
            ((5, 0.5), (100, 1.0)),
        ):
            cfg = base | {"detector_conf": conf, "background_threshold": None,
                          "rerank_top_k": top_k, "rerank_weight": weight}
            joint = {"alpha": alpha, "threshold": round(float(threshold), 3)}
            results.append((score(refs, scenes, cfg, alpha, joint["threshold"]), cfg, joint))
    results.sort(key=lambda item: -item[0]["end_to_end_f1"])
    keys = ("detector_conf", "detector_nms_iou", "background_threshold", "rerank_top_k", "rerank_weight")
    for metrics, cfg, joint in results[: args.top]:
        print(f"F1={metrics['end_to_end_f1']:.4f} P={metrics['box_precision']:.3f} "
              f"R={metrics['box_recall']:.3f} top1={metrics['top1']:.3f} "
              + " ".join(f"{k}={cfg[k]}" for k in keys) + (f" joint={joint}" if joint else ""))
    if args.output:
        args.output.write_text(json.dumps(
            [{"metrics": m, "config": {k: c[k] for k in keys}, "joint": j} for m, c, j in results],
            indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
