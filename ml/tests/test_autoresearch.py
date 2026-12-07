from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness, loop_controller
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
