"""CPU basket latency for an edge detector + embedder pair (ADR 0015 speed gate).

One basket = one detector pass on a letterboxed scene + one batched embedder call on 5 crops,
including the same Python preprocessing as ``eval_harness.py``. ONNX Runtime CPU only.
The process pins itself to ``--cpus`` (``sched_setaffinity``, same effect as ``taskset -c``)
and uses ``intra_op_num_threads=--threads``. Spinning is off like the Rust worker and CI gate.
Use ``--spinning`` to reproduce the original W1 bench policy. Run one pair per process so peak RSS is per pair.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/autoresearch/edge_bench.py --detector det.onnx --detector-size 640 \
        --embedder emb.onnx --embedder-size 224 --output result.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from eval_harness import DEFAULT_CONFIG, _crop, _detect, _embed, sha256_file


def _session(path: Path, threads: int, *, spinning: bool):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    for pool in ("intra_op", "inter_op"):
        options.add_session_config_entry(f"session.{pool}.allow_spinning", "1" if spinning else "0")
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


def _stats(samples: list[float]) -> dict[str, float]:
    values = np.asarray(samples)
    return {
        "min_ms": round(float(values.min()), 1),
        "p50_ms": round(float(np.percentile(values, 50)), 1),
        "p95_ms": round(float(np.percentile(values, 95)), 1),
        "mean_ms": round(float(values.mean()), 1),
        "max_ms": round(float(values.max()), 1),
    }


def bench(args: argparse.Namespace) -> dict:
    cpus = sorted(int(c) for c in args.cpus.split(","))
    os.sched_setaffinity(0, cpus)
    rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t0 = time.perf_counter()
    detector = _session(args.detector, args.threads, spinning=args.spinning)
    embedder = _session(args.embedder, args.threads, spinning=args.spinning)
    load_ms = (time.perf_counter() - t0) * 1000

    cfg = dict(DEFAULT_CONFIG)
    cfg.update(
        detector_format=args.detector_format, detector_size=args.detector_size,
        detector_conf=args.conf, detector_nms_iou=args.nms_iou,
        embedder_size=args.embedder_size, embedder_batch=args.crops,
        embedder_mean=args.mean, embedder_std=args.mean,
    )
    if args.image:
        scene = Image.open(args.image).convert("RGB")
    else:
        rng = np.random.default_rng(0)
        scene = Image.fromarray(rng.integers(0, 255, (960, 1280, 3), dtype=np.uint8))
    w, h = scene.size
    boxes = [[w * 0.1 * i, h * 0.2, w * 0.1 * i + w * 0.18, h * 0.7] for i in range(args.crops)]

    def basket() -> tuple[float, float, float]:
        start = time.perf_counter()
        _, _ = _detect(detector, scene, cfg)
        mid = time.perf_counter()
        _embed(embedder, [_crop(scene, box, 0.0) for box in boxes], cfg)
        end = time.perf_counter()
        return (end - start) * 1000, (mid - start) * 1000, (end - mid) * 1000

    for _ in range(args.warmup):
        basket()
    load_before = os.getloadavg()[0]
    total, det, emb = zip(*(basket() for _ in range(args.runs)), strict=True)
    load_after = os.getloadavg()[0]
    det_mb = args.detector.stat().st_size / 2**20
    emb_mb = args.embedder.stat().st_size / 2**20
    return {
        "detector": str(args.detector), "embedder": str(args.embedder),
        "detector_sha256": sha256_file(args.detector), "embedder_sha256": sha256_file(args.embedder),
        "detector_size_px": args.detector_size, "embedder_size_px": args.embedder_size,
        "crops": args.crops, "runs": args.runs, "warmup": args.warmup,
        "threads": args.threads, "cpus": cpus, "spinning": args.spinning,
        "basket": _stats(list(total)), "detector_pass": _stats(list(det)), "embed_5crop": _stats(list(emb)),
        "session_load_ms": round(load_ms, 1),
        "files_mb": {"detector": round(det_mb, 1), "embedder": round(emb_mb, 1), "total": round(det_mb + emb_mb, 1)},
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "rss_before_load_mb": round(rss_before / 1024, 1),
        "host": {
            "cpu": platform.processor() or platform.machine(),
            "loadavg_1m": load_after,
            "loadavg_1m_before": load_before,
            "loadavg_1m_after": load_after,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--detector", required=True, type=Path)
    parser.add_argument("--embedder", required=True, type=Path)
    parser.add_argument("--detector-size", type=int, default=640)
    parser.add_argument("--detector-format", default="xyxy", choices=("xyxy", "raw_xywh"))
    parser.add_argument("--embedder-size", type=int, default=224)
    parser.add_argument("--mean", type=float, nargs=3, default=[0.5, 0.5, 0.5], help="mean = std")
    parser.add_argument("--conf", type=float, default=0.5)
    parser.add_argument("--nms-iou", type=float, default=0.3)
    parser.add_argument("--image", type=Path, help="scene image (default: 1280x960 noise)")
    parser.add_argument("--crops", type=int, default=5)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--spinning", action="store_true", help="enable ORT thread spinning as in the W1 benchmark")
    parser.add_argument("--cpus", default="0,1,2,3", help="CPU ids to pin to (distinct physical cores)")
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--label")
    parser.add_argument("--output", type=Path, help="append the JSON result as one line to this file")
    args = parser.parse_args(argv)
    result = bench(args)
    result["label"] = args.label
    line = json.dumps(result)
    print(line)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
