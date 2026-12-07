import csv

import pytest
from matplotlib.colors import to_rgba

from ml.autoresearch import plot_progress as chart


def result(iteration, score, **fields):
    return {
        "iteration": iteration,
        "decision": "keep",
        "val_end_to_end_f1": str(score),
        "unseen_index_f1": "0.55",
        "box_precision": "0.8",
        "box_recall": "0.7",
        "exact_count_rate": "0.5",
        "seen_top1": "0.8",
        "seen_top5": "0.9",
        "unseen_index_top1": "0.7",
        "latency_ms_5crop_est": "123",
        "hypothesis": "",
        **fields,
    }


def capture_figure(monkeypatch):
    figures = []
    original = chart.plt.subplots

    def capture(*args, **kwargs):
        fig, ax = original(*args, **kwargs)
        figures.append(ax)
        return fig, ax

    monkeypatch.setattr(chart.plt, "subplots", capture)
    return figures


def test_round_one_keeps_emerald_geometry_and_single_gate(tmp_path, monkeypatch):
    figures = capture_figure(monkeypatch)
    rows = [
        result("iter_001_start", 0.67, decision="baseline"),
        result("iter_002_keep", 0.7),
    ]
    chart.plot_progress(rows, tmp_path / "round1.png")
    chart.plot_progress(
        [row | {"round": "1"} for row in rows], tmp_path / "explicit.png"
    )
    assert (tmp_path / "round1.png").read_bytes() == (
        tmp_path / "explicit.png"
    ).read_bytes()
    ax = figures[0]
    assert [(line.get_color(), list(line.get_ydata())) for line in ax.lines] == [
        ("#d97706", [0.95, 0.95]),
        ("#64748b", [0.55, 0.55]),
        ("#059669", [0.67, 0.7]),
    ]


def test_harder_rounds_reset_best_color_annotate_and_document(tmp_path, monkeypatch):
    figures = capture_figure(monkeypatch)
    rows = [
        result("iter_004_start", 0.92, decision="baseline"),
        result("iter_005_keep", 0.93),
        result("round2_baseline", 0.62),
        result("hard_200_improvement", 0.71),
        result("trial3", 0.60, benchmark_round="3"),
        result("hard_400_trial", 0.57),
        result("trial5", 0.51, round="5"),
    ]
    chart.plot_progress(rows, tmp_path / "rounds.png")
    chart.render_readme(rows, tmp_path / "README.md")
    assert (tmp_path / "rounds.png").read_bytes().startswith(b"\x89PNG")
    ax = figures[0]
    purple = [
        line
        for line in ax.lines
        if line.get_color() == "#7c3aed" and line.get_drawstyle() == "steps-post"
    ]
    assert [list(line.get_ydata()) for line in purple] == [
        [0.62, 0.71],
        [0.60],
        [0.57],
        [0.51],
    ]
    assert all(line.get_linewidth() >= 3 for line in purple)
    assert any(line.get_label() == "Hard-round gate (80.0%)" for line in ax.lines)
    assert any(
        (colors == to_rgba("#a855f7", 0.08)).all()
        for group in ax.collections
        for colors in group.get_facecolors()
    )
    notes = {item.get_text(): item.get_color() for item in ax.texts}
    assert notes["71.0%\n(+9.0pp)"] == "#7c3aed"
    for number in range(2, 6):
        assert any(
            note.startswith(f"Round {number}: {number}00 cases") for note in notes
        )
    assert "50-60% cover" in " ".join(notes)
    assert "500 cases" in (tmp_path / "README.md").read_text()


def test_manifest_transitions_and_separate_hard_ledger(tmp_path):
    base = [result("one", 0.8, benchmark_manifest_sha256="a")]
    harder = [
        result("two", 0.7, benchmark_manifest_sha256="a"),
        result("three", 0.6, benchmark_manifest_sha256="b"),
        result("four", 0.5, benchmark_manifest_sha256="b"),
    ]
    assert chart.benchmark_rounds(base + harder) == [1, 1, 2, 2]
    for path, rows in ((tmp_path / "base.tsv", base), (tmp_path / "hard.tsv", harder)):
        with path.open("w") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(base[0]), delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)
    chart.generate_progress(
        tmp_path / "base.tsv",
        tmp_path / "plot.png",
        tmp_path / "README.md",
        hard_results_path=tmp_path / "hard.tsv",
    )
    readme = (tmp_path / "README.md").read_text()
    assert "| `two` | 2 |" in readme
    assert "| `three` | 3 |" in readme


def test_chart_rejects_conflicting_round_metadata():
    with pytest.raises(ValueError, match="round"):
        chart.benchmark_rounds(
            [result("hard_200_trial", 0.7, round="3", benchmark_round="2")]
        )
