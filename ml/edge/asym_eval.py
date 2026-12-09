"""Asymmetric retrieval eval: gallery indexed by the teacher, query crops embedded by the student.

Runs the locked ``eval_harness`` (or ``postproc_sweep``) unchanged except that gallery enrollment
uses ``--gallery-embedder`` at ``--gallery-size``. Teacher gallery vectors are cached on disk keyed
by the teacher SHA-256, gallery reference fingerprint and SKU list (index jobs are offline).

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/asym_eval.py harness --detector det.onnx --embedder student_1152.onnx \
        --config ml/edge/configs/edge.json --output report.json
    $PY ml/edge/asym_eval.py sweep --detector det.onnx --embedder student_1152.onnx --config ... --output sweep.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ml.autoresearch import eval_harness as eh

TEACHER = Path("/media/storage/cache/taphoa-ml/colab_so400m_384_arcface/export_ep8_ema/embedder.onnx")
GALLERY_V3 = Path.home() / ".cache" / "taphoa-ml" / "references_100_v3"
CACHE = Path("/media/storage/cache/taphoa-ml/edge_w1/teacher_gallery_cache")


def patch_enroll(teacher: Path, side: int, threads: int) -> None:
    import onnxruntime as ort

    original = eh._enroll
    teacher_sha = eh.sha256_file(teacher)
    session = None

    def enroll(_session, root, skus, cfg):
        nonlocal session
        key = hashlib.sha256(json.dumps([teacher_sha, str(root), sorted(skus), side]).encode()).hexdigest()[:16]
        path = CACHE / f"{key}.npz"
        if path.is_file():
            data = np.load(path, allow_pickle=False)
            names = [str(n) for n in data["skus"]]
            return {n: data[f"v_{i}"] for i, n in enumerate(names)}, str(data["fingerprint"])
        if session is None:
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            session = ort.InferenceSession(str(teacher), options, providers=["CPUExecutionProvider"])
        refs, fingerprint = original(session, root, skus, cfg | {"embedder_size": side})
        CACHE.mkdir(parents=True, exist_ok=True)
        np.savez(path, skus=np.array(list(refs)), fingerprint=np.array(fingerprint),
                 **{f"v_{i}": v for i, v in enumerate(refs.values())})
        return refs, fingerprint

    eh._enroll = enroll


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("harness", "sweep"))
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--embedder", type=Path, required=True, help="query (student) embedder")
    parser.add_argument("--gallery-embedder", type=Path, default=TEACHER)
    parser.add_argument("--gallery-size", type=int, default=384)
    parser.add_argument("--gallery", type=Path, default=GALLERY_V3)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--include-index-test", action="store_true")
    parser.add_argument("--threads", type=int, default=6, help="teacher enrollment threads")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    patch_enroll(args.gallery_embedder, args.gallery_size, args.threads)
    if args.mode == "harness":
        report = eh.evaluate(args.detector, args.embedder, args.gallery, config_path=args.config,
                             include_index_test=args.include_index_test)
        report["gallery_embedder_sha256"] = eh.sha256_file(args.gallery_embedder)
        report["gallery_embedder_size"] = args.gallery_size
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({k: report.get(k) for k in (
            "val_end_to_end_f1", "seen_top1", "seen_top5", "box_precision", "box_recall", "unseen_index_f1")}))
    else:
        from ml.autoresearch import postproc_sweep

        sys.argv = ["postproc_sweep", "--detector", str(args.detector), "--embedder", str(args.embedder),
                    "--gallery", str(args.gallery), "--base-config", str(args.config), "--top", str(args.top),
                    "--output", str(args.output)]
        postproc_sweep.main()


if __name__ == "__main__":
    main()
