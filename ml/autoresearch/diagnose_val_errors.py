"""Run incumbent inference on val_dev and export aggregate failure counts."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from ml.autoresearch import eval_harness as eh


def _geometry(boxes, truth):
    """Return IoU and fractions covered for each prediction and truth."""
    intersection = np.maximum(
        np.minimum(boxes[:, None, 2:], truth[:, 2:])
        - np.maximum(boxes[:, None, :2], truth[:, :2]),
        0,
    ).prod(axis=-1)
    box_area = (boxes[:, 2:] - boxes[:, :2]).prod(axis=-1)
    truth_area = (truth[:, 2:] - truth[:, :2]).prod(axis=-1)
    return (
        eh._iou_matrix(boxes, truth),
        intersection / box_area[:, None],
        intersection / truth_area,
    )


class ValErrors:
    def __init__(self, categories: dict[str, str]):
        self.categories = categories
        self.counts = {
            key: defaultdict(Counter)
            for key in ("ground_truth", "fn", "fp", "identity")
        }
        self.pairs = Counter()
        self.pairs_in_top5 = Counter()
        self.pair_profiles = defaultdict(lambda: defaultdict(Counter))
        self.metrics = Counter()

    def _record(self, name, dimensions):
        for dimension, value in dimensions.items():
            self.counts[name][dimension][value] += 1

    def add(self, items, detections, size, *, background, angle):
        accepted = [row for row in detections if row["accepted"]]
        boxes = np.asarray([row["bbox"] for row in accepted], dtype=float).reshape(
            -1, 4
        )
        truth = np.asarray([row["bbox"] for row in items], dtype=float).reshape(-1, 4)
        rejected = np.asarray(
            [row["bbox"] for row in detections if not row["accepted"]],
            dtype=float,
        ).reshape(-1, 4)
        ious, pred_coverage, truth_coverage = _geometry(boxes, truth)
        rejected_ious = eh._iou_matrix(rejected, truth)
        neighbor_ious = eh._iou_matrix(truth, truth)
        np.fill_diagonal(neighbor_ious, 0)
        merged = (truth_coverage >= 0.45).sum(axis=1) >= 2
        partial = (
            (pred_coverage >= 0.65) & (truth_coverage >= 0.15) & (truth_coverage < 0.8)
        )
        split = partial.sum(axis=0) >= 2
        localized = eh._match(ious, ious >= eh.MATCH_IOU)
        used_predictions = {p for p, _ in localized}
        used_truth = {t for _, t in localized}
        self.metrics.update(eh._scene_counts(items, accepted))
        scene = {
            "basket_size": str(len(items)),
            "background": background,
            "camera_angle": str(angle),
        }
        profiles = []
        for t, item in enumerate(items):
            width, height = truth[t, 2:] - truth[t, :2]
            area = (width * height) / (size[0] * size[1])
            ratio = width / height
            neighbor = neighbor_ious[t].max(initial=0)
            profile = scene | {
                "sku": item["sku_id"],
                "category": self.categories.get(item["sku_id"], "unknown"),
                "relative_area": "under_2pct"
                if area < 0.02
                else "2_to_8pct"
                if area < 0.08
                else "at_least_8pct",
                "aspect_ratio": "tall_thin"
                if ratio < 0.5
                else "wide_thin"
                if ratio > 2
                else "regular",
                "neighbor_iou_proxy": "none"
                if not neighbor
                else "under_0.1"
                if neighbor < 0.1
                else "at_least_0.1",
                "pose_annotation": item.get("pose") or "unannotated",
            }
            profiles.append(profile)
            self._record("ground_truth", profile)
            if t in used_truth:
                continue
            if rejected_ious[:, t].max(initial=0) >= eh.MATCH_IOU:
                cause = "background_rejected"
            elif np.any(merged & (truth_coverage[:, t] >= 0.45)):
                cause = "merge_candidate"
            elif split[t]:
                cause = "split_candidate"
            elif ious[:, t].max(initial=0) >= eh.MATCH_IOU:
                cause = "competing_match"
            elif ious[:, t].max(initial=0) >= 0.1:
                cause = "poor_localization"
            else:
                cause = "no_overlapping_detector_candidate"
            self._record("fn", profile | {"cause": cause})

        for p in range(len(accepted)):
            if p in used_predictions:
                continue
            if merged[p]:
                cause = "merge_candidate"
            elif np.any(partial[p] & split):
                cause = "split_candidate"
            elif ious[p].max(initial=0) >= eh.MATCH_IOU:
                cause = "duplicate"
            elif ious[p].max(initial=0) >= 0.1:
                cause = "poor_localization"
            else:
                cause = "background_candidate"
            self._record("fp", scene | {"cause": cause})

        for p, t in localized:
            ranked = accepted[p]["ranked_skus"]
            truth_sku = items[t]["sku_id"]
            predicted = ranked[0] if ranked else None
            if predicted == truth_sku:
                continue
            in_top5 = truth_sku in ranked[:5]
            pred_fraction, truth_fraction = pred_coverage[p, t], truth_coverage[p, t]
            if pred_fraction < 0.85 <= truth_fraction:
                fit = "loose"
            elif truth_fraction < 0.85 <= pred_fraction:
                fit = "tight"
            elif max(pred_fraction, truth_fraction) < 0.85:
                fit = "offset"
            else:
                fit = "close"
            self._record(
                "identity",
                profiles[t]
                | {
                    "top5": "gt_in_top5" if in_top5 else "gt_missing_top5",
                    "box_fit": fit,
                },
            )
            if predicted is not None:
                pair = truth_sku, predicted
                self.pairs[pair] += 1
                self.pairs_in_top5[pair] += in_top5
                self.pair_profiles[pair]["box_fit"][fit] += 1
                for dimension in (
                    "neighbor_iou_proxy",
                    "pose_annotation",
                    "camera_angle",
                    "aspect_ratio",
                ):
                    self.pair_profiles[pair][dimension][profiles[t][dimension]] += 1

    def report(self):
        pairs = [
            {
                "truth": truth,
                "predicted": pred,
                "count": count,
                "gt_in_top5": self.pairs_in_top5[truth, pred],
            }
            for (truth, pred), count in sorted(
                self.pairs.items(), key=lambda row: (-row[1], row[0])
            )
        ]
        return {
            **self.counts,
            "metrics": eh._summarize(self.metrics),
            "all_confusion_pairs": pairs,
            "top_confusion_pairs": pairs[:10],
            "confusion_pair_profiles": [
                {"truth": truth, "predicted": pred, **profile}
                for (truth, pred), profile in sorted(self.pair_profiles.items())
            ],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("detector", "embedder", "config", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path)
    args = parser.parse_args()

    import onnxruntime as ort

    manifest = eh.verify_integrity(eh.MANIFEST, args.benchmark_root)
    rows = eh.load_split(args.benchmark_root, manifest, "val_dev")
    cfg = eh.load_config(args.config)
    gallery = args.gallery or args.benchmark_root / "references"
    index = json.loads((gallery / "references_index.json").read_text())
    errors = ValErrors({sku["id"]: sku["category"] for sku in index["skus"]})
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    detector, embedder = (
        ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        for path in (args.detector, args.embedder)
    )
    refs, gallery_digest = eh._enroll(embedder, gallery, manifest["seen_skus"], cfg)
    enrolled = eh.Gallery(refs)
    for row in rows:
        image = eh.read_scene(args.benchmark_root, row)
        boxes, _ = eh._detect(detector, image, cfg)
        detections = []
        if len(boxes):
            embeddings, _ = eh._embed_boxes(embedder, image, boxes, cfg)
            threshold = cfg["background_threshold"]
            detections = [
                {
                    "bbox": box,
                    "ranked_skus": ranking,
                    "accepted": threshold is None or score >= threshold,
                }
                for box, (ranking, score) in zip(
                    boxes, enrolled.rank(embeddings, cfg), strict=True
                )
            ]
        errors.add(
            row["items"],
            detections,
            image.size,
            background=row.get("background", "unannotated"),
            angle=row.get("angle_deg", "unannotated"),
        )
    report = errors.report() | {
        "split": "val_dev",
        "benchmark_manifest_sha256": eh.sha256_file(eh.MANIFEST),
        "detector_sha256": eh.sha256_file(args.detector),
        "embedder_sha256": eh.sha256_file(args.embedder),
        "config_sha256": eh.sha256_file(args.config),
        "seen_gallery_sha256": gallery_digest,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
