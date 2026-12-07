"""Select the distilled student's thresholds on val_dev using local CUDA."""

import argparse
import itertools
import json
from pathlib import Path

from PIL import Image

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import postproc_sweep as sweep
from ml.autoresearch.embedder_bakeoff import CACHE


def cuda_session(path, limit):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    providers = [("CUDAExecutionProvider", {"arena_extend_strategy": "kSameAsRequested",
                                          "cudnn_conv_algo_search": "HEURISTIC",
                                          "cudnn_conv_use_max_workspace": "0",
                                          "gpu_mem_limit": limit * 1024**2}), "CPUExecutionProvider"]
    session = ort.InferenceSession(str(path), sess_options=options, providers=providers)
    if session.get_providers()[0] != "CUDAExecutionProvider":
        raise RuntimeError(f"CUDA execution unavailable for {path}")
    session.disable_fallback()
    return session


def candidates(base):
    for conf, nms, background, pads in itertools.product(
            (.20, .25, .30, .35, .40, .45, .50, .55), (.35, .45, .55, .65),
            (None, .20, .30, .40, .50, .55, .60, .65, .70, .75, .80, .85, .90, .94, .97),
            ((0.,), (.08,), (0., .08))):
        yield base | {"detector_conf": conf, "detector_nms_iou": nms, "background_threshold": background,
                      "crop_pads": list(pads)}


def rank(entry):
    return (-entry["metrics"]["end_to_end_f1"], -entry["metrics"]["top1"],
            len(entry["config"]["crop_pads"]))


def main(argv=None):
    import torch  # Load CUDA and cuDNN libraries from the CUDA 12 virtual environment.

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detectors", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=CACHE)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--gallery", type=Path, default=eh.BENCHMARK_ROOT / "references")
    options = parser.parse_args(argv)
    out = options.output
    if not out.resolve().is_relative_to(CACHE):
        parser.error(f"Write sweep output under {CACHE}")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for the threshold sweep")
    manifest = eh.verify_integrity(eh.MANIFEST, options.benchmark_root)
    rows = eh.load_split(options.benchmark_root, manifest, "val_dev")
    side = json.loads((out / "export.json").read_text())["embedder_size"]
    base = eh.DEFAULT_CONFIG | {"embedder_size": side, "embedder_batch": 4}
    grid = list(candidates(base))
    model = cuda_session(out / "embedder.onnx", 1800)
    warmup = Image.new("RGB", (640, 480), (128, 128, 128))
    eh._embed(model, [warmup], base)
    refs, fingerprint = eh._enroll(model, options.gallery, manifest["seen_skus"], base)
    galleries = {True: eh.Gallery(refs)}
    winners = []
    for path in options.detectors:
        detector = cuda_session(path, 1000)
        eh._detect(detector, warmup, base)
        print(f"{path.parent.name}: {len(grid)} configs on val_dev", flush=True)
        metrics = sweep.sweep_split(rows, options.benchmark_root, detector, model, galleries, grid,
                                    measure_latency=False)
        del detector
        results = sorted(({"config": cfg, "metrics": result} for cfg, result in zip(grid, metrics, strict=True)),
                         key=rank)
        report = {"split": "val_dev", "detector": str(path.resolve()), "detector_sha256": eh.sha256_file(path),
                  "gallery_sha256": fingerprint, "provider": "CUDAExecutionProvider", "results": results}
        (out / f"sweep-{path.parent.name}.json").write_text(json.dumps(report, separators=(",", ":")) + "\n")
        winners.append({"detector": report["detector"], **results[0]})
        print(json.dumps(winners[-1]), flush=True)
    best = min(winners, key=rank)
    cfg = best["config"] | {"embedder_batch": eh.DEFAULT_CONFIG["embedder_batch"]}
    (out / "inference_config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    (out / "selection.json").write_text(json.dumps({"winner": best["detector"], "val_dev": winners}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
