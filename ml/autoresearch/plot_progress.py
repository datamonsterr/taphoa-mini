#!/usr/bin/env python3
"""Generate the Karpathy-style autoresearch progress chart and README from results.tsv."""

from __future__ import annotations

import argparse
import csv
import itertools
import re
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mtick

HERE = Path(__file__).resolve().parent
DEFAULT_RESULTS = HERE / "results.tsv"
DEFAULT_OUTPUT = HERE / "progress.png"
DEFAULT_README = HERE / "README.md"
TARGET_F1 = 0.95
HARD_GATE_F1 = 0.80
PURPLE = "#7c3aed"


def load_results(results_path: Path) -> list[dict[str, str]]:
    """Read and validate rows from an autoresearch results.tsv ledger."""
    with results_path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t", strict=True)
        rows = list(reader)
    if not rows:
        raise ValueError(f"No iteration rows found in {results_path}")
    return rows


def _short_label(iteration: str, compact: bool) -> str:
    parts = iteration.split("_", 2)
    if len(parts) == 3 and parts[0] == "iter" and parts[1].isdigit():
        if compact:
            return f"#{int(parts[1])}"
        return f"iter_{parts[1]}\n{parts[2]}"
    return iteration


def benchmark_rounds(rows: list[dict[str, str]], *, hard_start: int | None = None) -> list[int]:
    """Infer the curriculum round using metadata, names, or ordered manifest changes."""
    current, previous_digest = 1, ""
    manifest_rounds = {}
    rounds = []
    for index, row in enumerate(rows):
        iteration = row["iteration"]
        metadata = {str(row[key]).strip() for key in ("benchmark_round", "round") if row.get(key)}
        if len(metadata) > 1 or metadata - {"1", "2", "3", "4", "5"}:
            raise ValueError(f"Invalid or conflicting round metadata for {iteration}")
        naming = re.match(r"(?:round([1-5])|hard_([2-5])00)(?:_|$)", iteration, re.IGNORECASE)
        digest = (row.get("benchmark_manifest_sha256") or "").strip()
        if metadata:
            current = int(next(iter(metadata)))
        elif naming:
            current = int(naming.group(1) or naming.group(2))
        elif index == hard_start:
            current = max(current, 2)
        elif digest and digest != previous_digest:
            if digest in manifest_rounds:
                current = manifest_rounds[digest]
            elif previous_digest:
                current += 1
        if current > 5:
            raise ValueError(f"Could not infer a curriculum round for {iteration}. Set benchmark_round explicitly.")
        if digest:
            manifest_rounds.setdefault(digest, current)
            previous_digest = digest
        rounds.append(current)
    return rounds


def round_label(number: int) -> str:
    coverage = " (50-60% cover)" if number in (2, 3, 4) else ""
    return f"Round {number}: {number * 100} cases{coverage}"


def plot_progress(rows: list[dict[str, str]], output_path: Path) -> None:
    """Render the staircase progress chart to output_path."""
    xs = list(range(len(rows)))
    val_f1s = [float(row["val_end_to_end_f1"]) for row in rows]
    unseen_f1s = [float(row["unseen_index_f1"]) for row in rows]
    decisions = [row["decision"].strip().lower() for row in rows]
    rounds = benchmark_rounds(rows)
    has_hard_rounds = any(number > 1 for number in rounds)
    transitions = [i for i in xs[1:] if rounds[i] != rounds[i - 1]]

    running_best: list[float] = []
    prev_best_at: list[float | None] = []
    best = -1.0
    for index, (score, decision) in enumerate(zip(val_f1s, decisions)):
        if decision == "baseline" or index in transitions:
            best = -1.0
        prev_best_at.append(best if best >= 0.0 else None)
        best = max(best, score)
        running_best.append(best)

    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.edgecolor": "#cbd5e1",
            "axes.linewidth": 0.9,
        }
    )

    fig, ax = plt.subplots(figsize=(10.5, 5.6), dpi=180)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#f8fafc")

    # Grid and target gate
    ax.grid(True, which="major", axis="both", linestyle="-", linewidth=0.6, color="#e2e8f0", zorder=0)
    ax.axhline(
        TARGET_F1,
        color="#d97706",
        linestyle="--",
        linewidth=1.4,
        alpha=0.9,
        label="Target gate (95.0%)",
        zorder=2,
    )
    if has_hard_rounds:
        ax.axhline(HARD_GATE_F1, color=PURPLE, linestyle="--", linewidth=1.4,
                   alpha=0.7, label="Hard-round gate (80.0%)", zorder=2)

    # Secondary faint line for unseen_index_f1
    ax.plot(
        xs,
        unseen_f1s,
        color="#64748b",
        linestyle=":",
        linewidth=1.4,
        marker="s",
        markersize=4.5,
        alpha=0.55,
        label="Unseen Index F1",
        zorder=3,
    )

    # Primary staircase line tracking running best val_end_to_end_f1
    labeled = set()
    cuts = [0, *transitions, len(rows)]
    for start, stop in itertools.pairwise(cuts):
        hard = rounds[start] > 1
        color = PURPLE if hard else "#059669"
        label = "Best Hard-Round Val F1" if hard else "Best Val End-to-End F1"
        width = 3.2 if hard else 2.4
        ax.step(xs[start:stop], running_best[start:stop], where="post", color=color,
                linewidth=width, label=label if hard not in labeled else "_nolegend_", zorder=4)
        labeled.add(hard)
        fill_x, fill_y = xs[start:stop], running_best[start:stop]
        if has_hard_rounds:
            right = stop - 0.5 if stop < len(rows) else stop - 0.55
            ax.hlines(fill_y[-1], fill_x[-1], right, color=color, linewidth=width, zorder=4)
            fill_x = [*fill_x, right]
            fill_y = [*fill_y, fill_y[-1]]
        ax.fill_between(fill_x, 0.0, fill_y, step="post",
                        color="#a855f7" if hard else "#10b981", alpha=0.08, zorder=1)

    for index in transitions:
        ax.axvline(index - 0.5, color=PURPLE, linestyle="--", linewidth=1.1, alpha=0.7, zorder=2)
    for index in [0, *transitions] if rounds[0] > 1 else transitions:
        ax.text(index - 0.42, 0.02, round_label(rounds[index]), rotation=90, fontsize=7,
                color=PURPLE, transform=ax.get_xaxis_transform(), va="bottom")

    for index in [i for i, d in enumerate(decisions) if d == "baseline"][1:]:
        if index in transitions:
            continue
        ax.axvline(index - 0.5, color="#475569", linestyle="-.", linewidth=1.0, zorder=2)
        boundary_label = (
            "gallery v3 rebaseline"
            if rows[index]["iteration"] == "iter_014_gallery_v3_rebaseline"
            else "leakage-free rebaseline"
        )
        ax.text(index - 0.45, 0.02, boundary_label, rotation=90, fontsize=7,
                color="#475569", transform=ax.get_xaxis_transform(), va="bottom")

    # Scatter markers for keep/baseline vs discard
    keep_x = [i for i, d in enumerate(decisions) if d in {"baseline", "keep"}]
    discard_x = [i for i, d in enumerate(decisions) if d == "discard"]

    if discard_x:
        ax.scatter(
            discard_x,
            [val_f1s[i] for i in discard_x],
            marker="x",
            s=64,
            linewidths=1.8,
            color=[PURPLE if rounds[i] > 1 else "#94a3b8" for i in discard_x] if has_hard_rounds else "#94a3b8",
            label="Discard",
            zorder=5,
        )

    if keep_x:
        ax.scatter(
            keep_x,
            [val_f1s[i] for i in keep_x],
            marker="o",
            s=78,
            color=[PURPLE if rounds[i] > 1 else "#059669" for i in keep_x] if has_hard_rounds else "#059669",
            edgecolors="#ffffff",
            linewidths=1.5,
            label="Baseline / Keep",
            zorder=6,
        )

    # Annotations for kept/baseline iterations
    for idx in keep_x:
        score = val_f1s[idx]
        prev = prev_best_at[idx]
        if prev is None or decisions[idx] == "baseline":
            note = f"baseline\n{score * 100:.1f}%"
        else:
            delta_pp = (score - prev) * 100.0
            note = (f"{score * 100:.1f}%\n({delta_pp:+.1f}pp)" if rounds[idx] > 1
                    else f"{score * 100:.1f}%\n(+{delta_pp:.1f}pp)")
        y_offset = -24 if score > 0.88 else 10
        hard = rounds[idx] > 1
        ax.annotate(
            note,
            xy=(idx, score),
            xytext=(0, y_offset),
            textcoords="offset points",
            ha="center",
            va="bottom" if y_offset > 0 else "top",
            fontsize=8.5,
            fontweight="bold",
            color=PURPLE if hard else "#065f46",
            bbox={"boxstyle": "round,pad=0.22", "facecolor": "#f5f3ff" if hard else "#ecfdf5",
                  "edgecolor": "#ddd6fe" if hard else "#a7f3d0", "linewidth": 0.7},
            zorder=7,
        )

    # Axes, labels, and title
    compact_labels = len(rows) >= 8
    ax.set_xticks(xs)
    ax.set_xticklabels(
        [_short_label(row["iteration"], compact=compact_labels) for row in rows],
        fontsize=8.5,
        color="#334155",
    )
    ax.set_xlim(-0.45, max(len(rows) - 0.55, 0.55))
    ax.set_ylim(-0.02, 1.04)
    ax.yaxis.set_major_formatter(mtick.PercentFormatter(1.0, decimals=0))
    ax.tick_params(axis="y", labelsize=9, colors="#334155")

    ax.set_ylabel("Validation End-to-End F1", fontsize=10, fontweight="bold", color="#1e293b", labelpad=8)
    ax.set_xlabel("Autoresearch Iteration", fontsize=10, fontweight="bold", color="#1e293b", labelpad=8)
    ax.set_title(
        f"Autoresearch Progress — Best Val F1: {best * 100:.2f}% ({len(rows)} iterations)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        pad=14,
    )

    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    ax.legend(
        loc="upper left",
        bbox_to_anchor=(0.01, 0.93),
        frameon=True,
        facecolor="#ffffff",
        edgecolor="#e2e8f0",
        fontsize=8.5,
        ncol=2,
    )

    fig.tight_layout()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=180)
    plt.close(fig)


def render_readme(rows: list[dict[str, str]], readme_path: Path, image_name: str = "progress.png") -> None:
    """Write ml/autoresearch/README.md with the embedded chart, iteration table, and quickstart."""
    rounds = benchmark_rounds(rows)
    has_hard_rounds = any(number > 1 for number in rounds)
    best_f1 = {}
    for row, number in zip(rows, rounds, strict=True):
        best_f1[number] = max(best_f1.get(number, 0), float(row["val_end_to_end_f1"]))
    table_lines = [
        "| Iteration | Decision | Val F1 | Box P / R | Exact Count | Seen Top-1 / Top-5 | Unseen Top-1 / F1 | Latency | Hypothesis |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    if has_hard_rounds:
        table_lines[0] = table_lines[0].replace("| Iteration |", "| Iteration | Round |")
        table_lines[1] = table_lines[1].replace("| --- |", "| --- | ---: |", 1)
    for row, number in zip(rows, rounds, strict=True):
        val_f1 = float(row["val_end_to_end_f1"])
        val_cell = f"**{val_f1 * 100:.2f}%**" if val_f1 == best_f1[number] else f"{val_f1 * 100:.2f}%"
        box_pr = f"{float(row['box_precision']) * 100:.1f}% / {float(row['box_recall']) * 100:.1f}%"
        exact_count = f"{float(row['exact_count_rate']) * 100:.1f}%"
        seen_top = f"{float(row['seen_top1']) * 100:.1f}% / {float(row['seen_top5']) * 100:.1f}%"
        unseen_top_f1 = f"{float(row['unseen_index_top1']) * 100:.1f}% / {float(row['unseen_index_f1']) * 100:.1f}%"
        latency = f"{float(row['latency_ms_5crop_est']):.0f} ms"
        hypothesis = " ".join(row["hypothesis"].split()).replace("|", "\\|")
        round_cell = f" {number} |" if has_hard_rounds else ""
        table_lines.append(
            f"| `{row['iteration']}` |{round_cell} {row['decision']} | {val_cell} | {box_pr} | {exact_count} | "
            f"{seen_top} | {unseen_top_f1} | {latency} | {hypothesis} |"
        )

    notes = []
    if sum(row["decision"] == "baseline" for row in rows) > 1:
        notes = [
            "## Rebaselines",
            "",
            ("Each later `baseline` row restarts best-F1 and plateau tracking (`record --rebaseline`). "
             "`iter_014_gallery_v3_rebaseline` adopts the corrected reference gallery; v2-era rows are "
             "not comparable on identification or unseen-SKU metrics across this boundary. "
            "Rows `iter_001`–`iter_003` used V3 checkpoints that were trained on Banana families from "
            "`val_dev`, `locked_test` and `unseen_index_test`; they stay for history only. "
            "`train_iteration.py` now fails if any evaluation family reaches training or a V3 checkpoint "
            "seeds a model. Model files stay outside Git; `results.tsv` records their SHA-256."),
            "",
        ]
    if has_hard_rounds:
        notes.extend([
            "## Benchmark curriculum",
            "",
            *(f"- {round_label(number)}" for number in range(1, 6)),
            "",
            ("Each round adds 100 Lite cases. Rounds 2–5 target 50–60% product cover. Each round "
            "starts its own best-F1 staircase, with emerald for Round 1 and purple for the harder rounds. "
            "The harder rounds show an 80.0% gate alongside the 95.0% target."),
            "",
            ("Use `benchmark_round`, `round`, an iteration prefix like `round2_` or `hard_200_`, "
            "or ordered manifest digest changes to identify rounds. Append a separate ledger with `--hard-results`."),
            "",
        ])
    content = "\n".join(
        [
            "# Vision Autoresearch Progress",
            "",
            f"![Autoresearch Progress]({image_name})",
            "",
            "## Iterations",
            "",
            *table_lines,
            "",
            *notes,
            "## Quickstart",
            "",
            "1. Read the loop protocol and phase plan in [`program.md`](program.md).",
            "2. Verify benchmark integrity and check stopping status with `ml/.venv/bin/python ml/autoresearch/loop_controller.py status`.",
            "3. After recording a new trial in `results.tsv`, regenerate this chart and table with `ml/.venv/bin/python ml/autoresearch/plot_progress.py`.",
            "",
            ("Use `postproc_sweep.py` to screen confidence, NMS, background rejection, and reranking on "
            "`val_dev`. Replay any apparent improvement with `eval_harness.py --include-index-test` before "
            "recording it. Use unseen-index scores for reporting only and keep `locked_test` sealed until the stopping rule fires."),
            "",
            ("[`hf_artifacts.json`](hf_artifacts.json) pins the benchmark snapshot and winning ONNX pair. "
            "It also records the latest replay pair when it differs from the winner. "
            "The replay config at `configs/<iteration>.json` pins that row's model revision and paths. "
            "A PR that changes `results.tsv` runs `.github/workflows/ml-autoresearch-gate.yml`. It preserves the "
            "base ledger byte for byte, checks each appended decision in order (including rebaselines), and "
            "verifies and replays the latest appended row on CPU from pinned private Hugging Face artifacts. "
            "Repository secret `HF_TOKEN` must have read access to both private repositories."),
            "",
            "## Checkout interaction replay (M3)",
            "",
            ("Replay a JSONL file with `scene_id`, `items`, and `predictions` on each line, "
             "or generate predictions from local models on `val_dev`."),
            "",
            "```bash",
            "python ml/autoresearch/interaction_sim.py predictions.jsonl --output m3.json",
            "python ml/autoresearch/interaction_sim.py --models --detector detector.onnx --embedder embedder.onnx \\",
            "  --gallery references --config config.json --dump-predictions predictions.jsonl --output m3.json",
            "```",
            "",
            ("Model mode includes `val_end_to_end_f1` from the same predictions. Use the same models, gallery, "
             "config, and benchmark as the metrics report. Pass `--interactions m3.json` to "
             "`loop_controller.py record` to store M3 median and p90 next to F1."),
            "",
        ]
    )
    readme_path.parent.mkdir(parents=True, exist_ok=True)
    readme_path.write_text(content, encoding="utf-8")


def generate_progress(
    results_path: Path = DEFAULT_RESULTS,
    output_path: Path = DEFAULT_OUTPUT,
    readme_path: Path = DEFAULT_README,
    *,
    hard_results_path: Path | None = None,
) -> None:
    """Load results.tsv and write both progress.png and README.md."""
    rows = load_results(results_path)
    if hard_results_path is not None:
        combined = rows + load_results(hard_results_path)
        rounds = benchmark_rounds(combined, hard_start=len(rows))
        rows = [row | {"benchmark_round": str(number)} for row, number in zip(combined, rounds, strict=True)]
    plot_progress(rows, output_path)
    render_readme(rows, readme_path, image_name=output_path.name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--hard-results", type=Path, help="Append a separate harder-round ledger")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--readme", type=Path, default=DEFAULT_README)
    args = parser.parse_args()
    generate_progress(args.results, args.output, args.readme, hard_results_path=args.hard_results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
