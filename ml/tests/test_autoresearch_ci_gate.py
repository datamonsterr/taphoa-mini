import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import ci_gate, loop_controller


@pytest.fixture
def ledgers(tmp_path):
    def write(base, appended):
        def save(path, rows):
            with path.open("w", encoding="utf-8", newline="") as ledger:
                writer = csv.DictWriter(ledger, loop_controller.FIELDS, delimiter="\t", lineterminator="\n")
                writer.writeheader()
                for index, (decision, score) in enumerate(rows):
                    writer.writerow({
                        "iteration": loop_controller.BASELINE if index == 0 else f"iter_{index:03d}",
                        "decision": decision,
                        "val_end_to_end_f1": score,
                        "hypothesis": "test trial",
                    })

        before, after = tmp_path / "base.tsv", tmp_path / "results.tsv"
        save(before, base)
        save(after, base + appended)
        return before, after

    return write


def test_gate_rebaseline_restarts_best_and_plateau(ledgers):
    base = [("baseline", 0.7)] + [("discard", 0.6)] * 4
    appended = [("baseline", 0.4), ("keep", 0.5), ("discard", 0.5)]
    rows = ci_gate._appended_rows(*ledgers(base, appended))
    assert [(row["decision"], float(row["val_end_to_end_f1"])) for row in rows] == appended


def test_gate_accepts_initial_and_single_append(ledgers):
    initial = [("baseline", 0.6)]
    assert ci_gate._appended_rows(*ledgers([], initial))[0]["decision"] == "baseline"
    assert ci_gate._appended_rows(*ledgers(initial, [("keep", 0.7)]))[0]["decision"] == "keep"


@pytest.mark.parametrize(("appended", "error"), [
    ([], "append at least one row"),
    ([("discard", 0.8), ("keep", 0.85)], "iter_001:.*expected keep, got discard"),
    ([("keep", "nan"), ("keep", 0.8)], "Invalid val_end_to_end_f1"),
    ([("keep", 0.95), ("baseline", 0.5)], "iter_002: validation stopping rule reached"),
])
def test_gate_checks_each_append(ledgers, appended, error):
    with pytest.raises(ValueError, match=error):
        ci_gate._appended_rows(*ledgers([("baseline", 0.7)], appended))


def test_gate_rejects_byte_edits_to_old_rows(ledgers):
    base, results = ledgers([("baseline", 0.7)], [("keep", 0.8)])
    results.write_bytes(results.read_bytes().replace(b"\ttest trial\n", b'\t"test trial"\n', 1))
    with pytest.raises(ValueError, match="byte for byte"):
        ci_gate._appended_rows(base, results)
