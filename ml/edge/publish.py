"""Write ``ml/edge/models.json`` and publish the edge ONNX pair to the HF model repo (issue #502, W1).

Contract keys (read by backend W2) follow ``docs/plans/cv-edge-recognition.md``; everything else is
under ``extra`` and ignored by the backend. Upload goes to ``edge/<version>/`` in the private repo
``datamonsterr/taphoa-vn-recognition-models``; the resulting commit is pinned as ``hf_revision`` and
each file is re-downloaded at that revision and its SHA-256 checked. No gallery image is uploaded.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/publish.py --version edge-v1 --detector det.onnx --embedder emb.onnx \
        --config ml/edge/configs/edge-v1.json --metrics report.json --bench bench.json [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ml" / "autoresearch"))
import eval_harness as eh

REPO = "datamonsterr/taphoa-vn-recognition-models"


def _io(path: Path) -> dict:
    import onnx

    model = onnx.load(str(path), load_external_data=False)
    dims = lambda value: [d.dim_value or d.dim_param for d in value.type.tensor_type.shape.dim]
    opset = max(o.version for o in model.opset_import if o.domain in ("", "ai.onnx"))
    external = any(t.data_location == onnx.TensorProto.EXTERNAL for t in model.graph.initializer)
    return {
        "inputs": [{"name": i.name, "shape": dims(i)} for i in model.graph.input],
        "outputs": [{"name": o.name, "shape": dims(o)} for o in model.graph.output],
        "opset": opset, "external_data": external,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", required=True)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--embedder", type=Path, required=True)
    parser.add_argument("--detector-id", required=True)
    parser.add_argument("--embedder-id", required=True)
    parser.add_argument("--config", type=Path, required=True, help="eval_harness inference config")
    parser.add_argument("--metrics", type=Path, required=True, help="eval_harness report JSON (R1 val_dev, Gallery v3)")
    parser.add_argument("--bench", type=Path, required=True, help="edge_bench.py result JSON line")
    parser.add_argument("--match-thresholds", type=Path, help="JSON with suggested match thresholds from val")
    parser.add_argument("--output", type=Path, default=ROOT / "ml" / "edge" / "models.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg = eh.load_config(args.config)
    metrics = json.loads(args.metrics.read_text())
    bench = json.loads(args.bench.read_text().strip().splitlines()[-1])
    det_io, emb_io = _io(args.detector), _io(args.embedder)
    for name, io in (("detector", det_io), ("embedder", emb_io)):
        if io["opset"] > 17 or io["external_data"]:
            raise SystemExit(f"{name}: opset {io['opset']} / external data {io['external_data']} violates the gate")
    det_name, emb_name = f"{args.detector_id}.onnx", f"{args.embedder_id}.onnx"
    det_sha, emb_sha = eh.sha256_file(args.detector), eh.sha256_file(args.embedder)
    emb_dim = emb_io["outputs"][0]["shape"][-1]
    fill = [round(v * 255) for v in cfg["embedder_mean"]]
    doc = {
        "version": args.version,
        "hf_revision": None,
        "detector": {
            "id": args.detector_id, "path": det_name, "sha256": det_sha,
            "input_side": cfg["detector_size"], "letterbox_fill": [114, 114, 114],
            "mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0],
            "conf": cfg["detector_conf"], "nms_iou": cfg["detector_nms_iou"],
            "max_detections": cfg["max_detections"], "output_layout": "xyxy_score_cls",
        },
        "embedder": {
            "id": args.embedder_id, "path": emb_name, "sha256": emb_sha,
            "input_side": cfg["embedder_size"], "letterbox_fill": fill,
            "mean": cfg["embedder_mean"], "std": cfg["embedder_std"], "output_dim": emb_dim,
        },
        "extra": {
            "hf_repo": REPO,
            "hf_paths": {"detector": f"edge/{args.version}/{det_name}", "embedder": f"edge/{args.version}/{emb_name}"},
            "size_bytes": {"detector": args.detector.stat().st_size, "embedder": args.embedder.stat().st_size},
            "onnx": {"detector": det_io, "embedder": emb_io},
            "detector_notes": (
                "Input: RGB letterbox to input_side x input_side (scale = min(side/w, side/h), centred, "
                "offset = (side - size) // 2, bilinear), pixels / 255, NCHW float32, batch 1. Output [1, N, 6] = "
                "x1, y1, x2, y2, score, cls in letterboxed input pixels, sorted by score; class-agnostic NMS "
                "(IoU 0.30, score >= 0.25, at most 100 rows) runs inside the graph, padding rows are all zeros. Apply conf, "
                "drop boxes with a side < min_box_side px after un-letterboxing, then NMS at nms_iou (idempotent)."
            ),
            "embedder_notes": (
                "Input: RGB crop (floor/ceil xyxy, no pad), letterbox to input_side with fill = letterbox_fill and "
                "bicubic resize (PIL, antialiased), (px/255 - mean)/std, NCHW float32, dynamic batch. "
                "Output already L2-normalized. Gallery: mean of up to 4 reference vectors per SKU, re-normalized."
            ),
            "ci_gate_override": {
                "embedder": {"output_name": emb_io["outputs"][0]["name"], "dim": emb_dim, "side": cfg["embedder_size"],
                             "pad_color": fill[0], "crop_pad": cfg["crop_pads"][0]},
                "detector": {"output_names": [det_io["outputs"][0]["name"]], "imgsz": cfg["detector_size"],
                             "conf_threshold": cfg["detector_conf"], "nms_iou": cfg["detector_nms_iou"],
                             "max_det": cfg["max_detections"]},
            },
            "min_box_side": cfg["min_box_side"],
            "crop_pad": cfg["crop_pads"][0],
            "match": {
                "background_threshold": cfg["background_threshold"],
                "note": "Reject a detection when its best centroid cosine < background_threshold.",
                **(json.loads(args.match_thresholds.read_text()) if args.match_thresholds else {}),
            },
            "metrics_r1_val_dev_gallery_v3": {key: metrics[key] for key in (
                "val_end_to_end_f1", "seen_top1", "seen_top5", "box_precision", "box_recall",
                "exact_count_rate", "count_mae", "unseen_index_top1", "unseen_index_f1", "unknown_auroc",
            ) if key in metrics},
            "metrics_sha": {k: metrics[k] for k in ("benchmark_manifest_sha256", "seen_gallery_sha256")},
            "cpu_bench": {k: bench[k] for k in ("basket", "detector_pass", "embed_5crop", "threads", "cpus", "peak_rss_mb", "host")},
            "teacher": "iter_015_so400m_384_v3 (SigLIP2-SO400M-384 ArcFace EMA, 1152-D)",
        },
    }
    if not args.dry_run:
        from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download

        api = HfApi()
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "models.json"
            card.write_text(json.dumps(doc, indent=1) + "\n")
            ops = [
                CommitOperationAdd(doc["extra"]["hf_paths"]["detector"], str(args.detector)),
                CommitOperationAdd(doc["extra"]["hf_paths"]["embedder"], str(args.embedder)),
                CommitOperationAdd(f"edge/{args.version}/models.json", str(card)),
            ]
            info = api.create_commit(REPO, ops, commit_message=f"edge {args.version}: distilled detector + embedder (#502)")
        doc["hf_revision"] = info.oid
        with tempfile.TemporaryDirectory() as tmp:
            for role in ("detector", "embedder"):
                local = hf_hub_download(REPO, doc["extra"]["hf_paths"][role], revision=info.oid, cache_dir=tmp)
                if eh.sha256_file(Path(local)) != doc[role]["sha256"]:
                    raise SystemExit(f"{role}: downloaded sha256 mismatch at {info.oid}")
            shutil.rmtree(tmp, ignore_errors=True)
    args.output.write_text(json.dumps(doc, indent=1) + "\n")
    print(json.dumps({k: doc[k] for k in ("version", "hf_revision")}))


if __name__ == "__main__":
    main()
