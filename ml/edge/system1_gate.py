#!/usr/bin/env python3
"""Calibrate the backend System-1 basket gate for an edge model pair on R1 val_dev.

Runs ``hybrid_jev_reranker`` twice on Gallery v3 val_dev: vision only, then
``dual_head_scene_batch`` (one Typesafe call per basket, cached on disk). Then it
replays the backend gate (``system1.rs::should_escalate`` plus the relaxed-count
mismatch in ``system1/scan.rs``) for a grid of ``system1_high`` values. Escalated
baskets take the hybrid answer and skipped baskets keep the vision answer. Scores
use the locked harness counters.

Pass ``--offline`` to reuse cached responses without calling the API.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import hybrid_jev_reranker as hjr

MIN_MARGIN = 0.10  # system1.rs MIN_MARGIN
GRID = [round(x, 2) for x in np.arange(0.30, 0.86, 0.01)]


def run(argv: list[str]) -> list[Counter]:
    """Run the reranker and capture per-basket locked counters in scene order."""
    captured: list[Counter] = []
    original = eh._scene_counts

    def capture(*args, **kwargs):
        counts = original(*args, **kwargs)
        captured.append(counts)
        return counts

    eh._scene_counts = capture
    try:
        if hjr.main(argv) != 0:
            raise RuntimeError(f"hybrid_jev_reranker failed: {argv}")
    finally:
        eh._scene_counts = original
    return captured


def by_scene(path: Path) -> dict[str, list[dict]]:
    logs = json.loads(path.read_text())
    (group,) = logs.values()
    (crops,) = group.values()
    scenes: dict[str, list[dict]] = {}
    for crop in crops:
        scenes.setdefault(crop["scene_id"], []).append(crop)
    return scenes


def escalate(vision: list[dict], relaxed: list[dict], high: float, *, mismatch_rule: bool) -> bool:
    """Mirror System1::basket_gate for one basket."""
    mismatch = mismatch_rule and any(
        c["det_conf"] >= 0.25 and c["top1_sim"] >= 0.35 and (c["det_conf"] < 0.50 or c["top1_sim"] < 0.48)
        for c in relaxed
    )
    return mismatch or any(c["top1_sim"] < high or c["gap"] < MIN_MARGIN - 1e-6 for c in vision)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", required=True, type=Path)
    parser.add_argument("--embedder", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help=f"Directory under {hjr.OUTPUT}")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--report", type=Path, help="Write the gate report JSON here")
    args = parser.parse_args(argv)

    common = [
        "--detector", str(args.detector), "--embedder", str(args.embedder), "--config", str(args.config),
        "--output", str(args.output), "--gallery", "v3", "--split", "val_dev", "--workers", "2",
    ]
    vision_counts = run([*common, "--stage", "vision"])
    hybrid_counts = run([*common, "--stage", "full", "--mode", hjr.DUAL_HEAD, *(["--offline"] if args.offline else [])])
    manifest = eh.verify_integrity()
    scene_ids = [row["scene_id"] for row in eh.load_split(eh.BENCHMARK_ROOT, manifest, "val_dev")]
    if not len(scene_ids) == len(vision_counts) == len(hybrid_counts):
        raise RuntimeError("per-basket counters do not line up with val_dev scenes")
    vision_logs = by_scene(args.output / "vision_v3_val_dev_crops.json")
    hybrid_logs = by_scene(args.output / f"full_v3_val_dev_{hjr.DUAL_HEAD}_crops.json")

    def clean(counts: Counter) -> bool:
        return counts["recognized"] == counts["ground_truth"] == counts["predictions"]

    request_ms = [
        next(c["request_ms"] for c in hybrid_logs[s] if c["request_ms"] is not None)
        for s in scene_ids
        if any(c["request_ms"] is not None for c in hybrid_logs.get(s, []))
    ]
    clean_ids = {s for s, c in zip(scene_ids, vision_counts, strict=True) if clean(c)}
    summary = {
        "vision": eh._summarize(sum(vision_counts, Counter())),
        "hybrid_all": eh._summarize(sum(hybrid_counts, Counter())) | {"calls": len(request_ms)},
        "api_ms": {
            "p50": float(np.percentile(request_ms, 50)) if request_ms else None,
            "p95": float(np.percentile(request_ms, 95)) if request_ms else None,
        },
        "baskets": len(scene_ids),
        "clean_baskets": len(clean_ids),
        "gate": {},
    }
    for rule in ("backend", "no_mismatch"):
        rows = []
        for high in GRID:
            total, escalated = Counter(), set()
            for s, v, h in zip(scene_ids, vision_counts, hybrid_counts, strict=True):
                if escalate(vision_logs.get(s, []), hybrid_logs.get(s, []), high, mismatch_rule=rule == "backend"):
                    escalated.add(s)
                    total += h
                else:
                    total += v
            m = eh._summarize(total)
            rows.append({
                "system1_high": high,
                "escalated": len(escalated) / len(scene_ids),
                "clean_call_reduction": 1 - len(escalated & clean_ids) / max(1, len(clean_ids)),
                "end_to_end_f1": m["end_to_end_f1"],
                "top1": m["top1"],
            })
        summary["gate"][rule] = rows
    # classify.rs: `matched` when top >= match and top - runner_up >= margin. Calibrate on vision
    # crops that hit a ground-truth box (centroid scores; the backend scores per reference).
    located = [c for s in scene_ids for c in vision_logs.get(s, []) if c["ground_truth"] is not None]
    match_rows = []
    for match in GRID:
        for margin in (0.0, 0.02, 0.05, 0.10):
            hit = [c for c in located if c["top1_sim"] >= match and c["gap"] >= margin - 1e-6]
            correct = sum(c["visual_top1"] == c["ground_truth"] for c in hit)
            match_rows.append({"match": match, "margin": margin, "coverage": len(hit) / max(1, len(located)),
                               "precision": correct / len(hit) if hit else None})
    summary["match"] = match_rows
    text = json.dumps(summary, indent=2)
    if args.report:
        args.report.write_text(text + "\n")
    print(json.dumps({k: summary[k] for k in ("vision", "hybrid_all", "api_ms", "baskets", "clean_baskets")}, indent=1))
    for rule, rows in summary["gate"].items():
        print(rule)
        for r in rows[::5]:
            print(f"  T_hi={r['system1_high']:.2f} esc={r['escalated']:.2f} clean_red={r['clean_call_reduction']:.2f} "
                  f"F1={r['end_to_end_f1']:.4f} top1={r['top1']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
