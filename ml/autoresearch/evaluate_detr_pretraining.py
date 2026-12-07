"""Select W3 postprocessing on val_dev and replay once with the locked evaluator."""

import argparse
import itertools
import json
from pathlib import Path

from PIL import Image

from ml.autoresearch import eval_harness as eh
from ml.autoresearch.postproc_sweep import build_cache, sweep_split
from ml.autoresearch.prepare_detr_pretraining import write_json


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True, help="Completed Stage C checkpoint directory")
    parser.add_argument("--embedder", type=Path, required=True)
    parser.add_argument("--gallery", type=Path, default=eh.REFERENCES)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument("--cpu-threads", default=4, type=int)
    parser.add_argument("--base-config", default=Path(__file__).with_name("configs") / "iter_009_det800_valdev_ckpt.json",
                        type=Path)
    args = parser.parse_args()
    directory = args.detector.parent
    training = json.loads((args.checkpoint / "training.json").read_text())
    parity = json.loads(args.detector.with_suffix(".parity.json").read_text())
    if training["stage"] != "c" or training["benchmark_manifest_sha256"] != eh.sha256_file(eh.MANIFEST):
        parser.error("Evaluation requires a completed Stage C checkpoint for the locked benchmark")
    if (training["checkpoint_sha256"] != eh.sha256_file(args.checkpoint / "model.safetensors")
            or parity["checkpoint_sha256"] != training["checkpoint_sha256"]
            or parity["detector_sha256"] != eh.sha256_file(args.detector)):
        parser.error("Detector does not match its Stage C checkpoint and export evidence")
    base = eh.load_config(args.base_config) | {
        "detector_format": "xyxy", "detector_size": 640, "detector_conf": .25,
        "detector_nms_iou": .75, "cpu_threads": args.cpu_threads,
    }
    configs = [base | {"detector_conf": conf, "detector_nms_iou": iou}
               for conf, iou in itertools.product((.15, .20, .25, .30, .35, .40), (.75, .80))]
    rows, detector, embedder, galleries, _ = build_cache(args, base)
    probe = Image.new("RGB", (640, 480), (128, 128, 128))
    eh._detect(detector, probe, base)
    eh._embed(embedder, [probe], base)
    scores = sweep_split(rows, args.benchmark_root, detector, embedder, galleries, configs)
    del detector, embedder, galleries
    best = max(range(len(scores)), key=lambda i: (scores[i]["end_to_end_f1"], scores[i]["box_recall"]))
    config_path = directory / "inference_config.json"
    write_json(config_path, configs[best])
    write_json(directory / "val_dev_sweep.json", [
        {"config": cfg, "metrics": score} for cfg, score in zip(configs, scores, strict=True)
    ])
    result = eh.evaluate(
        args.detector, args.embedder, args.gallery, benchmark_root=args.benchmark_root,
        config_path=config_path, include_index_test=True,
    )
    result["detector_cpu_export_parity"] = parity
    write_json(directory / "metrics.json", result)
    print(json.dumps({key: result[key] for key in (
        "val_end_to_end_f1", "box_precision", "box_recall", "exact_count_rate",
        "seen_top1", "seen_top5", "unseen_index_f1", "latency_ms_5crop_est",
    )}))


if __name__ == "__main__":
    main()
