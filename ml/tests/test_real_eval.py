import csv
import json
import sys
from argparse import Namespace
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness, loop_controller, real_eval
from ml.autoresearch.make_placeholder_real import split_sessions

SEEN, UNSEEN = ["a", "b"], ["x"]


# ---------------------------------------------------------------- bootstrap


def test_bootstrap_ci_brackets_micro_f1_and_is_seeded():
    counts = [[3, 1, 0], [1, 0, 2], [2, 2, 1], [0, 0, 1], [4, 0, 0]]
    result = real_eval.bootstrap_f1(counts, n_boot=500, seed=7)
    tp, fp, fn = np.sum(counts, axis=0)
    assert result["f1"] == pytest.approx(2 * tp / (2 * tp + fp + fn))
    low, high = result["ci95"]
    assert 0 <= low <= result["f1"] <= high <= 1
    assert real_eval.bootstrap_f1(counts, n_boot=500, seed=7) == result
    assert real_eval.bootstrap_f1([[0, 0, 0]], n_boot=100)["f1"] == 0
    with pytest.raises(ValueError, match="at least one scene"):
        real_eval.bootstrap_f1([], n_boot=100)


def test_paired_bootstrap_detects_consistent_gain_and_identity():
    reference = [[2, 1, 1]] * 30
    same = real_eval.paired_delta_f1(reference, reference, n_boot=300)
    assert same["delta_f1"] == 0 and same["ci95"] == [0, 0]
    better = real_eval.paired_delta_f1([[3, 0, 0]] * 30, reference, n_boot=300)
    assert better["delta_f1"] > 0 and better["ci95"][0] > 0
    with pytest.raises(ValueError, match="same scenes"):
        real_eval.paired_delta_f1([[1, 0, 0]], reference)


def test_compare_reports_aligns_by_scene_and_rejects_different_scenes():
    first = _report({"s1": [1, 0, 0], "s2": [0, 1, 1]})
    second = _report({"s2": [0, 1, 1], "s1": [1, 0, 0]})
    assert real_eval.compare_reports(first, second, n_boot=100)["delta_f1"] == 0
    with pytest.raises(ValueError, match="different scenes"):
        real_eval.compare_reports(first, _report({"s1": [1, 0, 0]}), n_boot=100)


# ---------------------------------------------------------------- reranking and background threshold


def _gallery():
    # Centroid of "a" is closest to the query, but "b" owns the single best-matching reference.
    a = eval_harness._normalize(np.array([[1.0, 0.2], [1.0, -0.2]]))
    b = eval_harness._normalize(np.array([[0.9, 1.0], [0.6, -1.0]]))
    return eval_harness.Gallery({"a": a, "b": b})


def test_rerank_promotes_best_single_reference_only_when_enabled():
    query = eval_harness._normalize(np.array([[0.9, 1.0]]))
    cfg = eval_harness.load_config(None)
    assert _gallery().rank(query, cfg)[0][0] == ["a", "b"]
    cfg |= {"rerank_top_k": 2, "rerank_weight": 1.0}
    assert _gallery().rank(query, cfg)[0][0] == ["b", "a"]
    cfg |= {"rerank_top_k": 1}
    assert _gallery().rank(query, cfg)[0][0] == ["a", "b"]


def test_background_threshold_drops_low_similarity_detections():
    boxes = np.array([[0, 0, 10, 10], [20, 0, 30, 10]], dtype=float)
    embeddings = eval_harness._normalize(np.array([[1.0, 0.0], [-1.0, 0.0]]))
    cfg = eval_harness.load_config(None)
    assert len(real_eval.predict(boxes, embeddings, _gallery(), cfg)) == 2
    kept = real_eval.predict(boxes, embeddings, _gallery(), cfg | {"background_threshold": 0.5})
    assert [list(p["bbox"]) for p in kept] == [[0, 0, 10, 10]]
    assert real_eval.predict(np.empty((0, 4)), None, _gallery(), cfg) == []


def test_joint_background_threshold_is_opt_in_and_uses_detection_confidence():
    boxes = np.array([[0, 0, 10, 10], [20, 0, 30, 10]], dtype=float)
    embeddings = np.array([[.8, .6], [.8, .6]])
    cfg = eval_harness.load_config(None) | {"background_threshold": .5}
    scores = [.4, .9]
    assert len(real_eval.predict(boxes, embeddings, _gallery(), cfg, detector_scores=scores)) == 2
    joint = cfg | {"joint_background_threshold": .5}
    kept = real_eval.predict(boxes, embeddings, _gallery(), joint, detector_scores=scores)
    assert [list(p["bbox"]) for p in kept] == [[20, 0, 30, 10]]
    assert real_eval.predict(boxes, embeddings, _gallery(), joint | {"background_threshold": 1},
                             detector_scores=scores) == []
    with pytest.raises(ValueError, match="detector scores"):
        real_eval.predict(boxes, embeddings, _gallery(), joint)


def test_latency_repeats_joint_pipeline_at_least_twenty_times(monkeypatch):
    calls = []
    boxes = np.array([[0, 0, 10, 10]], dtype=float)
    monkeypatch.setattr(real_eval, "_detect_for_real", lambda *_: (boxes, np.array([.8])))
    monkeypatch.setattr(eval_harness, "_embed_boxes", lambda *_: (np.array([[1., 0.]]), 0))
    predict = real_eval.predict

    def record(*args, **kwargs):
        calls.append(kwargs["detector_scores"].tolist())
        return predict(*args, **kwargs)

    monkeypatch.setattr(real_eval, "predict", record)
    cfg = eval_harness.load_config(None) | {"joint_background_threshold": .5}
    with pytest.raises(ValueError, match="20 runs"):
        real_eval.measure_latency(None, None, None, _gallery(), cfg, 19)
    result = real_eval.measure_latency(None, None, None, _gallery(), cfg, 20)
    assert calls == [[.8]] * 20
    assert result["runs"] == 20 and result["detections"] == 1
    assert 0 <= result["median_ms"] <= result["p90_ms"]


# ---------------------------------------------------------------- config validation


@pytest.mark.parametrize("override, message", [
    ({"unknown_key": 1}, "supported keys"),
    ({"detector_conf": 1.5}, "detector_conf"),
    ({"background_threshold": 2}, "background_threshold"),
    ({"rerank_top_k": -1}, "rerank_top_k"),
    ({"crop_pads": []}, "crop_pads"),
    ({"embedder_size": 0}, "embedder_size"),
    ({"detector_format": "xywh"}, "detector_format"),
    ({"embedder_letterbox": 1}, "embedder_letterbox"),
])
def test_config_validation_rejects_bad_values(tmp_path, override, message):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(override))
    with pytest.raises(ValueError, match=message):
        eval_harness.load_config(path)


def test_config_accepts_yaml_overrides(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("background_threshold: 0.45\nrerank_top_k: 5\nrerank_weight: 0.5\ncrop_pads: [0.0]\n")
    cfg = eval_harness.load_config(path)
    assert cfg["background_threshold"] == 0.45 and cfg["rerank_top_k"] == 5
    assert cfg["detector_conf"] == eval_harness.DEFAULT_CONFIG["detector_conf"]


# ---------------------------------------------------------------- manifest, sealing and unlock log


def _image(root: Path, rel: str, color: tuple[int, int, int]) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), color).save(path)
    return eval_harness.sha256_file(path)


@pytest.mark.parametrize("mode, foreground, expected", [
    ("RGB", (44, 112, 212), (44, 112, 212)),
    ("RGBA", (44, 112, 212, 128), (86, 120, 170)),
    ("LA", (44, 128), (86, 86, 86)),
    ("P", 0, (128, 128, 128)),
    ("PA", (0, 128), (64, 64, 64)),
])
def test_read_image_composites_alpha_over_shared_gray(tmp_path, monkeypatch, mode, foreground, expected):
    path = tmp_path / "input.png"
    image = Image.new(mode, (1, 1), foreground)
    if mode == "P":
        image.save(path, transparency=0)
    elif mode == "PA":  # Pillow's PNG encoder cannot store a PA image directly.
        Image.new("RGB", (1, 1)).save(path)
        monkeypatch.setattr(real_eval.Image, "open", lambda _: image)
    else:
        image.save(path)
    row = {"image_path": path.name, "image_sha256": eval_harness.sha256_file(path)}
    result = real_eval._read_image(tmp_path, row)
    assert result.mode == "RGB" and result.getpixel((0, 0)) == expected


def _scene(root, scene_id, session, color, skus=("a",)):
    rel = f"scenes/{session}/{scene_id}.png"
    return {
        "scene_id": scene_id, "session_id": session, "phone": "p1", "lighting": "day",
        "image_path": rel, "image_sha256": _image(root, rel, color),
        "items": [{"sku_id": sku, "bbox": [2, 2, 30, 30]} for sku in skus],
    }


def _write_set(root: Path, **overrides):
    refs = []
    for n, sku in enumerate([*SEEN, *UNSEEN]):
        for v, view in enumerate(real_eval.REF_VIEWS):
            rel = f"refs/{sku}/{view}.png"
            refs.append({"sku_id": sku, "view": view, "session_id": "ref", "image_path": rel,
                         "image_sha256": _image(root, rel, (n * 40, v * 40, 200))})
    scenes = {
        "real_dev": [_scene(root, "d1", "day1", (1, 1, 1)), _scene(root, "d2", "day1", (2, 2, 2), ("a", "x"))],
        "real_test": [_scene(root, "t1", "day2", (3, 3, 3), ("b",))],
    }
    kwargs = {"scenes": scenes, "refs": refs, "seen": SEEN, "unseen": UNSEEN,
                  "lookalike_groups": {"ab": ["a", "b"]}, "placeholder": True} | overrides
    return real_eval.write_manifest(root, root / "real_manifest.json", **kwargs)


def test_real_manifest_locks_splits_and_seals_real_test(tmp_path):
    manifest = _write_set(tmp_path)
    path = tmp_path / "real_manifest.json"
    assert real_eval.verify_real_integrity(path, tmp_path) == manifest
    with pytest.raises(ValueError, match="sealed"):
        real_eval.load_real_split(tmp_path, manifest, "real_test")
    assert len(real_eval.load_real_split(tmp_path, manifest, "real_test", unlock_test=True)) == 1
    split = tmp_path / manifest["splits"]["real_test"]["path"]
    split.write_text(split.read_text().replace('"b"', '"a"'))
    with pytest.raises(ValueError, match="SHA-256 mismatch for real_test"):
        real_eval.verify_real_integrity(path, tmp_path)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="SHA-256 mismatch for real_manifest.json"):
        real_eval.verify_real_integrity(path, tmp_path)


def test_real_manifest_checks_harness_digest(tmp_path, monkeypatch):
    _write_set(tmp_path)
    modified = tmp_path / "real_eval.py"
    modified.write_text("# modified\n")
    monkeypatch.setattr(real_eval, "__file__", str(modified))
    with pytest.raises(ValueError, match="SHA-256 mismatch for real_eval.py"):
        real_eval.verify_real_integrity(tmp_path / "real_manifest.json", tmp_path)


def test_sessions_must_not_cross_splits(tmp_path):
    leak = {"real_dev": [_scene(tmp_path, "d1", "day1", (1, 1, 1))],
            "real_test": [_scene(tmp_path, "t1", "day1", (3, 3, 3))]}
    with pytest.raises(ValueError, match="Session day1 appears in real_dev and real_test"):
        _write_set(tmp_path, scenes=leak)


def test_reference_photos_must_not_reuse_scene_images(tmp_path):
    scene = _scene(tmp_path, "d1", "day1", (1, 1, 1))
    _write_set(tmp_path)
    manifest = json.loads((tmp_path / "real_manifest.json").read_text())
    refs = real_eval.load_real_split(tmp_path, manifest, "ref_session")
    refs[0] |= {"image_path": scene["image_path"], "image_sha256": scene["image_sha256"]}
    with pytest.raises(ValueError, match="reused"):
        _write_set(tmp_path, refs=refs, scenes={
            "real_dev": [scene], "real_test": [_scene(tmp_path, "t1", "day2", (3, 3, 3))],
        })


def test_every_sku_needs_max_k_references(tmp_path):
    with pytest.raises(ValueError, match="at least 8 references"):
        _write_set(tmp_path, ks=(1, 8))


def test_k_shot_subsets_are_nested_and_seeded():
    refs = [{"sku_id": "a", "view": view, "image_sha256": str(n)} for n, view in enumerate(real_eval.REF_VIEWS)]
    subsets = real_eval.ref_subsets(refs, ["a"], [1, 2, 4], seed=3)
    assert subsets[1]["a"] == subsets[2]["a"][:1] == subsets[4]["a"][:1]
    assert sorted(subsets[4]["a"]) == [0, 1, 2, 3]
    assert real_eval.ref_subsets(refs, ["a"], [1, 2, 4], seed=3) == subsets


def test_session_split_keeps_days_whole_and_is_seeded():
    sessions = [f"day{n}" for n in range(10)]
    dev, test = split_sessions(sessions, 0.3, seed=1)
    assert len(dev) == 3 and len(test) == 7 and not set(dev) & set(test)
    assert split_sessions(list(reversed(sessions)), 0.3, seed=1) == (dev, test)


def test_unlock_log_is_hash_chained(tmp_path):
    log = tmp_path / "unlocks.jsonl"
    assert real_eval.log_unlock(log, {"reason": "final"}) == 1
    assert real_eval.log_unlock(log, {"reason": "again"}) == 2
    real_eval.verify_unlock_log(log)
    lines = log.read_text().splitlines()
    log.write_text(lines[1] + "\n")
    with pytest.raises(ValueError, match="chain broken at line 1"):
        real_eval.log_unlock(log, {"reason": "after tamper"})


def test_hide_unseen_moves_unseen_metrics_to_sidecar():
    report = {
        "real_dev_seen_f1": 0.5, "real_dev_unseen_f1": 0.2,
        "splits": {"real_dev": {"seen": {"tp": 1}, "unseen": {"tp": 2}, "all_incl_unseen": {"tp": 3},
                                "per_scene": [{"scene_id": "s", "seen": {}, "unseen": {}}]}},
        "few_shot": {"k1": {"seen_top1": 1.0, "unseen_top1": 0.0}},
    }
    kept, hidden = real_eval.strip_unseen(report)
    assert "unseen" not in json.dumps(kept)
    assert hidden["real_dev_unseen_f1"] == 0.2
    assert hidden["splits"]["real_dev"]["all_incl_unseen"] == {"tp": 3}
    assert hidden["few_shot"]["k1"] == {"unseen_top1": 0.0}


# ---------------------------------------------------------------- loop_controller real-mode record()


def _report(per_scene: dict[str, list[int]], **extra) -> dict:
    rows = [{"scene_id": sid, "session_id": "day1", "basket_size": 1,
             "seen": dict(zip(("tp", "fp", "fn"), counts))} for sid, counts in per_scene.items()]
    tp, fp, fn = np.sum(list(per_scene.values()), axis=0)
    f1 = float(2 * tp / (2 * tp + fp + fn))
    return {
        "mode": "real_photo", "placeholder": True, "real_manifest_sha256": "m" * 64,
        "harness_sha256": real_eval.harness_digests(), "detector_sha256": "d" * 64,
        "embedder_sha256": "e" * 64, "gallery_sha256": "f" * 64,
        "detector": {"git_commit": None}, "embedder": {"git_commit": None},
        "splits": {"real_dev": {"seen": {"end_to_end_f1": f1}, "per_scene": rows}},
        "real_dev_seen_f1": f1, "box_precision": 0.5, "box_recall": 0.5, "exact_count_rate": 0.5,
        "seen_top1": 0.5, "seen_top5": 0.5, "count_mae": 1.0, "latency_ms_median": 100.0,
    } | extra


def _record(tmp_path, ledger, name, per_scene, **extra):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(_report(per_scene, **extra)))
    ledger.seek(0)
    rows = loop_controller.read_real_rows(ledger)
    args = Namespace(mode="real", iteration=name, metrics=path, hypothesis=f"try {name}",
                     commit="HEAD", allow_placeholder=True)
    return loop_controller.record(ledger, rows, args, "m" * 64)


SCENES = [f"s{n:02d}" for n in range(40)]


def test_real_record_keeps_only_when_paired_ci_is_above_zero(tmp_path):
    ledger = (tmp_path / "results_real.tsv").open("w+", newline="")
    base = {sid: [2, 1, 1] for sid in SCENES}
    assert _record(tmp_path, ledger, "real_000", base)["decision"] == "baseline"
    tie = {sid: ([3, 0, 0] if n == 0 else [2, 1, 1]) for n, sid in enumerate(SCENES)}
    assert _record(tmp_path, ledger, "real_001", tie)["decision"] == "tie"
    worse = {sid: [1, 2, 2] for sid in SCENES}
    assert _record(tmp_path, ledger, "real_002", worse)["decision"] == "discard"
    better = {sid: [3, 0, 1] for sid in SCENES}
    status = _record(tmp_path, ledger, "real_003", better)
    assert status["decision"] == "keep" and status["paired_delta_f1"]["ci95"][0] > 0
    assert status["best_iteration"] == "real_003" and status["non_improving"] == 0
    # Paired against the new incumbent, the old baseline is now a discard.
    assert _record(tmp_path, ledger, "real_004", base)["decision"] == "discard"
    ledger.seek(0)
    rows = list(csv.DictReader(ledger, delimiter="\t"))
    assert [row["decision"] for row in rows] == ["baseline", "tie", "discard", "keep", "discard"]
    assert rows[1]["delta_f1"] and "unseen" not in "".join(rows[0])


def test_real_record_rejects_untrusted_reports(tmp_path):
    ledger = (tmp_path / "results_real.tsv").open("w+", newline="")
    scenes = {sid: [2, 1, 1] for sid in SCENES}
    with pytest.raises(ValueError, match="different harness"):
        _record(tmp_path, ledger, "r0", scenes, harness_sha256={"eval_harness.py": "0" * 64})
    with pytest.raises(ValueError, match="real_test"):
        _record(tmp_path, ledger, "r0", scenes, splits={"real_dev": {}, "real_test": {}})
    with pytest.raises(ValueError, match="do not reproduce"):
        _record(tmp_path, ledger, "r0", scenes, real_dev_seen_f1=0.9,
                splits={"real_dev": {"seen": {"end_to_end_f1": 0.9}, "per_scene": _report(scenes)["splits"]
                                     ["real_dev"]["per_scene"]}})
    path = tmp_path / "p.json"
    path.write_text(json.dumps(_report(scenes)))
    args = Namespace(mode="real", iteration="r0", metrics=path, hypothesis="h", commit="HEAD",
                     allow_placeholder=False)
    with pytest.raises(ValueError, match="PLACEHOLDER"):
        loop_controller.record(ledger, [], args, "m" * 64)


def test_real_status_counts_ties_and_discards_toward_plateau():
    rows = [{"iteration": "b", "decision": "baseline", "real_dev_seen_f1": "0.5"}] + [
        {"iteration": f"i{n}", "decision": d, "real_dev_seen_f1": "0.6"}
        for n, d in enumerate(["tie", "discard", "tie", "discard"])
    ]
    assert not loop_controller.real_status(rows)["stop"]
    status = loop_controller.real_status([*rows, {"iteration": "i9", "decision": "tie", "real_dev_seen_f1": "0.7"}])
    assert status["plateau_reached"] and status["best_f1"] == 0.5 and status["best_iteration"] == "b"
    assert loop_controller.decide({"ci95": [0.01, 0.2]}) == "keep"
    assert loop_controller.decide({"ci95": [0.0, 0.2]}) == "tie"
    assert loop_controller.decide({"ci95": [-0.2, -0.01]}) == "discard"


def test_benchmark_mode_record_is_unchanged(tmp_path):
    fields = {key: 0.5 for key in (*loop_controller.FRACTIONS, *loop_controller.NONNEGATIVE)}
    digests = {key: "a" * 64 for key in loop_controller.DIGESTS}
    ledger = (tmp_path / "results.tsv").open("w+", newline="")
    ledger.write("\t".join(loop_controller.FIELDS) + "\n")
    decisions = []
    for name, f1 in (("iter_000_v2_baseline", 0.5), ("iter_001", 0.6), ("iter_002", 0.6)):
        report = {**fields, **digests, "val_end_to_end_f1": f1,
                  "splits": {"val_dev": {"end_to_end_f1": f1}, "unseen_index_test": {}}}
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(report))
        ledger.seek(0)
        rows = loop_controller.read_rows(ledger)
        args = Namespace(iteration=name, metrics=path, hypothesis="h", commit="HEAD")
        decisions.append(loop_controller.record(ledger, rows, args, "a" * 64)["decision"])
    assert decisions == ["baseline", "keep", "discard"]
