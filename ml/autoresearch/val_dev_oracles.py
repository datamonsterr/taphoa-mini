"""Measure detector candidate recall, GT-crop retrieval and label-audit cases on val_dev."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import numpy as np

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.diagnose_val_errors import _geometry
from ml.autoresearch.generate_lite_100 import write_bytes, write_json
from ml.autoresearch.postproc_sweep import detect_all, select

RUNS = eh.BENCHMARK_ROOT.parent / "autoresearch_runs"
INCUMBENT = RUNS / "rerun_f17247f7/iter_004"
AUDIT_CONFIG = {
    "detector_conf": 0.25,
    "rerank_top_k": 5,
    "rerank_weight": 0.5,
    "background_threshold": 0.5,
    "crop_pads": [0.0],
}


def best_ious(candidates, truth):
    return eh._iou_matrix(np.asarray(candidates, dtype=float), truth).max(
        axis=0, initial=0
    )


def background_scores(truth, boxes, ranked):
    overlap = eh._iou_matrix(np.asarray(boxes, dtype=float), truth).max(
        axis=1, initial=0
    )
    return [score for (_, score), iou in zip(ranked, overlap, strict=True) if iou < 0.1]


def audit_scene(scene_id, items, boxes, ranked, threshold):
    """Apply the incumbent ValErrors failure categories and retain the affected boxes."""
    accepted = [threshold is None or score >= threshold for _, score in ranked]
    accepted_indices = np.flatnonzero(accepted)
    truth = np.asarray([item["bbox"] for item in items], dtype=float).reshape(-1, 4)
    ious, pred_coverage, truth_coverage = _geometry(boxes[accepted_indices], truth)
    rejected = eh._iou_matrix(boxes[np.logical_not(accepted)], truth)
    merged = (truth_coverage >= 0.45).sum(axis=1) >= 2
    partial = (
        (pred_coverage >= 0.65) & (truth_coverage >= 0.15) & (truth_coverage < 0.8)
    )
    split = partial.sum(axis=0) >= 2
    localized = eh._match(ious, ious >= eh.MATCH_IOU)
    used_predictions = {p for p, _ in localized}
    used_truth = {t for _, t in localized}
    misses, fps = [], []
    for t, item in enumerate(items):
        best = float(ious[:, t].max(initial=0))
        if (
            t in used_truth
            or rejected[:, t].max(initial=0) >= eh.MATCH_IOU
            or np.any(merged & (truth_coverage[:, t] >= 0.45))
            or split[t]
            or best >= eh.MATCH_IOU
        ):
            continue
        misses.append(
            {
                "scene_id": scene_id,
                "gt_index": t,
                **item,
                "incumbent_iou": best,
                "cause": "poor_localization"
                if best >= 0.1
                else "no_overlapping_detector_candidate",
            }
        )
    for p, index in enumerate(accepted_indices):
        best = float(ious[p].max(initial=0))
        if (
            p in used_predictions
            or merged[p]
            or np.any(partial[p] & split)
            or best >= eh.MATCH_IOU
        ):
            continue
        nearest = items[int(ious[p].argmax())] if best > 0 else None
        ranking, score = ranked[index]
        fps.append(
            {
                "scene_id": scene_id,
                "bbox": boxes[index].tolist(),
                "cause": "poor_localization" if best >= 0.1 else "background_candidate",
                "predicted_sku": ranking[0],
                "max_centroid_cosine": score,
                "max_gt_iou": best,
                "nearest_gt": nearest,
            }
        )
    return misses, fps


def distribution(scores):
    labels = ("min", "p10", "p25", "median", "p75", "p90", "max")
    return (
        {
            "count": len(scores),
            **dict(
                zip(
                    labels,
                    np.percentile(scores, [0, 10, 25, 50, 75, 90, 100]).tolist(),
                    strict=True,
                )
            ),
            "mean": float(np.mean(scores)),
        }
        if scores
        else {"count": 0}
    )


def render_report(report):
    identity = report["identity_ceiling"]
    cohort = len(report["incumbent_miss_cohort"])
    lines = [
        "# Val_dev oracle ceilings and label audit",
        "",
        (
            f"CPU inference on {report['scene_count']} val_dev scenes and {identity['gt_count']} labeled items. "
            "Detector oracle uses confidence ≥0.01, NMS IoU 0.90 and an IoU ≥0.50 against any post-NMS candidate. "
            "The same candidate may cover multiple labels, so this is a candidate-recall upper bound."
        ),
        "",
        "| Detector | All GT covered | Incumbent no-candidate / poor-localization misses recovered |",
        "| --- | ---: | ---: |",
    ]
    for name, detector in report["detectors"].items():
        lines.append(
            f"| {name} | {detector['gt_covered']}/{identity['gt_count']} ({detector['recall']:.2%}) "
            f"| {detector['cohort_recovered']}/{cohort} |"
        )
    any_recovered = sum(
        any(iou >= eh.MATCH_IOU for iou in miss["candidate_ious"].values())
        for miss in report["incumbent_miss_cohort"]
    )
    lines.extend(
        [
            "",
            f"Across all three detectors, the union recovered {any_recovered}/{cohort} incumbent misses.",
        ]
    )
    lines += [
        "",
        "## Exact GT-box retrieval",
        "",
        (
            f"Top-1 **{identity['top1']}/{identity['gt_count']} ({identity['top1_rate']:.2%})**, "
            f"Top-5 **{identity['top5']}/{identity['gt_count']} ({identity['top5_rate']:.2%})**. "
            "Uses the incumbent embedder, seen gallery and reranking, with no crop padding or rejection."
        ),
        "",
        (
            "The background proxy includes incumbent detector crops with maximum labeled-box IoU below 0.10, "
            "before the cosine rejection gate. The set can contain unannotated products. The accepted subset "
            "shows the false positives at the incumbent 0.50 gate. GT scores include the maximum and true-SKU centroid cosine."
        ),
        "",
        "| Group | n | Min | p10 | p25 | Median | p75 | p90 | Max | Mean |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, stats in identity["cosines"].items():
        values = [
            f"{stats[key]:.4f}" if key in stats else "—"
            for key in ("min", "p10", "p25", "median", "p75", "p90", "max", "mean")
        ]
        lines.append(f"| {name} | {stats['count']} | " + " | ".join(values) + " |")
    reviews = report.get("visual_audit")
    lines += [
        "",
        "## Label audit",
        "",
        (
            "Boxes use image-pixel xyxy coordinates. Nearest GT is the locked Florence-2/CLIP annotation. "
            "These audit observations use the original labels for every reported metric."
        ),
        "",
    ]
    if reviews:
        lines.extend([reviews["summary"], ""])
    header = "| Cause | Scene | Predicted box | Predicted SKU | Best GT IoU | Nearest GT SKU / box |"
    divider = "| --- | --- | --- | --- | ---: | --- |"
    lines.extend(
        [header + " Image review |", divider + " --- |"]
        if reviews
        else [header, divider]
    )
    for fp in sorted(report["label_audit"], key=lambda row: row["cause"]):
        box = [round(v, 2) for v in fp["bbox"]]
        nearest = fp["nearest_gt"]
        gt = f"`{nearest['sku_id']}` / `{nearest['bbox']}`" if nearest else "—"
        row = (
            f"| {fp['cause']} | `{fp['scene_id']}` | `{box}` | `{fp['predicted_sku']}` "
            f"| {fp['max_gt_iou']:.3f} | {gt} |"
        )
        lines.append(row + f" {fp.get('visual_review', '—')} |" if reviews else row)
    lines += [
        "",
        (
            f"Manifest SHA-256 `{report['benchmark_manifest_sha256']}`. "
            "The JSON includes checkpoint and gallery digests, individual GT retrieval results, "
            "and per-detector best candidate IoU for each incumbent miss."
        ),
        "",
    ]
    return "\n".join(lines)


def run(args):
    import onnxruntime as ort

    cfg = (
        eh.load_config(args.config)
        if args.config
        else eh.load_config(None) | AUDIT_CONFIG
    )
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1

    def session(path):
        return ort.InferenceSession(
            str(path), options, providers=["CPUExecutionProvider"]
        )

    manifest = eh.verify_integrity(args.manifest, args.benchmark_root)
    rows = eh.load_split(args.benchmark_root, manifest, "val_dev")
    embedder = session(args.embedder)
    refs, gallery_digest = eh._enroll(
        embedder, args.gallery, manifest["seen_skus"], cfg
    )
    gallery = eh.Gallery(refs)
    detector_paths = {
        "iter_004": args.incumbent,
        "d2_yolo11s_640": args.path1,
        "local_detector_01": args.path4,
    }
    detectors = {name: session(path) for name, path in detector_paths.items()}
    oracle_cfg = cfg | {
        "detector_conf": 0.01,
        "detector_nms_iou": 0.90,
        "min_box_side": 1,
    }
    coverage = Counter()
    recovered = Counter()
    misses, fps, retrieval, background = [], [], [], []
    for row in rows:
        scene_id, items = row["scene_id"], row["items"]
        scene = eh.read_scene(args.benchmark_root, row)
        truth = np.asarray([item["bbox"] for item in items], dtype=float).reshape(-1, 4)
        raw = {
            name: detect_all(det, scene, oracle_cfg)[:2]
            for name, det in detectors.items()
        }
        boxes, scores = raw["iter_004"]
        audit_boxes = boxes[select(boxes, scores, cfg)]
        ranked = []
        if len(audit_boxes):
            vectors, _ = eh._embed_boxes(embedder, scene, audit_boxes, cfg)
            ranked = gallery.rank(vectors, cfg)
        background.extend(background_scores(truth, audit_boxes, ranked))
        scene_misses, scene_fps = audit_scene(
            scene_id, items, audit_boxes, ranked, cfg["background_threshold"]
        )
        for name, (boxes, scores) in raw.items():
            indices = select(boxes, scores, oracle_cfg | {"max_detections": len(boxes)})
            ious = best_ious(boxes[indices], truth)
            coverage[name] += int((ious >= eh.MATCH_IOU).sum())
            for miss in scene_misses:
                iou = float(ious[miss["gt_index"]])
                miss.setdefault("candidate_ious", {})[name] = iou
                recovered[name] += int(iou >= eh.MATCH_IOU)
        misses.extend(scene_misses)
        fps.extend(scene_fps)
        if len(truth):
            vectors, _ = eh._embed_boxes(embedder, scene, truth, cfg)
            for item, vector, (ranking, score) in zip(
                items, vectors, gallery.rank(vectors, cfg), strict=True
            ):
                sku = item["sku_id"]
                retrieval.append(
                    {
                        "scene_id": scene_id,
                        **item,
                        "rank": ranking.index(sku) + 1,
                        "top5": ranking[:5],
                        "max_centroid_cosine": score,
                        "gt_centroid_cosine": float(
                            vector @ gallery.centroids[gallery.skus.index(sku)]
                        ),
                    }
                )
    count = len(retrieval)
    top1 = sum(row["rank"] == 1 for row in retrieval)
    top5 = sum(row["rank"] <= 5 for row in retrieval)
    data = {
        "split": "val_dev",
        "scene_count": len(rows),
        "runtime": "CPUExecutionProvider",
        "benchmark_manifest_sha256": eh.sha256_file(args.manifest),
        "seen_gallery_sha256": gallery_digest,
        "incumbent_config": cfg,
        "oracle_detection": {
            "confidence": 0.01,
            "nms_iou": 0.90,
            "match_iou": eh.MATCH_IOU,
            "min_box_side_px": 1,
            "max_detections": None,
        },
        "detectors": {
            name: {
                "path": str(path),
                "sha256": eh.sha256_file(path),
                "gt_covered": coverage[name],
                "recall": coverage[name] / count,
                "cohort_recovered": recovered[name],
            }
            for name, path in detector_paths.items()
        },
        "incumbent_miss_cohort": misses,
        "incumbent_miss_counts": dict(Counter(row["cause"] for row in misses)),
        "identity_ceiling": {
            "embedder_path": str(args.embedder),
            "embedder_sha256": eh.sha256_file(args.embedder),
            "gt_count": count,
            "top1": top1,
            "top5": top5,
            "top1_rate": top1 / count,
            "top5_rate": top5 / count,
            "cosines": {
                "GT crops / max centroid": distribution(
                    [row["max_centroid_cosine"] for row in retrieval]
                ),
                "GT crops / true centroid": distribution(
                    [row["gt_centroid_cosine"] for row in retrieval]
                ),
                "Background proxy / max centroid": distribution(background),
                "Accepted background audit / max centroid": distribution(
                    [
                        row["max_centroid_cosine"]
                        for row in fps
                        if row["cause"] == "background_candidate"
                    ]
                ),
            },
            "items": retrieval,
        },
        "label_audit": fps,
        "label_audit_counts": dict(Counter(row["cause"] for row in fps)),
    }
    write_json(args.output / "oracle_report.json", data)
    write_bytes(args.output / "oracle_report.md", render_report(data).encode())
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incumbent", type=Path, default=INCUMBENT / "detector.onnx")
    parser.add_argument(
        "--path1",
        type=Path,
        default=RUNS / "path1_detector_arch/d2_yolo11s_640/detector.onnx",
    )
    parser.add_argument(
        "--path4",
        type=Path,
        default=RUNS / "path4_hard_negatives/local_detector_01/detector.onnx",
    )
    parser.add_argument("--embedder", type=Path, default=INCUMBENT / "embedder.onnx")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--manifest", type=Path, default=eh.MANIFEST)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("/media/storage/cache/taphoa-ml/opus_w5_oracles"),
    )
    data = run(parser.parse_args())
    print(f"{data['incumbent_miss_counts']=} {data['label_audit_counts']=}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
