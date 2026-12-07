"""Sweep W1 on val_dev only, then optionally compare CPU INT8 against FP32."""

from __future__ import annotations

import argparse
import itertools
import json
import os
from pathlib import Path

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import postproc_sweep as sweep
from ml.autoresearch.embedder_v4_data import CACHE, SIDE

RUNS = eh.BENCHMARK_ROOT.parent / "autoresearch_runs"
DETECTORS = {
    "path4": RUNS / "path4_hard_negatives/local_detector_01/detector.onnx",
    "path1-d2": RUNS / "path1_detector_arch/d2_yolo11s_640/detector.onnx",
    "incumbent": RUNS / "rerun_f17247f7/iter_004/detector.onnx",
}


def grid(base):
    values = itertools.product(
        (0.10, 0.15, 0.20, 0.25, 0.30, 0.35),
        (0.45, 0.50, 0.55, 0.60),
        (0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50),
        ((0.0,), (0.0, 0.05)),
        ((0, 0.0), (5, 0.5)),
    )
    return [
        base
        | {
            "detector_conf": conf,
            "detector_nms_iou": iou,
            "background_threshold": background,
            "crop_pads": list(pads),
            "rerank_top_k": top,
            "rerank_weight": weight,
        }
        for conf, iou, background, pads, (top, weight) in values
    ]


def ranking_key(result):
    metrics = result["metrics"]
    return tuple(
        -metrics[key]
        for key in ("end_to_end_f1", "exact_count_rate", "box_precision", "box_recall")
    )


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def sweep_val(embedder_path, output, benchmark, gallery):
    import onnxruntime as ort
    import torch  # Load the CUDA 12 runtime bundled in the local GPU environment.

    if (
        not torch.cuda.is_available()
        or "CUDAExecutionProvider" not in ort.get_available_providers()
    ):
        raise RuntimeError("The W1 sweep requires CUDA PyTorch and ONNX Runtime GPU")
    providers = [
        (
            "CUDAExecutionProvider",
            {
                "arena_extend_strategy": "kSameAsRequested",
                "cudnn_conv_algo_search": "HEURISTIC",
                "cudnn_conv_use_max_workspace": "0",
                "gpu_mem_limit": 1700 * 1024**2,
            },
        ),
        "CPUExecutionProvider",
    ]
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1

    def session(path):
        model = ort.InferenceSession(str(path), options, providers=providers)
        if model.get_providers()[0] != "CUDAExecutionProvider":
            raise RuntimeError(f"CUDA provider failed for {path}")
        return model

    manifest = eh.verify_integrity(benchmark_root=benchmark)
    rows = eh.load_split(benchmark, manifest, "val_dev")
    base = eh.load_config(None) | {
        "embedder_size": SIDE,
        "embedder_batch": 4,
        "crop_pads": [0.0],
    }
    embedder = session(embedder_path)
    refs, fingerprint = eh._enroll(embedder, gallery, manifest["seen_skus"], base)
    ranks = {True: eh.Gallery(refs)}
    winners = {}
    for label, path in DETECTORS.items():
        detector = session(path)
        grid_configs = grid(base)
        results = sweep.sweep_split(
            rows,
            benchmark,
            detector,
            embedder,
            ranks,
            grid_configs,
            measure_latency=False,
        )
        ranked = sorted(
            [
                {"metrics": metrics, "config": cfg}
                for metrics, cfg in zip(results, grid_configs, strict=True)
            ],
            key=ranking_key,
        )
        write_json(output / f"sweep_{label}.json", ranked)
        winners[label] = ranked[0] | {"detector": str(path)}
        print(json.dumps({label: winners[label]}), flush=True)
        del detector
    label, result = min(winners.items(), key=lambda entry: ranking_key(entry[1]))
    write_json(output / "inference_config.json", result["config"])
    write_json(
        output / "selection.json",
        {
            "detector_label": label,
            **result,
            "candidates": winners,
            "configs_per_detector": len(grid_configs),
            "gallery_sha256": fingerprint,
            "provider": "CUDAExecutionProvider",
            "gpu": torch.cuda.get_device_name(),
            "embedder_sha256": eh.sha256_file(embedder_path),
        },
    )


def try_int8(embedder_path, output, benchmark, gallery):
    from onnxruntime.quantization import QuantType, quantize_dynamic

    selection = json.loads((output / "selection.json").read_text())
    detector = Path(selection["detector"])
    config = output / "inference_config.json"
    cpu = {
        "detector_path": detector,
        "gallery_root": gallery,
        "benchmark_root": benchmark,
        "config_path": config,
    }
    quantized = output / "embedder-int8.onnx"
    quantize_dynamic(
        str(embedder_path),
        str(quantized),
        op_types_to_quantize=["MatMul"],
        per_channel=True,
        weight_type=QuantType.QInt8,
    )
    baseline = eh.evaluate(embedder_path=embedder_path, **cpu)
    candidate = eh.evaluate(embedder_path=quantized, **cpu)
    drop = 100 * (baseline["seen_top1"] - candidate["seen_top1"])
    keep = (
        drop < 0.5
        and candidate["latency_ms_5crop_est"] < baseline["latency_ms_5crop_est"]
    )
    write_json(
        output / "int8_trial.json",
        {
            "selected": keep,
            "seen_top1_drop_pp": drop,
            "limit_pp": 0.5,
            "fp32": baseline,
            "int8": candidate,
        },
    )
    if keep:
        original = output / "embedder-fp32.onnx"
        if original.exists():
            raise ValueError(f"FP32 archive already exists: {original}")
        os.link(embedder_path, original)
        quantized.replace(embedder_path)
    print(json.dumps({"int8_selected": keep, "seen_top1_drop_pp": drop}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("sweep", "int8"))
    parser.add_argument("--embedder", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=CACHE)
    parser.add_argument("--benchmark", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    args = parser.parse_args()
    if any(
        not path.resolve().is_relative_to(CACHE)
        for path in (args.output, args.embedder)
    ):
        parser.error(f"evaluation artifacts must be under {CACHE}")
    args.output.mkdir(parents=True, exist_ok=True)
    (sweep_val if args.phase == "sweep" else try_int8)(
        args.embedder, args.output, args.benchmark, args.gallery
    )


if __name__ == "__main__":
    main()
