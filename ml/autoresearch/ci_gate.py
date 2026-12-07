#!/usr/bin/env python3
"""Recompute a newly appended autoresearch ledger row from pinned HF artifacts."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from huggingface_hub import get_token, hf_hub_download

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ARTIFACTS = HERE / "hf_artifacts.json"
RESULTS = HERE / "results.tsv"
TOLERANCE = 1e-4


def _rows(path: Path) -> list[dict[str, str]]:
    from loop_controller import read_rows

    with path.open(encoding="utf-8", newline="") as f:
        return read_rows(f)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download(repo_id: str, filename: str, repo_type: str, revision: str) -> Path:
    return Path(hf_hub_download(repo_id=repo_id, filename=filename, repo_type=repo_type, revision=revision))


def _load_config(iteration: str) -> tuple[dict, dict, Path]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", iteration):
        raise ValueError(f"Invalid iteration identifier: {iteration!r}")
    path = HERE / "configs" / f"{iteration}.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    pinned = config.pop("models", None)
    if (
        not isinstance(pinned, dict)
        or set(pinned) != {"repo_id", "revision", "detector_path", "embedder_path"}
        or not isinstance(pinned["repo_id"], str)
        or not isinstance(pinned["revision"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", pinned["revision"])
    ):
        raise ValueError(f"{path.relative_to(ROOT)} must pin the model repo, full revision, and both file paths")
    for key in ("detector_path", "embedder_path"):
        if not isinstance(pinned[key], str):
            raise ValueError(f"Invalid HF model path in {path.relative_to(ROOT)}: {key}")
        value = Path(pinned[key])
        if value.is_absolute() or ".." in value.parts:
            raise ValueError(f"Invalid HF model path in {path.relative_to(ROOT)}: {key}")
    return config, pinned, path


def verify(base_results: Path, results: Path = RESULTS) -> dict:
    before, after = _rows(base_results), _rows(results)
    if len(after) != len(before) + 1 or after[:-1] != before:
        raise ValueError("PR must append exactly one immutable row to results.tsv")
    candidate = after[-1]
    from loop_controller import metric_number, status_for

    metric_number(float(candidate["val_end_to_end_f1"]), "val_end_to_end_f1", 1)
    previous_status = status_for(before)
    status_for(after)
    expected_decision = "keep" if float(candidate["val_end_to_end_f1"]) > previous_status["best_f1"] else "discard"
    if candidate["decision"] != expected_decision:
        raise ValueError(f"loop_controller decision mismatch: expected {expected_decision}, got {candidate['decision']}")

    artifacts = json.loads(ARTIFACTS.read_text(encoding="utf-8"))
    benchmark = artifacts["benchmark"]
    config, models, _ = _load_config(candidate["iteration"])
    hf_token = os.environ.get("HF_TOKEN") or get_token()
    if not hf_token:
        raise ValueError("HF_TOKEN is required to read private autoresearch artifacts")

    work = Path(tempfile.mkdtemp(prefix="taphoa-autoresearch-ci-"))
    try:
        archive = _download(benchmark["repo_id"], benchmark["archive_path"], "dataset", benchmark["revision"])
        manifest = _download(benchmark["repo_id"], benchmark["manifest_path"], "dataset", benchmark["revision"])
        lock = _download(benchmark["repo_id"], benchmark["manifest_sha256_path"], "dataset", benchmark["revision"])
        expected_sha = lock.read_text(encoding="utf-8").split()[0]
        manifest_sha = _sha256(manifest)
        if manifest_sha != expected_sha or manifest_sha != benchmark["manifest_sha256"]:
            raise ValueError("Downloaded benchmark manifest SHA-256 differs from lock/artifact registry")
        if candidate["benchmark_manifest_sha256"] != manifest_sha:
            raise ValueError("Candidate ledger row references a different benchmark manifest")
        with tarfile.open(archive, "r:gz") as bundle:
            bundle.extractall(work, filter="data")
        benchmark_root = work / "autoresearch_benchmark"
        gallery_root = work / "references_100_v2"
        if not benchmark_root.is_dir() or not gallery_root.is_dir():
            raise ValueError("HF benchmark archive is missing benchmark or gallery roots")
        manifest_copy = work / "benchmark_manifest.json"
        manifest_copy.write_bytes(manifest.read_bytes())
        manifest_copy.with_suffix(".sha256").write_bytes(lock.read_bytes())
        detector = _download(models["repo_id"], models["detector_path"], "model", models["revision"])
        embedder = _download(models["repo_id"], models["embedder_path"], "model", models["revision"])
        for name, path in (("detector", detector), ("embedder", embedder)):
            if _sha256(path) != candidate[f"{name}_sha256"]:
                raise ValueError(f"Downloaded {name} digest differs from candidate ledger row")

        # Keep evaluator as a black box. Strip only the CI artifact metadata from inference config.
        config_path = work / "inference.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        report_path = work / "report.json"
        subprocess.run(
            [
                sys.executable,
                str(HERE / "eval_harness.py"),
                "--detector", str(detector),
                "--embedder", str(embedder),
                "--gallery", str(gallery_root),
                "--manifest", str(manifest_copy),
                "--benchmark-root", str(benchmark_root),
                "--config", str(config_path),
                "--output", str(report_path),
            ],
            check=True,
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report["seen_gallery_sha256"] != candidate["seen_gallery_sha256"]:
            raise ValueError("Downloaded seen reference gallery differs from candidate ledger row")
        recomputed = float(report["val_end_to_end_f1"])
        recorded = float(candidate["val_end_to_end_f1"])
        if not math.isfinite(recomputed) or abs(recomputed - recorded) > TOLERANCE:
            raise ValueError(f"val_end_to_end_f1 differs: ledger={recorded:.10f}, recomputed={recomputed:.10f}")
        return {
            "iteration": candidate["iteration"],
            "decision": expected_decision,
            "recorded_val_end_to_end_f1": recorded,
            "recomputed_val_end_to_end_f1": recomputed,
            "tolerance": TOLERANCE,
            "benchmark_manifest_sha256": manifest_sha,
            "benchmark_revision": benchmark["revision"],
            "model_revision": models["revision"],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-results", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(verify(args.base_results), sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, csv.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"autoresearch ledger gate: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
