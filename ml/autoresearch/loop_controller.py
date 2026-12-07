#!/usr/bin/env python3
"""Record scored autoresearch trials and apply the validation stopping rule."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

if __package__ in {None, ""}:
    from eval_harness import BENCHMARK_ROOT, MANIFEST, sha256_file, verify_integrity
else:
    from .eval_harness import BENCHMARK_ROOT, MANIFEST, sha256_file, verify_integrity

RESULTS = Path(__file__).with_name("results.tsv")
BASELINE = "iter_000_v2_baseline"
TARGET = 0.95
PATIENCE = 5
FRACTIONS = (
    "val_end_to_end_f1", "box_precision", "box_recall", "exact_count_rate",
    "seen_top1", "seen_top5", "unseen_index_top1", "unseen_index_f1", "unknown_auroc",
)
NONNEGATIVE = ("count_mae", "latency_ms_5crop_est")
GALLERY_DIGESTS = ("seen_gallery_sha256", "unseen_gallery_sha256")
DIGESTS = ("benchmark_manifest_sha256", "detector_sha256", "embedder_sha256", *GALLERY_DIGESTS)
FIELDS = (
    "iteration", "commit", "timestamp_utc", "decision", *FRACTIONS, *NONNEGATIVE,
    *DIGESTS, "hypothesis",
)


def metric_number(value: object, name: str, upper: float = math.inf) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= upper:
        raise ValueError(f"Invalid {name}: {value!r}")
    return float(value)


def loop_status(scores: Iterable[float]) -> dict:
    best = None
    misses = iterations = 0
    for value in scores:
        score = metric_number(value, "val_end_to_end_f1", 1)
        iterations += 1
        if best is None or score > best:
            best, misses = score, 0
        else:
            misses += 1
    target = best is not None and best >= TARGET
    plateau = misses >= PATIENCE
    return {
        "iterations": iterations,
        "best_f1": best,
        "non_improving": misses,
        "target_reached": target,
        "plateau_reached": plateau,
        "stop": target or plateau,
    }


def read_rows(ledger: TextIO) -> list[dict]:
    reader = csv.DictReader(ledger, delimiter="\t", strict=True)
    if reader.fieldnames != list(FIELDS):
        raise ValueError("Unexpected results.tsv header")
    rows = list(reader)
    if any(None in row or None in row.values() for row in rows):
        raise ValueError("Malformed results.tsv row")
    if rows and rows[0]["iteration"] != BASELINE:
        raise ValueError(f"First measurement must be {BASELINE}")
    if len({row["iteration"] for row in rows}) != len(rows):
        raise ValueError("Duplicate iteration in results.tsv")
    return rows


def status_for(rows: list[dict]) -> dict:
    # A later baseline row (record --rebaseline) restarts best-F1 and plateau tracking.
    starts = [i for i, row in enumerate(rows) if row["decision"] == "baseline"]
    rows = rows[starts[-1]:] if starts else rows
    status = loop_status(float(row["val_end_to_end_f1"]) for row in rows)
    winner = max(rows, key=lambda row: float(row["val_end_to_end_f1"]), default=None)
    return status | {"best_iteration": winner["iteration"] if winner else None}


def verify_locked(manifest: Path, benchmark_root: Path, rows: list[dict]) -> str:
    digest = sha256_file(manifest)
    if any(row["benchmark_manifest_sha256"] != digest for row in rows):
        raise ValueError("Benchmark manifest SHA-256 differs from the recorded ledger")
    verify_integrity(manifest_path=manifest, benchmark_root=benchmark_root)
    return digest


def report_fields(report: dict, benchmark_sha256: str) -> dict:
    splits = report["splits"]
    if not isinstance(splits, dict) or not {"val_dev", "unseen_index_test"} <= splits.keys():
        raise ValueError("Record a report from val_dev and unseen_index_test")
    if "locked_test" in splits:
        raise ValueError("Keep the final locked-test report outside the iteration ledger")
    if report["benchmark_manifest_sha256"] != benchmark_sha256:
        raise ValueError("Evaluation report belongs to a different benchmark manifest")
    for key in DIGESTS:
        if not re.fullmatch(r"[a-f0-9]{64}", report[key]):
            raise ValueError(f"Invalid report digest: {key}")
    metrics = {
        key: metric_number(report[key], key, 1 if key in FRACTIONS else math.inf)
        for key in (*FRACTIONS, *NONNEGATIVE)
        if key != "unknown_auroc" or report[key] is not None
    }
    if metrics["val_end_to_end_f1"] != splits["val_dev"]["end_to_end_f1"]:
        raise ValueError("Report val_end_to_end_f1 differs from val_dev score")
    return metrics | {key: report[key] for key in DIGESTS}


def record(ledger: TextIO, rows: list[dict], args: argparse.Namespace, benchmark_sha256: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.iteration):
        raise ValueError("Iteration ID must contain only letters, numbers, '.', '_', or '-'")
    if any(row["iteration"] == args.iteration for row in rows):
        raise ValueError(f"Iteration already recorded: {args.iteration}")
    if not rows and args.iteration != BASELINE:
        raise ValueError(f"First measurement must be {BASELINE}")
    if not args.hypothesis.strip() or any(char in args.hypothesis for char in "\t\r\n"):
        raise ValueError("Provide a single-line hypothesis without tabs")
    status = status_for(rows)
    if status["stop"]:
        raise ValueError("Validation stopping rule reached")
    values = report_fields(json.loads(args.metrics.read_text(encoding="utf-8")), benchmark_sha256)
    if rows and any(values[key] != rows[0][key] for key in GALLERY_DIGESTS):
        raise ValueError("Evaluation reference SHA-256 differs from the baseline")
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}"],
        cwd=Path(__file__).resolve().parent, text=True,
    ).strip()
    if not rows or args.rebaseline:
        decision = "baseline"
    else:
        decision = "keep" if values["val_end_to_end_f1"] > status["best_f1"] else "discard"
    row = values | {
        "iteration": args.iteration,
        "commit": commit,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "decision": decision,
        "hypothesis": args.hypothesis,
    }
    ledger.seek(0, os.SEEK_END)
    csv.DictWriter(ledger, fieldnames=FIELDS, delimiter="\t", lineterminator="\n").writerow(row)
    ledger.flush()
    os.fsync(ledger.fileno())
    return {"decision": decision} | status_for([*rows, row])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--benchmark-root", type=Path, default=BENCHMARK_ROOT)
    parser.add_argument("--results", type=Path, default=RESULTS)
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--iteration", required=True)
    record_parser.add_argument("--metrics", type=Path, required=True)
    record_parser.add_argument("--hypothesis", required=True)
    record_parser.add_argument("--commit", default="HEAD")
    record_parser.add_argument(
        "--rebaseline", action="store_true",
        help="Record as a new baseline; later decisions compare only against rows from here on",
    )
    commands.add_parser("status")
    commands.add_parser("check-stop", help="exit 0 to stop, 1 to continue, 2 on error")
    commands.add_parser("verify-integrity")
    args = parser.parse_args()
    writing = args.command == "record"
    try:
        with args.results.open("r+" if writing else "r", newline="", encoding="utf-8") as ledger:
            fcntl.flock(ledger, fcntl.LOCK_EX if writing else fcntl.LOCK_SH)
            rows = read_rows(ledger)
            manifest_sha256 = verify_locked(args.manifest, args.benchmark_root, rows)
            if writing:
                status = record(ledger, rows, args, manifest_sha256)
            elif args.command == "verify-integrity":
                status = {"benchmark_manifest_sha256": manifest_sha256, "verified": True}
            else:
                status = status_for(rows)
        print(json.dumps(status, sort_keys=True))
        return int(args.command == "check-stop" and not status["stop"])
    except (OSError, ValueError, KeyError, TypeError, OverflowError, csv.Error, subprocess.CalledProcessError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
