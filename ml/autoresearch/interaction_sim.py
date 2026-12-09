"""Replay recognition outputs to estimate interactions per checkout basket.

| Event | Interactions |
| --- | ---: |
| Capture and pay (per basket) | 2 |
| Correct top-1 SKU | 0 |
| Wrong top-1 SKU with a Top-5 chip fix | 1 |
| Matched box with the true SKU outside the Top-5 (remove and add) | 2 |
| Missed item (add) | 2 |
| False positive or duplicate (remove) | 1 |
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

import numpy as np

if __package__ in (None, ""):
    import eval_harness as eh
else:
    from . import eval_harness as eh

COSTS = {
    "fixed": 2,
    "correct": 0,
    "top5_fix": 1,
    "wrong_out_of_top5": 2,
    "miss": 2,
    "false_positive": 1,
}
CATEGORIES = tuple(key for key in COSTS if key != "fixed")


def _boxes(rows: list[dict]) -> np.ndarray:
    boxes = np.asarray([row["bbox"] for row in rows], dtype=float)
    if rows and (boxes.shape != (len(rows), 4) or not np.isfinite(boxes).all()):
        raise ValueError("Each bbox must contain four finite coordinates")
    return boxes


def simulate_scene(items: list[dict], predictions: list[dict]) -> dict[str, int]:
    ious = eh._iou_matrix(_boxes(predictions), _boxes(items))
    matches = eh._match(ious, ious >= eh.MATCH_IOU)
    counts = dict.fromkeys(CATEGORIES, 0)
    counts["miss"] = len(items) - len(matches)
    counts["false_positive"] = len(predictions) - len(matches)
    for pred_index, item_index in matches:
        sku = items[item_index]["sku_id"]
        ranked = predictions[pred_index]["ranked_skus"]
        if ranked and ranked[0] == sku:
            counts["correct"] += 1
        elif sku in ranked[:5]:
            counts["top5_fix"] += 1
        else:
            counts["wrong_out_of_top5"] += 1
    interactions = COSTS["fixed"] + sum(COSTS[key] * count for key, count in counts.items())
    return {"interactions": interactions, **counts}


def summarize(scene_results: Iterable[dict[str, int]]) -> dict[str, int | float]:
    interactions = []
    totals = Counter(dict.fromkeys(CATEGORIES, 0))
    for result in scene_results:
        interactions.append(result["interactions"])
        totals.update({key: result[key] for key in CATEGORIES})
    baskets = len(interactions)
    median, p90 = np.percentile(interactions, [50, 90], method="linear").tolist() if baskets else (0.0, 0.0)
    return {
        "m3_median": median,
        "m3_p90": p90,
        "m3_mean": eh._ratio(sum(interactions), baskets),
        "m3_max": max(interactions, default=0),
        "baskets": baskets,
        "share_zero_fix": eh._ratio(interactions.count(COSTS["fixed"]), baskets),
        **totals,
    }


def _jsonl_scenes(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                scene = json.loads(line)
                if not isinstance(scene, dict) or not isinstance(scene.get("scene_id"), str):
                    raise ValueError("Expected a scene object with a string scene_id")
                if not isinstance(scene.get("items"), list) or not all(
                    isinstance(item, dict) and isinstance(item.get("sku_id"), str) for item in scene["items"]
                ):
                    raise ValueError("Expected items with string sku_id values")
                if not isinstance(scene.get("predictions"), list) or not all(
                    isinstance(pred, dict) and isinstance(pred.get("ranked_skus"), list)
                    and all(isinstance(sku, str) for sku in pred["ranked_skus"])
                    for pred in scene["predictions"]
                ):
                    raise ValueError("Expected predictions with ranked_skus lists of strings")
            except ValueError as error:
                raise ValueError(f"{path}:{number}: {error}") from error
            yield scene


def _model_scenes(args: argparse.Namespace) -> Iterator[dict]:
    import onnxruntime as ort

    root = args.benchmark_root or eh.BENCHMARK_ROOT
    manifest = eh.verify_integrity(args.manifest or eh.MANIFEST, root)
    cfg = eh.load_config(args.config)
    rows = eh.load_split(root, manifest, "val_dev")
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    providers = ["CPUExecutionProvider"]
    detector = ort.InferenceSession(str(args.detector), sess_options=options, providers=providers)
    embedder = ort.InferenceSession(str(args.embedder), sess_options=options, providers=providers)
    refs, _ = eh._enroll(embedder, args.gallery, manifest["seen_skus"], cfg)
    gallery = eh.Gallery(refs)
    threshold = cfg["background_threshold"]

    for row in rows:
        image = eh.read_scene(root, row)
        boxes, _ = eh._detect(detector, image, cfg)
        predictions = []
        if len(boxes):
            embeddings, _ = eh._embed_boxes(embedder, image, boxes, cfg)
            predictions = [
                {"bbox": box.tolist(), "ranked_skus": ranked}
                for box, (ranked, score) in zip(boxes, gallery.rank(embeddings, cfg), strict=True)
                if threshold is None or score >= threshold
            ]
        yield {"scene_id": row["scene_id"], "items": row["items"], "predictions": predictions}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("predictions", nargs="?", type=Path, help="Scene predictions JSONL")
    parser.add_argument("--output", type=Path, help="Write M3 summary JSON")
    parser.add_argument("--models", action="store_true", help="Generate val_dev predictions from local models")
    parser.add_argument("--detector", type=Path)
    parser.add_argument("--embedder", type=Path)
    parser.add_argument("--gallery", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--benchmark-root", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--dump-predictions", type=Path, help="Write model predictions as JSONL")
    args = parser.parse_args(argv)
    models = (args.detector, args.embedder, args.gallery)
    if args.models:
        if args.predictions or not all(models):
            parser.error("--models requires --detector, --embedder, and --gallery with no JSONL input")
    elif not args.predictions or any((*models, args.config, args.benchmark_root, args.manifest, args.dump_predictions)):
        parser.error("Provide predictions JSONL or use --models with model options")
    paths = [path.resolve() for path in (args.predictions, args.dump_predictions, args.output) if path]
    if len(set(paths)) != len(paths):
        parser.error("Predictions and summary paths must be distinct")

    try:
        scenes = list(_model_scenes(args)) if args.models else _jsonl_scenes(args.predictions)
        report = summarize(simulate_scene(scene["items"], scene["predictions"]) for scene in scenes)
        if args.models:
            counts = Counter()
            for scene in scenes:
                counts.update(eh._scene_counts(scene["items"], scene["predictions"]))
            report["val_end_to_end_f1"] = eh._summarize(counts)["end_to_end_f1"]
        if args.dump_predictions:
            args.dump_predictions.parent.mkdir(parents=True, exist_ok=True)
            with args.dump_predictions.open("w", encoding="utf-8") as dump:
                for scene in scenes:
                    dump.write(json.dumps(scene, allow_nan=False) + "\n")
        rendered = json.dumps(report, indent=2, allow_nan=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered + "\n", encoding="utf-8")
    except (ImportError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
