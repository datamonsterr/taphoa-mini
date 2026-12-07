#!/usr/bin/env python3
"""Train one committed autoresearch revision on a disposable Orca Colab GPU.

Sync a committed code archive and cached benchmark, then pull the ONNX exports.
Evaluate the downloaded models locally so latency stays comparable.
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
import tempfile
import time
import uuid
from pathlib import Path

COLAB = shutil.which("orca-colab") or str(Path.home() / ".local/bin/orca-colab")
BENCHMARK_ARCHIVE = Path.home() / ".cache/taphoa-ml/autoresearch_benchmark/autoresearch_benchmark.tar.gz"
DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
BENCHMARK_TAR = "v4_autoresearch_benchmark/autoresearch_benchmark.tar.gz"
REMOTE_PACKAGES = (
    "ultralytics", "peft", "pytorch-metric-learning", "timm", "onnx", "onnxruntime",
    "scikit-learn",
)


def stream(command: list[str], cwd: str | None = None) -> None:
    subprocess.run(command, cwd=cwd, check=True)


def stage_detector_checkpoint(staged: Path, synth_config: str) -> None:
    import yaml

    if __package__:
        from .train_iteration import resolve_weights
    else:
        from train_iteration import resolve_weights

    with tarfile.open(staged / "code.tar.gz") as tar:
        with tar.extractfile(synth_config) as config_file:
            model = yaml.safe_load(config_file)["detector"]["model"]
    if model.startswith("hf:"):
        shutil.copyfile(resolve_weights(model), staged / "detector_checkpoint.pt")


def remote(params: dict) -> None:
    import yaml

    stream([sys.executable, "-m", "pip", "install", "-q", *REMOTE_PACKAGES])
    workspace = Path.cwd()
    bench, code, run = (workspace / name for name in ("bench", "code", "run"))
    for archive, dest in (("benchmark.tar.gz", bench), ("code.tar.gz", code)):
        dest.mkdir()
        with tarfile.open(workspace / archive) as tar:
            tar.extractall(dest, filter="data")
    stream(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv"])
    print(f"cpus={os.cpu_count()}", flush=True)
    synth_config = code / params["synth_config"]
    checkpoint = workspace / "detector_checkpoint.pt"
    original_model = None
    if checkpoint.is_file():
        config = yaml.safe_load(synth_config.read_text())
        original_model = config["detector"]["model"]
        config["detector"]["model"] = str(checkpoint)
        synth_config = workspace / "synth_config.yaml"
        synth_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    command = [
        sys.executable, "ml/autoresearch/train_iteration.py", "--backend", "colab",
        "--track", params["track"], "--work-dir", str(run), "--benchmark-root", str(bench),
        "--skip-eval", "--synth-config", str(synth_config),
    ]
    if params["smoke"]:
        command.append("--smoke")
    started = time.monotonic()
    stream(command, cwd=str(code))
    exports = {"detector": ["detector.onnx"], "embedder": ["embedder.onnx"],
               "both": ["detector.onnx", "embedder.onnx"]}[params["track"]]
    for export in exports:
        if not (run / export).is_file():
            raise RuntimeError(f"Training did not export {export}")
    if original_model is not None:
        exported_config = run / "synth_config.yaml"
        config = yaml.safe_load(exported_config.read_text())
        config["detector"]["model"] = original_model
        exported_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    keep = [*exports, "synth_config.yaml", "hybrid/training_mix.json", "detector_training/results.csv"]
    with tarfile.open(workspace / "out.tar.gz", "w:gz") as tar:
        for relative in keep:
            path = run / relative
            if path.is_file():
                tar.add(path, arcname=path.name)
    print(json.dumps({"train_seconds": round(time.monotonic() - started, 1)}), flush=True)


class ColabError(RuntimeError):
    def __init__(self, command: str, result: dict):
        self.result = result
        super().__init__(f"orca-colab {command}: {result.get('error') or result.get('reason') or result.get('task') or result}")


def colab(repo: Path, *args: str, timeout: float | None = None, check: bool = True) -> dict:
    process = subprocess.run(
        [COLAB, *args], cwd=repo, capture_output=True, text=True, timeout=timeout,
    )
    if process.stderr:
        print(process.stderr, end="", file=sys.stderr, flush=True)
    try:
        result = json.loads(process.stdout)
    except ValueError as error:
        raise RuntimeError(f"orca-colab {args[0]} returned invalid JSON (exit {process.returncode})") from error
    if not isinstance(result, dict):
        raise RuntimeError(f"orca-colab {args[0]} returned an unexpected JSON payload")
    result.setdefault("ok", process.returncode == 0)
    if process.returncode:
        result["ok"] = False
    if check and not result["ok"]:
        raise ColabError(args[0], result)
    return result


def allocate(repo: Path, name: str, gpu: str, capacity_retries: int) -> dict:
    lock_retries = 8
    while True:
        reply = colab(repo, "up", "--gpu", gpu, "--new", "--name", name, "--json", check=False)
        if reply["ok"]:
            return reply
        if reply.get("code") == "PROVISIONING_IN_PROGRESS" and lock_retries:
            lock_retries -= 1
            time.sleep(reply.get("retryAfterSeconds", 15))
            continue
        message = str(reply.get("error", ""))
        capacity = (
            "maxConcurrentSessions" in reply
            or reply.get("code") in {"CAPACITY_LIMIT", "GPU_UNAVAILABLE"}
            or re.search(r"\b503\b|runtime available right now|capacity is probably short|quota", message, re.I)
        )
        if (capacity and capacity_retries and reply.get("code") != "BUDGET_REACHED"
                and reply.get("step") not in {"budget", "prerequisites"}):
            capacity_retries -= 1
            time.sleep(120)
            continue
        raise ColabError("up", reply)


def balance(repo: Path) -> float | None:
    try:
        return colab(repo, "credits", "--json", timeout=30).get("estimatedBalanceCu")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"[colab_train] credits unavailable: {error}", file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", choices=("detector", "embedder", "both"), required=True)
    parser.add_argument("--out", type=Path, required=True, help="New local output directory")
    parser.add_argument("--session", required=True, help="Descriptive prefix for the unique runtime name")
    parser.add_argument("--gpu", choices=("L4", "A100", "T4"), default="T4")
    parser.add_argument("--revision", default="HEAD", help="Committed code to train")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--synth-config", default="ml/autoresearch/synth_config.yaml",
                        help="Training config, relative to the repository root")
    parser.add_argument("--benchmark-archive", type=Path, help="Local benchmark tarball to sync")
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--new-retries", type=int, default=0,
                        help="Retry GPU capacity errors every two minutes this many times")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", args.session):
        parser.error("--session must contain only letters, digits, underscores, and dashes")
    if not (0 < args.timeout < float("inf")) or args.new_retries < 0:
        parser.error("--timeout must be finite and positive and --new-retries must be nonnegative")
    if args.benchmark_archive is not None and not args.benchmark_archive.is_file():
        parser.error(f"Benchmark archive does not exist: {args.benchmark_archive}")
    config_path = Path(args.synth_config)
    if config_path.is_absolute() or ".." in config_path.parts:
        parser.error("--synth-config must be a path relative to the committed repository")

    repo = Path(__file__).resolve().parents[2]
    out = args.out.resolve()
    colab(repo, "doctor", "--json")
    archive = args.benchmark_archive or BENCHMARK_ARCHIVE
    if not archive.is_file():
        from huggingface_hub import hf_hub_download

        archive = Path(hf_hub_download(DATASET_REPO, BENCHMARK_TAR, repo_type="dataset"))
    out.mkdir(parents=True, exist_ok=False)
    name = f"{args.session.removeprefix('orca-colab-')}-{uuid.uuid4().hex[:12]}"
    session = f"orca-colab-{name}"
    with tempfile.TemporaryDirectory(prefix="ar-colab-") as directory:
        staged = Path(directory)
        with (staged / "code.tar.gz").open("wb") as handle:
            subprocess.run(
                ["git", "archive", "--format=tar.gz", "--", args.revision, "ml/autoresearch", "ml/train", "ml/scripts"],
                cwd=repo, stdout=handle, check=True,
            )
        if args.track in {"detector", "both"}:
            stage_detector_checkpoint(staged, config_path.as_posix())
        shutil.copyfile(archive, staged / "benchmark.tar.gz")
        shutil.copyfile(__file__, staged / "colab_train.py")
        start_balance = balance(repo)
        started = time.monotonic()
        try:
            allocation = allocate(repo, name, args.gpu, args.new_retries)
            if allocation.get("adopted"):
                session = None
                raise RuntimeError("Orca Colab returned an existing runtime from another machine; no training started")
            session = allocation["name"]
            started = time.monotonic()
            colab(repo, "sync", "--session", session, "--json", str(staged))
            params = json.dumps(
                {"track": args.track, "smoke": args.smoke, "synth_config": args.synth_config}
            )
            job = colab(repo, "job", "submit", "--session", session, "--name", name, "--wait", "--json",
                        "--", "python3", "-u", "colab_train.py", "--remote", params,
                        timeout=args.timeout, check=False)
            task = job.get("task", {})
            log_value = task.get("logPath")
            log_path = Path(log_value) if log_value else None
            if log_path is not None and log_path.is_file():
                shutil.copyfile(log_path, out / "train.log")
            else:
                (out / "train.log").write_text(job.get("output", ""), encoding="utf-8")
            if not job["ok"] or task.get("status") != "succeeded" or task.get("exitCode") != 0:
                raise ColabError("job submit", job)
            colab(repo, "pull", "--session", session, "out.tar.gz", str(out), "--json")
        finally:
            # An interrupted allocation may have recorded the uniquely named session already.
            if session is not None:
                pending = sys.exception()
                try:
                    down = colab(repo, "down", "--session", session, "--json", timeout=60)
                    if not down.get("released"):
                        raise ColabError("down", down)
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    if pending is None:
                        raise
                    pending.add_note(f"Could not confirm release of {session}: {error}")
                finally:
                    elapsed = round((time.monotonic() - started) / 60, 1)
                    end_balance = balance(repo)
                    spent = (round(start_balance - end_balance, 2)
                             if start_balance is not None and end_balance is not None else None)
                    (out / "colab_usage.json").write_text(json.dumps(
                        {"gpu": args.gpu, "session": session, "wall_minutes": elapsed,
                         "balance_before": start_balance, "balance_after": end_balance, "units_spent": spent},
                        indent=2,
                    ) + "\n", encoding="utf-8")
                    print(f"[colab_train] wall={elapsed} min estimated balance change={spent} CU", flush=True)
    with tarfile.open(out / "out.tar.gz") as tar:
        tar.extractall(out, filter="data")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--remote":
        remote(json.loads(sys.argv[2]))
    else:
        raise SystemExit(main())
