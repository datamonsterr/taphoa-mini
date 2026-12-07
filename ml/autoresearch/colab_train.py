#!/usr/bin/env python3
"""Train one autoresearch iteration on a Colab GPU through the `colab` CLI.

Locally this script archives the committed code, rents a GPU runtime, runs
`train_iteration.py --backend colab --skip-eval` there, downloads the ONNX
exports, and always stops the runtime. Evaluate the downloaded models locally
with `train_iteration.py --track postprocess` so latency stays comparable.

The same file runs on the VM when `AR_REMOTE_ARGS` is set. The Hugging Face
token travels only as a `colab exec --env` variable; it is never written to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

COLAB = shutil.which("colab") or str(Path.home() / ".local/bin/colab")
DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
BENCHMARK_TAR = "v4_autoresearch_benchmark/autoresearch_benchmark.tar.gz"
REMOTE_PACKAGES = (
    "ultralytics", "peft", "pytorch-metric-learning", "timm", "onnx", "onnxruntime",
    "scikit-learn",
)


def stream(command: list[str], cwd: str | None = None) -> None:
    """Run a command and echo its output, which a kernel would otherwise drop."""
    process = subprocess.Popen(
        command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    for line in process.stdout:
        print(line, end="", flush=True)
    if process.wait():
        raise subprocess.CalledProcessError(process.returncode, command)


def remote(params: dict) -> None:
    from huggingface_hub import hf_hub_download

    stream([sys.executable, "-m", "pip", "install", "-q", *REMOTE_PACKAGES])
    bench = Path("/content/bench")
    if not (bench / "benchmark_manifest.json").exists() and not (bench / "splits").is_dir():
        archive = hf_hub_download(
            DATASET_REPO, BENCHMARK_TAR, repo_type="dataset", local_dir="/content/hf"
        )
        bench.mkdir(exist_ok=True)
        with tarfile.open(archive) as tar:
            tar.extractall(bench, filter="data")
    code = Path("/content/code")
    shutil.rmtree(code, ignore_errors=True)
    code.mkdir()
    with tarfile.open("/content/code.tar.gz") as tar:
        tar.extractall(code, filter="data")
    stream(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv"])
    print(f"cpus={os.cpu_count()}", flush=True)
    run = Path("/content/run")
    shutil.rmtree(run, ignore_errors=True)
    command = [
        sys.executable, "ml/autoresearch/train_iteration.py", "--backend", "colab",
        "--track", params["track"], "--work-dir", str(run), "--benchmark-root", str(bench),
        "--skip-eval", "--synth-config", params["synth_config"],
    ]
    if params["smoke"]:
        command.append("--smoke")
    started = time.time()
    stream(command, cwd=str(code))
    keep = [run / "detector.onnx", run / "embedder.onnx", run / "synth_config.yaml",
            run / "hybrid" / "training_mix.json",
            run / "detector_training" / "results.csv"]
    with tarfile.open("/content/out.tar.gz", "w:gz") as tar:
        for path in keep:
            if path.exists():
                tar.add(path, arcname=path.name)
    print(json.dumps({"train_seconds": round(time.time() - started, 1)}), flush=True)


def colab(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([COLAB, *args], check=check, text=True)


def balance() -> float | None:
    out = subprocess.run([COLAB, "usage"], capture_output=True, text=True).stdout
    match = re.search(r"balance:\s*([0-9.]+)", out)
    return float(match.group(1)) if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", choices=("detector", "embedder", "both"), required=True)
    parser.add_argument("--out", type=Path, required=True, help="New local output directory")
    parser.add_argument("--session", required=True)
    parser.add_argument("--gpu", default="T4")
    parser.add_argument("--revision", default="HEAD", help="Committed code to train")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--synth-config", default="ml/autoresearch/synth_config.yaml",
                        help="Training config, relative to the repository root")
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--new-retries", type=int, default=0,
                        help="Retry allocation every two minutes this many times")
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[2]
    args.out.mkdir(parents=True, exist_ok=False)
    code = args.out / "code.tar.gz"
    with code.open("wb") as handle:
        subprocess.run(
            ["git", "archive", "--format=tar.gz", args.revision,
             "ml/autoresearch", "ml/train", "ml/scripts"],
            cwd=repo, stdout=handle, check=True,
        )
    token = (Path.home() / ".cache/huggingface/token").read_text().strip()
    start_balance = balance()
    started = time.time()
    # Capacity errors (503, one GPU per account) clear when another run ends.
    for attempt in range(args.new_retries + 1):
        if not colab("new", "-s", args.session, "--gpu", args.gpu, check=False).returncode:
            break
        if attempt == args.new_retries:
            raise SystemExit(f"Could not allocate a {args.gpu} runtime")
        time.sleep(120)
    started = time.time()
    try:
        colab("upload", "-s", args.session, str(code), "/content/code.tar.gz")
        params = json.dumps(
            {"track": args.track, "smoke": args.smoke, "synth_config": args.synth_config}
        )
        with (args.out / "train.log").open("w") as log:
            process = subprocess.Popen(
                [COLAB, "exec", "-s", args.session, "-f", __file__,
                 "--timeout", str(args.timeout),
                 "--env", f"AR_REMOTE_ARGS={params}", "--env", f"HF_TOKEN={token}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)
            if process.wait():
                raise SystemExit(f"Remote training failed with exit code {process.returncode}")
        colab("download", "-s", args.session, "/content/out.tar.gz", str(args.out / "out.tar.gz"))
    finally:
        colab("stop", "-s", args.session, check=False)
        elapsed = round((time.time() - started) / 60, 1)
        end_balance = balance()
        spent = (
            round(start_balance - end_balance, 2)
            if start_balance is not None and end_balance is not None else None
        )
        (args.out / "colab_usage.json").write_text(json.dumps(
            {"gpu": args.gpu, "wall_minutes": elapsed, "balance_before": start_balance,
             "balance_after": end_balance, "units_spent": spent}, indent=2) + "\n")
        print(f"[colab_train] wall={elapsed} min units_spent={spent}", flush=True)
    with tarfile.open(args.out / "out.tar.gz") as tar:
        tar.extractall(args.out, filter="data")
    code.unlink()
    return 0


if __name__ == "__main__":
    if os.environ.get("AR_REMOTE_ARGS"):
        remote(json.loads(os.environ["AR_REMOTE_ARGS"]))
    else:
        raise SystemExit(main())
