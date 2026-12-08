#!/usr/bin/env python3
"""Sweep locked-harness inference configs using cached detections and embeddings."""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh


def detect_all(session, image, cfg):
    """Decode the same candidates as the locked harness, retaining their scores."""
    name, height, width, batch = eh._onnx_input(session, cfg["detector_size"])
    if batch not in (None, 1):
        raise ValueError("Detector must accept a single image")
    boxed, scale, (xoff, yoff) = eh._resize_canvas(
        image, width, height, (114, 114, 114), eh.Image.Resampling.BILINEAR
    )
    tensor = np.ascontiguousarray(np.asarray(boxed, dtype=np.float32).transpose(2, 0, 1)[None] / 255)
    start = time.perf_counter()
    result = session.run(None, {name: tensor})[0]
    elapsed = (time.perf_counter() - start) * 1000
    rows = np.asarray(result[0] if result.ndim == 3 and result.shape[0] == 1 else result)
    columns = 5 if cfg["detector_format"] == "raw_xywh" else 6
    if rows.ndim != 2 or columns not in rows.shape:
        raise ValueError(f"Unexpected {cfg['detector_format']} ONNX output shape: {result.shape}")
    if rows.shape[1] != columns:
        rows = rows.T
    rows = rows[np.isfinite(rows).all(axis=1) & (rows[:, 4] >= cfg["detector_conf"])]
    boxes = rows[:, :4].astype(np.float64)
    if cfg["detector_format"] == "raw_xywh":
        centers, half = boxes[:, :2], boxes[:, 2:4] / 2
        boxes = np.column_stack((centers - half, centers + half))
    boxes = (boxes - [xoff, yoff, xoff, yoff]) / scale
    boxes = np.clip(boxes, 0, [image.width, image.height, image.width, image.height])
    order = np.argsort(-rows[:, 4], kind="stable")
    return boxes[order], rows[order, 4], elapsed


def select(boxes, scores, cfg):
    """Return candidate indices in locked-harness NMS order."""
    sizes = boxes[:, 2:] - boxes[:, :2]
    order = np.flatnonzero((scores >= cfg["detector_conf"]) & (sizes >= cfg["min_box_side"]).all(axis=1))
    kept = []
    while len(order) and len(kept) < cfg["max_detections"]:
        first, order = order[0], order[1:]
        kept.append(first)
        order = order[eh._iou_matrix(boxes[[first]], boxes[order])[0] <= cfg["detector_nms_iou"]]
    return kept


def embed_pads(model, image, boxes, pads, cfg):
    vectors, _ = eh._embed(model, [eh._crop(image, box, pad) for pad in pads for box in boxes], cfg)
    return dict(zip(pads, vectors.reshape(len(pads), len(boxes), -1), strict=True))


def combine_pads(cache, pads):
    return eh._normalize(np.stack([cache[pad] for pad in pads], axis=1).mean(axis=1))


def config_grid(base, *, include_embedder_trials=True):
    confidences = (.20, .25, .30, .35, .40, .45, .50)
    backgrounds = tuple(dict.fromkeys((None, .30, .35, .40, .45, .50, .55, base["background_threshold"])))
    rerankings = tuple(dict.fromkeys(((0, 0.), (5, .5), (100, 1.), (100, .7), (100, .5),
                                     (base["rerank_top_k"], base["rerank_weight"]))))
    grid = itertools.product(
        sorted({*confidences, base["detector_conf"]}),
        sorted({.35, .45, .55, .65, base["detector_nms_iou"]}),
        backgrounds,
        dict.fromkeys(((0.,), (.08,), (0., .05), (0., .08), tuple(base["crop_pads"]))),
        (True, False),
        rerankings,
    )
    configs = [
        base | {"detector_conf": conf, "detector_nms_iou": iou, "background_threshold": background,
                "crop_pads": list(pads), "embedder_letterbox": letterbox,
                "rerank_top_k": top, "rerank_weight": weight}
        for conf, iou, background, pads, letterbox, (top, weight) in grid
    ]
    for side, maximum in itertools.product(
        sorted({8, 20, base["min_box_side"]}), sorted({8, 16, base["max_detections"]})
    ):
        if (side, maximum) != (base["min_box_side"], base["max_detections"]):
            configs.append(base | {"min_box_side": side, "max_detections": maximum})
    if include_embedder_trials:
        embedder_grid = itertools.product(
            confidences, (.45, .55, .65), (None, .30, .35, .40, .45, .50, .55, .60, .65, .70, .75, .80, .85, .90),
            ((0, 0.), (5, .25), (5, .5), (5, .75), (100, 1.), (100, .7), (100, .5)),
        )
        configs.extend(
            base | {"detector_conf": conf, "detector_nms_iou": iou, "crop_pads": [0.],
                    "background_threshold": background, "rerank_top_k": top, "rerank_weight": weight}
            for conf, iou, background, (top, weight) in embedder_grid
            if background not in backgrounds or (top, weight) not in rerankings
        )
    return configs


def build_cache(args, cfg, *, split="val_dev", modes=None):
    import onnxruntime as ort

    manifest = eh.verify_integrity(eh.MANIFEST, args.benchmark_root)
    rows = eh.load_split(args.benchmark_root, manifest, split)
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    providers = ["CPUExecutionProvider"]
    detector = ort.InferenceSession(str(args.detector), options, providers=providers)
    embedder = ort.InferenceSession(str(args.embedder), options, providers=providers)
    focus = set(manifest["unseen_skus"]) if split == "unseen_index_test" else None
    galleries = {}
    if modes is None:
        modes = (cfg["embedder_letterbox"],)
    for mode in modes:
        preprocessing = cfg | {"embedder_letterbox": mode}
        refs, _ = eh._enroll(embedder, args.gallery, manifest["seen_skus"], preprocessing)
        if focus:
            unseen, _ = eh._enroll(embedder, args.gallery, manifest["unseen_skus"], preprocessing)
            refs.update(unseen)
        galleries[mode] = eh.Gallery(refs) if refs else None
    return rows, detector, embedder, galleries, focus


def _selection_key(cfg):
    return tuple(cfg[key] for key in ("detector_conf", "detector_nms_iou", "min_box_side", "max_detections"))


def _crop_key(cfg):
    return cfg["embedder_letterbox"], tuple(cfg["crop_pads"])


def _rank_key(cfg):
    return (*_crop_key(cfg), cfg["rerank_top_k"], cfg["rerank_weight"])


def sweep_split(rows, root, detector, embedder, galleries, configs, *, focus=None, measure_latency=True,
                joint_options=None):
    by_selection = {_selection_key(cfg): cfg for cfg in configs}
    by_ranking = {_rank_key(cfg): cfg for cfg in configs}
    by_crop = {_crop_key(cfg): cfg for cfg in configs}
    groups = {}
    if joint_options is None:
        joint_options = [None] * len(configs)
    for index, (cfg, joint) in enumerate(zip(configs, joint_options, strict=True)):
        groups.setdefault(_rank_key(cfg), []).append(
            (index, _selection_key(cfg), cfg["background_threshold"], joint)
        )
    pads_by_mode = {
        mode: sorted({pad for letterbox, pads in by_crop if letterbox == mode for pad in pads})
        for mode in galleries
    }
    minimum = min(cfg["detector_conf"] for cfg in configs)
    totals = [Counter() for _ in configs]
    detector_ms = 0.0
    embed_ms = {}
    for row_index, row in enumerate(rows):
        image = eh.read_scene(root, row)
        boxes, scores, elapsed = detect_all(detector, image, configs[0] | {"detector_conf": minimum})
        detector_ms += elapsed
        selections = {key: select(boxes, scores, cfg) for key, cfg in by_selection.items()}
        active = sorted({index for kept in selections.values() for index in kept})
        offsets = {index: offset for offset, index in enumerate(active)}
        embeds = {}
        if active:
            for mode, pads in pads_by_mode.items():
                embeds[mode] = embed_pads(embedder, image, boxes[active], pads,
                                         configs[0] | {"embedder_letterbox": mode})
        combined = {key: combine_pads(embeds[key[0]], key[1]) for key in by_crop} if active else {}
        for key, group in groups.items():
            ranked = galleries[key[0]].rank(combined[key[:2]], by_ranking[key]) if active else []
            counted = {}
            for index, selection, threshold, joint in group:
                kept = tuple(i for i in selections[selection]
                             if (threshold is None or ranked[offsets[i]][1] >= threshold)
                             and (joint is None or scores[i] ** joint["alpha"] * ranked[offsets[i]][1]
                                  >= joint["threshold"]))
                if kept not in counted:
                    predictions = [{"bbox": boxes[i], "ranked_skus": ranked[offsets[i]][0]} for i in kept]
                    counted[kept] = eh._scene_counts(row["items"], predictions, focus_skus=focus)
                totals[index].update(counted[kept])
        if row_index == 0 and measure_latency:
            box = row["items"][0]["bbox"] if row["items"] else [0, 0, image.width, image.height]
            embed_ms = {key: eh._embed_boxes(embedder, image, [box] * 5, cfg)[1]
                        for key, cfg in by_crop.items()}
        if (row_index + 1) % 10 == 0:
            print(f"  {row_index + 1}/{len(rows)} scenes", file=sys.stderr, flush=True)
    return [
        eh._summarize(counts) | ({"latency_ms_5crop_est": detector_ms / len(rows) + embed_ms[_crop_key(cfg)]}
                                 if measure_latency else {})
        for counts, cfg in zip(totals, configs, strict=True)
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--embedder", type=Path, required=True)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--base-config", type=Path, help="Locked-harness inference config")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--val-results", type=Path, help="Add report-only unseen scores to a completed val sweep")
    mode.add_argument("--joint", action="store_true", help="Include exploratory conf**alpha * cosine trials")
    args = parser.parse_args(argv)

    base = eh.load_config(args.base_config)
    configs = config_grid(base)
    joint_options = [None] * len(configs)
    if args.joint:
        for conf, alpha, threshold, (top, weight) in itertools.product(
            (.15, .20, .25, .30), (.5, 1., 2.), np.arange(.15, .56, .025), ((5, .5), (100, 1.))
        ):
            configs.append(base | {"detector_conf": conf, "background_threshold": None, "crop_pads": [0.],
                                   "rerank_top_k": top, "rerank_weight": weight})
            joint_options.append({"alpha": alpha, "threshold": round(float(threshold), 3)})
    if args.val_results:
        results = json.loads(args.val_results.read_text())
        expected = configs if len(results) == len(configs) else config_grid(base, include_embedder_trials=False)
        configs = [row["config"] for row in results]
        if len(results) != len(expected) or any(row.get("joint") for row in results) or {
            json.dumps(cfg, sort_keys=True) for cfg in configs
        } != {json.dumps(cfg, sort_keys=True) for cfg in expected}:
            raise ValueError("Val report does not match the requested inference grid")
        joint_options = [None] * len(configs)
    split = "unseen_index_test" if args.val_results else "val_dev"
    rows, detector, embedder, galleries, focus = build_cache(
        args, base, split=split, modes={cfg["embedder_letterbox"] for cfg in configs}
    )
    warmup = eh.Image.new("RGB", (640, 480), (128, 128, 128))
    eh._detect(detector, warmup, base)
    eh._embed(embedder, [warmup], base)
    print(f"{split}: {args.detector}, {args.embedder}, {len(configs)} configs", file=sys.stderr, flush=True)
    metrics = sweep_split(rows, args.benchmark_root, detector, embedder, galleries, configs,
                          focus=focus, measure_latency=not focus, joint_options=joint_options)
    if args.val_results:
        for row, report in zip(results, metrics, strict=True):
            row["unseen_index_f1"] = report["end_to_end_f1"]
    else:
        results = [
            {"metrics": report, "config": cfg, "joint": joint}
            for report, cfg, joint in zip(metrics, configs, joint_options, strict=True)
        ]
        results.sort(key=lambda row: -row["metrics"]["end_to_end_f1"])
    if args.output:
        args.output.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    for row in results[: args.top]:
        print(json.dumps(row))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
