from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness, loop_controller, plot_progress
from ml.autoresearch.generate_lite_100 import ANGLES, build_plan, v3
from ml.autoresearch.prepare_benchmark import SPLITS, partition_families


def test_lite_plan_is_unique_deterministic_and_stratified():
    seen = {f"seen_{i}" for i in range(85)}
    unseen = {f"unseen_{i}" for i in range(15)}
    plan = build_plan(seen, unseen)
    assert plan == build_plan(set(reversed(sorted(seen))), unseen)
    assert len({scene["scene_id"] for scene in plan}) == 100
    assert len({scene["family_id"] for scene in plan}) == 100
    assert len({tuple(sorted(scene["skus"])) for scene in plan}) == 100
    assert Counter(len(scene["skus"]) for scene in plan) == dict.fromkeys(range(1, 6), 20)
    for size in range(1, 6):
        cohort = [scene for scene in plan if len(scene["skus"]) == size]
        assert {scene["background"] for scene in cohort} == set(v3.BG_MAP)
        assert {scene["angle_deg"] for scene in cohort} == set(ANGLES)
        assert sum(bool(set(scene["skus"]) & unseen) for scene in cohort) == 1


def item(sku, box=(0, 0, 20, 20)):
    return {"sku_id": sku, "bbox": box}


def row(scene, family, labels, planned=()):
    return {"scene_id": scene, "family_id": family, "items": [item(sku) for sku in labels],
            "planned_skus": list(planned)}


def test_family_siblings_and_unseen_skus_are_isolated():
    seen, unseen = {"a", "b"}, {"x", "y"}
    rows = [row(f"scene-{i}", f"family-{i}", ["a"] * (i % 5 + 1)) for i in range(100)]
    rows += [
        row("sibling", "family-7", ["b"]),
        row("open-parent", "open-1", ["x"]),
        row("open-sibling", "open-1", ["a"]),
        row("planned-open", "open-2", ["b"], ["y"]),
        row("annotated-open", "open-3", ["y"], ["a"]),
    ]
    split = partition_families(rows, seen, unseen)
    assert split == partition_families(list(reversed(rows)), seen, unseen)
    assert set(split) == set(SPLITS)
    assert all(split.values())
    families = {}
    for name, members in split.items():
        for scene in members:
            assert families.setdefault(scene["family_id"], name) == name
            labels = {x["sku_id"] for x in scene["items"]} | set(scene["planned_skus"])
            if name != "unseen_index_test":
                assert labels <= seen
    assert {r["scene_id"] for members in split.values() for r in members} == {r["scene_id"] for r in rows}
    assert {r["scene_id"] for r in split["unseen_index_test"]} == {
        "open-parent", "open-sibling", "planned-open", "annotated-open",
    }


def test_identical_images_cannot_have_distinct_families():
    rows = [dict(row(f"scene-{i}", f"family-{i}", ["a"]), image_sha256="duplicate") for i in range(2)]
    with pytest.raises(ValueError, match="Identical image"):
        partition_families(rows, {"a"}, {"x"})


def test_metrics_distinguish_localization_retrieval_and_count():
    items = [item("a"), item("b", (25, 0, 45, 20)), item("x", (50, 0, 70, 20))]
    predictions = [
        {"bbox": (0, 0, 20, 20), "ranked_skus": ["a", "b"]},
        {"bbox": (25, 0, 45, 20), "ranked_skus": ["a", "b"]},
        {"bbox": (80, 0, 95, 20), "ranked_skus": ["x"]},
        {"bbox": (0, 0, 20, 20), "ranked_skus": []},
    ]
    metrics = eval_harness.scene_metrics(items, predictions)
    assert metrics["box_precision"] == 0.5
    assert metrics["box_recall"] == pytest.approx(2 / 3)
    assert metrics["end_to_end_f1"] == pytest.approx(2 / 7)
    assert metrics["top1"] == 0.5
    assert metrics["top5"] == 1
    assert metrics["exact_count_rate"] == 0
    assert metrics["count_mae"] == 1
    unseen = eval_harness.scene_metrics(items, predictions, focus_skus={"x"})
    assert unseen["end_to_end_f1"] == 0
    assert eval_harness.unknown_auroc([0.1, 0.3], [0.3, 0.5]) == 0.875
    assert eval_harness.unknown_auroc([], [0.5]) is None


@pytest.fixture()
def locked_manifest(tmp_path):
    splits = {}
    for name in SPLITS:
        path = tmp_path / f"{name}.json"
        path.write_text("[]\n")
        splits[name] = {
            "path": path.name,
            "family_ids": [name],
            "item_count_histogram": {},
            "sha256": eval_harness.sha256_file(path),
        }
    manifest = {
        "schema_version": 1, "seen_skus": ["a"], "unseen_skus": ["x"], "splits": splits,
        "eval_harness_sha256": eval_harness.sha256_file(Path(eval_harness.__file__)),
    }
    path = tmp_path / "benchmark_manifest.json"
    payload = json.dumps(manifest).encode()
    path.write_bytes(payload)
    path.with_suffix(".sha256").write_text(hashlib.sha256(payload).hexdigest())
    return path, manifest


def test_tampered_manifest_bytes_are_rejected(tmp_path, locked_manifest):
    path, manifest = locked_manifest
    assert eval_harness.verify_integrity(path, tmp_path) == manifest
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch for benchmark_manifest.json"):
        eval_harness.verify_integrity(path, tmp_path)


def test_tampered_split_is_rejected_even_when_locked(tmp_path, locked_manifest):
    path, _ = locked_manifest
    (tmp_path / "locked_test.json").write_text("[{}]\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch for locked_test"):
        eval_harness.verify_integrity(path, tmp_path)


def test_harness_digest_is_checked(tmp_path, locked_manifest, monkeypatch):
    path, _ = locked_manifest
    modified_harness = tmp_path / "eval_harness.py"
    modified_harness.write_text("# modified\n")
    monkeypatch.setattr(eval_harness, "__file__", str(modified_harness))
    with pytest.raises(ValueError, match="SHA-256 mismatch for eval_harness.py"):
        eval_harness.verify_integrity(path, tmp_path)


def test_plateau_stops_after_five_ties_or_regressions_and_resets_on_improvement():
    scores = [0.7, 0.7, 0.69, 0.7, 0.68]
    assert loop_controller.loop_status(scores)["non_improving"] == 4
    assert not loop_controller.loop_status(scores)["stop"]
    plateau = loop_controller.loop_status([*scores, 0.7])
    assert plateau["non_improving"] == 5
    assert plateau["plateau_reached"] and plateau["stop"]
    improved = loop_controller.loop_status([*scores, 0.71, 0.7])
    assert improved["non_improving"] == 1
    assert not improved["stop"]


def test_target_stops_at_point_ninety_five():
    assert not loop_controller.loop_status([0.949999999])["stop"]
    status = loop_controller.loop_status([0.9, 0.95])
    assert status["target_reached"] and status["stop"]
    assert not status["plateau_reached"]


def test_plot_progress_generates_png_and_readme_from_ledger(tmp_path):
    digest = "0" * 64
    rows = [
        ("iter_000_v2_baseline", "baseline", 0.179, 0.18, 0.77, 0.0, 0.60, 0.88, 0.40, 0.125, 0.82, 10.1, 1249.4, "Baseline"),
        ("iter_001_cand_a", "keep", 0.502, 0.76, 0.74, 0.41, 0.67, 0.93, 0.48, 0.308, 0.87, 0.8, 1186.6, "Improve synth"),
        ("iter_002_cand_b", "discard", 0.481, 0.71, 0.70, 0.38, 0.65, 0.91, 0.45, 0.290, 0.85, 0.9, 1205.0, "Higher conf | regressed"),
    ]
    ledger = tmp_path / "results.tsv"
    lines = ["\t".join(loop_controller.FIELDS)]
    for iter_id, decision, f1, bp, br, ec, s1, s5, u1, uf1, auroc, mae, lat, hyp in rows:
        lines.append(
            "\t".join(
                [
                    iter_id,
                    "a" * 40,
                    "2026-12-07T08:41:15+00:00",
                    decision,
                    str(f1),
                    "",
                    "",
                    str(bp),
                    str(br),
                    str(ec),
                    str(s1),
                    str(s5),
                    str(u1),
                    str(uf1),
                    str(auroc),
                    str(mae),
                    str(lat),
                    digest,
                    digest,
                    digest,
                    digest,
                    digest,
                    hyp,
                ]
            )
        )
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    png_path = tmp_path / "progress.png"
    readme_path = tmp_path / "README.md"
    plot_progress.generate_progress(results_path=ledger, output_path=png_path, readme_path=readme_path)

    png_bytes = png_path.read_bytes()
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_bytes) > 1024

    readme = readme_path.read_text(encoding="utf-8")
    assert "![Autoresearch Progress](progress.png)" in readme
    assert "`iter_000_v2_baseline`" in readme
    assert "`iter_001_cand_a`" in readme
    assert "`iter_002_cand_b`" in readme
    assert "| baseline |" in readme
    assert "| keep |" in readme
    assert "| discard |" in readme
    assert "Higher conf \\| regressed" in readme
    assert "program.md" in readme
    assert "loop_controller.py" in readme



def test_training_rejects_evaluation_families_and_leaky_checkpoints():
    from ml.autoresearch import train_iteration

    manifest = json.loads(eval_harness.MANIFEST.read_text(encoding="utf-8"))
    train_iteration.assert_no_eval_leakage(manifest, manifest["splits"]["photoreal_train"]["family_ids"])
    for split in train_iteration.HELD_OUT_SPLITS:
        family = manifest["splits"][split]["family_ids"][0]
        with pytest.raises(AssertionError, match=family):
            train_iteration.assert_no_eval_leakage(manifest, ["banana_002", family])
    with pytest.raises(AssertionError):
        train_iteration.resolve_weights("hf:experiments/D1_v3_yolo11n_photoreal/best.pt")
    assert train_iteration.resolve_weights("yolo11n.pt") == "yolo11n.pt"


def test_rebaseline_restarts_best_and_plateau_tracking():
    def row(decision, f1):
        return {"decision": decision, "val_end_to_end_f1": str(f1), "iteration": f"i{f1}"}

    rows = [row("baseline", 0.2), row("keep", 0.6), row("discard", 0.5)]
    assert loop_controller.status_for(rows)["best_f1"] == 0.6
    rebased = loop_controller.status_for([*rows, row("baseline", 0.45), row("keep", 0.5)])
    assert rebased["best_f1"] == 0.5 and rebased["non_improving"] == 0
    assert rebased["iterations"] == 2 and rebased["best_iteration"] == "i0.5"


def test_record_checks_gallery_against_active_rebaseline(tmp_path, monkeypatch):
    old_digest, new_digest = "a" * 64, "b" * 64

    def row(iteration, decision, f1, gallery):
        return {
            "iteration": iteration,
            "decision": decision,
            "val_end_to_end_f1": str(f1),
            "seen_gallery_sha256": gallery,
            "unseen_gallery_sha256": gallery,
        }

    def values(gallery, f1=0.8):
        result = {key: 0.5 for key in loop_controller.FRACTIONS}
        result.update({key: 1.0 for key in loop_controller.NONNEGATIVE})
        result.update({key: "c" * 64 for key in loop_controller.DIGESTS})
        result["val_end_to_end_f1"] = f1
        result["unknown_auroc"] = 0.8
        result["seen_gallery_sha256"] = gallery
        result["unseen_gallery_sha256"] = gallery
        return result

    def record(rows, report, iteration, rebaseline=False):
        monkeypatch.setattr(loop_controller, "report_fields", lambda *_: report)
        args = SimpleNamespace(
            iteration=iteration, hypothesis="gallery rebaseline test", metrics=tmp_path / "metrics.json",
            commit="HEAD", rebaseline=rebaseline,
        )
        args.metrics.write_text("{}", encoding="utf-8")
        ledger_path = tmp_path / f"{iteration}.tsv"
        ledger_path.touch()
        with ledger_path.open("r+", encoding="utf-8") as ledger:
            return loop_controller.record(ledger, rows, args, "c" * 64)

    monkeypatch.setattr(loop_controller.subprocess, "check_output", lambda *_a, **_k: "c" * 40)
    v2 = row(loop_controller.BASELINE, "baseline", 0.72, old_digest)
    v3 = row("iter_014_gallery_v3_rebaseline", "baseline", 0.78, new_digest)

    assert record([v2], values(new_digest), "iter_014_gallery_v3_rebaseline", True)["decision"] == "baseline"
    assert record([v2, v3], values(new_digest), "iter_015_v3_keep")["decision"] == "keep"
    with pytest.raises(ValueError, match="reference SHA-256 differs"):
        record([v2, v3], values(old_digest), "iter_015_v2_rejected")
    assert record([v2], values(old_digest), "iter_001_existing")["decision"] == "keep"
    with pytest.raises(ValueError, match="reference SHA-256 differs"):
        record([v2], values(new_digest), "iter_001_changed")


def test_verify_locked_checks_only_active_benchmark_segment(tmp_path, monkeypatch):
    active_digest = "b" * 64
    monkeypatch.setattr(loop_controller, "sha256_file", lambda *_: active_digest)
    monkeypatch.setattr(loop_controller, "verify_integrity", lambda **_: {})
    rows = [
        {"decision": "baseline", "benchmark_manifest_sha256": "a" * 64},
        {"decision": "keep", "benchmark_manifest_sha256": "a" * 64},
        {"decision": "baseline", "benchmark_manifest_sha256": active_digest},
    ]

    assert loop_controller.verify_locked(Path("manifest"), tmp_path, rows) == active_digest
    rows[-1]["benchmark_manifest_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="manifest SHA-256 differs"):
        loop_controller.verify_locked(Path("manifest"), tmp_path, rows)
    assert loop_controller.verify_locked(Path("manifest"), tmp_path, rows, rebaseline=True) == active_digest
