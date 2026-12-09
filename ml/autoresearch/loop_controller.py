#!/usr/bin/env python3
"""Record scored autoresearch trials and apply the validation stopping rule."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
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
    import real_eval
    from eval_harness import BENCHMARK_ROOT, MANIFEST, sha256_file, verify_integrity
else:
    from . import real_eval
    from .eval_harness import BENCHMARK_ROOT, MANIFEST, sha256_file, verify_integrity

RESULTS = Path(__file__).with_name("results.tsv")
RESULTS_REAL = Path(__file__).with_name("results_real.tsv")
BASELINE = "iter_000_v2_baseline"
TARGET = 0.95
PATIENCE = 5
FRACTIONS = (
    "val_end_to_end_f1", "box_precision", "box_recall", "exact_count_rate",
    "seen_top1", "seen_top5", "unseen_index_top1", "unseen_index_f1", "unknown_auroc",
)
NONNEGATIVE = ("count_mae", "latency_ms_5crop_est")
M3_FIELDS = ("m3_median", "m3_p90")
GALLERY_DIGESTS = ("seen_gallery_sha256", "unseen_gallery_sha256")
DIGESTS = ("benchmark_manifest_sha256", "detector_sha256", "embedder_sha256", *GALLERY_DIGESTS)
FIELDS = (
    "iteration", "commit", "timestamp_utc", "decision", FRACTIONS[0], *M3_FIELDS, *FRACTIONS[1:], *NONNEGATIVE,
    *DIGESTS, "hypothesis",
)
# Real-photo ledger (ADR 0013): no unseen-SKU columns; decisions use the paired ΔF1 CI.
REAL_FIELDS = (
    "iteration", "commit", "timestamp_utc", "decision", "real_dev_seen_f1", "f1_ci_low", "f1_ci_high",
    "delta_f1", "delta_ci_low", "delta_ci_high", "box_precision", "box_recall", "exact_count_rate",
    "seen_top1", "seen_top5", "count_mae", "latency_ms_median", "real_manifest_sha256",
    "eval_harness_sha256", "real_eval_sha256", "detector_sha256", "embedder_sha256",
    "detector_git_commit", "embedder_git_commit", "gallery_sha256", "metrics_path", "metrics_sha256",
    "hypothesis",
)
REAL_METRICS = ("box_precision", "box_recall", "exact_count_rate", "seen_top1", "seen_top5")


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


def active_segment(rows: list[dict]) -> list[dict]:
    """Return rows from the latest baseline onward."""
    starts = [i for i, row in enumerate(rows) if row["decision"] == "baseline"]
    return rows[starts[-1]:] if starts else rows


def status_for(rows: list[dict]) -> dict:
    # A later baseline row (record --rebaseline) restarts best-F1 and plateau tracking.
    segment = active_segment(rows)
    status = loop_status(float(row["val_end_to_end_f1"]) for row in segment)
    winner = max(segment, key=lambda row: float(row["val_end_to_end_f1"]), default=None)
    return status | {"best_iteration": winner["iteration"] if winner else None}


def verify_locked(
    manifest: Path, benchmark_root: Path, rows: list[dict], *, rebaseline: bool = False
) -> str:
    digest = sha256_file(manifest)
    segment = active_segment(rows)
    if not rebaseline and any(row["benchmark_manifest_sha256"] != digest for row in segment):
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
    interactions = getattr(args, "interactions", None)
    if getattr(args, "mode", "benchmark") == "real":
        if interactions is not None:
            raise ValueError("--interactions requires benchmark mode")
        return record_real(ledger, rows, args, benchmark_sha256)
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
    if interactions is not None:
        report = json.loads(interactions.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("Interactions report must be a JSON object")
        if "val_end_to_end_f1" in report:
            f1 = metric_number(report["val_end_to_end_f1"], "interactions val_end_to_end_f1", 1)
            if f1 != values["val_end_to_end_f1"]:
                raise ValueError("Interactions val_end_to_end_f1 differs from metrics report")
        values.update({key: metric_number(report.get(key), key) for key in M3_FIELDS})
    segment = active_segment(rows)
    if segment and not getattr(args, "rebaseline", False) and any(
        values[key] != segment[0][key] for key in GALLERY_DIGESTS
    ):
        raise ValueError("Evaluation reference SHA-256 differs from the baseline")
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}"],
        cwd=Path(__file__).resolve().parent, text=True,
    ).strip()
    if not rows or getattr(args, "rebaseline", False):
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


def real_status(rows: list[dict]) -> dict:
    """Incumbent = last baseline/keep row; ties and discards count toward the plateau."""
    incumbent, misses = None, 0
    for row in rows:
        if row["decision"] in ("baseline", "keep"):
            incumbent, misses = row, 0
        else:
            misses += 1
    best = float(incumbent["real_dev_seen_f1"]) if incumbent else None
    target = best is not None and best >= TARGET
    return {
        "iterations": len(rows), "best_f1": best, "non_improving": misses,
        "best_iteration": incumbent["iteration"] if incumbent else None,
        "target_reached": target, "plateau_reached": misses >= PATIENCE, "stop": target or misses >= PATIENCE,
    }


def decide(paired: dict) -> str:
    """keep only when the whole paired ΔF1 95% CI is above zero."""
    low, high = paired["ci95"]
    return "keep" if low > 0 else "discard" if high < 0 else "tie"


def read_real_rows(ledger: TextIO) -> list[dict]:
    reader = csv.DictReader(ledger, delimiter="\t", strict=True)
    if reader.fieldnames is None:
        return []
    if reader.fieldnames != list(REAL_FIELDS):
        raise ValueError("Unexpected results_real.tsv header")
    rows = list(reader)
    if any(None in row or None in row.values() for row in rows):
        raise ValueError("Malformed results_real.tsv row")
    if len({row["iteration"] for row in rows}) != len(rows):
        raise ValueError("Duplicate iteration in results_real.tsv")
    return rows


def verify_locked_real(manifest: Path, root: Path, rows: list[dict]) -> str:
    digest = sha256_file(manifest)
    if any(row["real_manifest_sha256"] != digest for row in rows):
        raise ValueError("Real-photo manifest SHA-256 differs from the recorded ledger")
    real_eval.verify_real_integrity(manifest, root)
    return digest


def _load_report(path: Path, expected_sha256: str | None = None) -> tuple[dict, str]:
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError(f"Incumbent metrics changed since it was recorded: {path}")
    return json.loads(raw), digest


def record_real(ledger: TextIO, rows: list[dict], args: argparse.Namespace, manifest_sha256: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.iteration):
        raise ValueError("Iteration ID must contain only letters, numbers, '.', '_', or '-'")
    if any(row["iteration"] == args.iteration for row in rows):
        raise ValueError(f"Iteration already recorded: {args.iteration}")
    if not args.hypothesis.strip() or any(char in args.hypothesis for char in "\t\r\n"):
        raise ValueError("Provide a single-line hypothesis without tabs")
    status = real_status(rows)
    if status["stop"]:
        raise ValueError("Validation stopping rule reached")
    metrics_path = Path(args.metrics).absolute()
    if any(char in str(metrics_path) for char in "\t\r\n"):
        raise ValueError("Metrics path must not contain tabs or newlines")
    report, metrics_sha256 = _load_report(metrics_path)
    if report.get("mode") != "real_photo":
        raise ValueError("Record a report from real_eval.py")
    if "real_test" in report["splits"]:
        raise ValueError("Keep the final real_test report outside the iteration ledger")
    if report["real_manifest_sha256"] != manifest_sha256:
        raise ValueError("Evaluation report belongs to a different real-photo manifest")
    if report["harness_sha256"] != real_eval.harness_digests():
        raise ValueError("Evaluation report was produced by a different harness")
    if report["placeholder"] and not getattr(args, "allow_placeholder", False):
        raise ValueError("Report comes from a PLACEHOLDER set; pass --allow-placeholder only for dry runs")
    for key in ("detector_sha256", "embedder_sha256", "gallery_sha256"):
        if not re.fullmatch(r"[a-f0-9]{64}", report[key]):
            raise ValueError(f"Invalid report digest: {key}")
    if rows and report["gallery_sha256"] != rows[0]["gallery_sha256"]:
        raise ValueError("Evaluation reference SHA-256 differs from the baseline")
    seen = report["splits"]["real_dev"]["seen"]
    f1 = metric_number(seen["end_to_end_f1"], "real_dev_seen_f1", 1)
    if f1 != report["real_dev_seen_f1"]:
        raise ValueError("Report real_dev_seen_f1 differs from the real_dev seen score")
    # Recompute the CI from per-scene counts rather than trusting the report's summary.
    recomputed = real_eval.bootstrap_f1(list(real_eval.scene_counts(report).values()))
    if not math.isclose(recomputed["f1"], f1, abs_tol=1e-12):
        raise ValueError("Per-scene counts do not reproduce real_dev_seen_f1")
    f1_ci = recomputed["ci95"]
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}"],
        cwd=Path(__file__).resolve().parent, text=True,
    ).strip()
    paired = {"delta_f1": "", "ci95": ["", ""]}
    if not rows:
        decision = "baseline"
    else:
        incumbent = next(row for row in rows if row["iteration"] == status["best_iteration"])
        reference, _ = _load_report(Path(incumbent["metrics_path"]), incumbent["metrics_sha256"])
        paired = real_eval.compare_reports(report, reference)
        decision = decide(paired)
    harness = report["harness_sha256"]
    row = {
        "iteration": args.iteration, "commit": commit,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "decision": decision,
        "real_dev_seen_f1": f1, "f1_ci_low": f1_ci[0], "f1_ci_high": f1_ci[1],
        "delta_f1": paired["delta_f1"], "delta_ci_low": paired["ci95"][0], "delta_ci_high": paired["ci95"][1],
        **{key: metric_number(report[key], key, 1) for key in REAL_METRICS},
        "count_mae": metric_number(report["count_mae"], "count_mae"),
        "latency_ms_median": metric_number(report["latency_ms_median"], "latency_ms_median"),
        "real_manifest_sha256": manifest_sha256, "eval_harness_sha256": harness["eval_harness.py"],
        "real_eval_sha256": harness["real_eval.py"], "detector_sha256": report["detector_sha256"],
        "embedder_sha256": report["embedder_sha256"],
        "detector_git_commit": report["detector"]["git_commit"] or "",
        "embedder_git_commit": report["embedder"]["git_commit"] or "",
        "gallery_sha256": report["gallery_sha256"], "metrics_path": str(metrics_path),
        "metrics_sha256": metrics_sha256, "hypothesis": args.hypothesis,
    }
    ledger.seek(0, os.SEEK_END)
    writer = csv.DictWriter(ledger, fieldnames=REAL_FIELDS, delimiter="\t", lineterminator="\n")
    if ledger.tell() == 0:
        writer.writeheader()
    writer.writerow(row)
    ledger.flush()
    os.fsync(ledger.fileno())
    return {"decision": decision, "paired_delta_f1": paired} | real_status([*rows, row])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("benchmark", "real"), default="benchmark",
                        help="benchmark = Gemini-era val_dev ledger; real = real-photo ledger (ADR 0013)")
    parser.add_argument("--manifest", type=Path, help="default: benchmark or real manifest for --mode")
    parser.add_argument("--benchmark-root", type=Path, help="benchmark root, or real-photo root in real mode")
    parser.add_argument("--results", type=Path, help="default: results.tsv or results_real.tsv for --mode")
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--iteration", required=True)
    record_parser.add_argument("--metrics", type=Path, required=True)
    record_parser.add_argument("--interactions", type=Path, help="M3 summary JSON for the benchmark ledger")
    record_parser.add_argument("--hypothesis", required=True)
    record_parser.add_argument("--commit", default="HEAD")
    record_parser.add_argument("--allow-placeholder", action="store_true", help="real mode dry runs only")
    record_parser.add_argument(
        "--rebaseline", action="store_true",
        help="Record as a new baseline; later decisions compare only against rows from here on",
    )
    commands.add_parser("status")
    commands.add_parser("check-stop", help="exit 0 to stop, 1 to continue, 2 on error")
    commands.add_parser("verify-integrity")
    args = parser.parse_args()
    real = args.mode == "real"
    args.manifest = args.manifest or (real_eval.REAL_MANIFEST if real else MANIFEST)
    args.benchmark_root = args.benchmark_root or (real_eval.REAL_ROOT if real else BENCHMARK_ROOT)
    args.results = args.results or (RESULTS_REAL if real else RESULTS)
    writing = args.command == "record"
    try:
        if real:
            args.results.touch(exist_ok=True)
        with args.results.open("r+" if writing else "r", newline="", encoding="utf-8") as ledger:
            fcntl.flock(ledger, fcntl.LOCK_EX if writing else fcntl.LOCK_SH)
            rows = read_real_rows(ledger) if real else read_rows(ledger)
            verify = verify_locked_real if real else verify_locked
            if real:
                manifest_sha256 = verify(args.manifest, args.benchmark_root, rows)
            else:
                manifest_sha256 = verify(
                    args.manifest, args.benchmark_root, rows,
                    rebaseline=writing and getattr(args, "rebaseline", False),
                )
            if writing:
                status = record(ledger, rows, args, manifest_sha256)
            elif args.command == "verify-integrity":
                key = "real_manifest_sha256" if real else "benchmark_manifest_sha256"
                status = {key: manifest_sha256, "verified": True}
            else:
                status = real_status(rows) if real else status_for(rows)
        print(json.dumps(status, sort_keys=True))
        return int(args.command == "check-stop" and not status["stop"])
    except (OSError, ValueError, KeyError, TypeError, OverflowError, csv.Error, subprocess.CalledProcessError) as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
