import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from ml.autoresearch import eval_harness as eh, loop_controller


SCRIPT = Path(eh.__file__).with_name("interaction_sim.py")
BOX = [0, 0, 20, 20]


@pytest.fixture
def sim():
    from ml.autoresearch import interaction_sim

    return interaction_sim


def item(sku="a", bbox=BOX):
    return {"bbox": bbox, "sku_id": sku}


def prediction(*ranked, bbox=BOX):
    return {"bbox": bbox, "ranked_skus": list(ranked)}


def counts(**overrides):
    return dict(correct=0, top5_fix=0, wrong_out_of_top5=0, miss=0, false_positive=0) | overrides


@pytest.mark.parametrize(("items", "predictions", "taps", "categories"), [
    ([item()], [prediction("a")], 2, counts(correct=1)),
    ([item()], [prediction("b", "c", "d", "e", "a")], 3, counts(top5_fix=1)),
    ([item()], [prediction("b", "c", "d", "e", "f", "a")], 4, counts(wrong_out_of_top5=1)),
    ([item()], [prediction()], 4, counts(wrong_out_of_top5=1)),
    ([item()], [], 4, counts(miss=1)),
    ([], [prediction("a")], 3, counts(false_positive=1)),
    ([item()], [prediction("a"), prediction("a")], 3, counts(correct=1, false_positive=1)),
    ([item()], [prediction("b"), prediction("a")], 5, counts(wrong_out_of_top5=1, false_positive=1)),
    ([item()], [prediction("a", bbox=[0, 0, 10, 20])], 2, counts(correct=1)),
    ([item()], [prediction("a", bbox=[0, 0, 9, 20])], 5, counts(miss=1, false_positive=1)),
    ([], [], 2, counts()),
])
def test_scene_tap_costs(sim, items, predictions, taps, categories):
    assert sim.simulate_scene(items, predictions) == {"interactions": taps, **categories}


def test_summarize_uses_linear_percentiles_and_totals(sim):
    scenes = [
        sim.simulate_scene([item()], [prediction("a")]),
        sim.simulate_scene([item()], [prediction("b", "a")]),
        sim.simulate_scene([item()], []),
        sim.simulate_scene([], [prediction("a")] * 6),
    ]
    assert sim.summarize(iter(scenes)) == {
        "m3_median": 3.5, "m3_p90": pytest.approx(6.8), "m3_mean": 4.25, "m3_max": 8,
        "baskets": 4, "share_zero_fix": 0.25,
        **counts(correct=1, top5_fix=1, miss=1, false_positive=6),
    }


def test_jsonl_cli_round_trip(tmp_path):
    source = tmp_path / "predictions.jsonl"
    output = tmp_path / "m3.json"
    scenes = [
        {"scene_id": "one", "items": [item()], "predictions": [prediction("a")]},
        {"scene_id": "two", "items": [item()], "predictions": []},
    ]
    source.write_text("\n".join(map(json.dumps, scenes)) + "\n", encoding="utf-8")
    run = subprocess.run([sys.executable, str(SCRIPT), str(source), "--output", str(output)],
                         text=True, capture_output=True, check=True, cwd=tmp_path)
    assert json.loads(run.stdout) == json.loads(output.read_text(encoding="utf-8")) == {
        "m3_median": 3.0, "m3_p90": 3.8, "m3_mean": 3.0, "m3_max": 4,
        "baskets": 2, "share_zero_fix": 0.5, **counts(correct=1, miss=1),
    }


def test_models_mode_dumps_predictions_and_matches_harness_f1(sim, tmp_path, monkeypatch):
    root, manifest, config, gallery_root = (tmp_path / name for name in ("root", "manifest", "config", "gallery"))
    detector, embedder = tmp_path / "detector.onnx", tmp_path / "embedder.onnx"
    dump, output = tmp_path / "predictions.jsonl", tmp_path / "m3.json"
    cfg = eh.load_config(None) | {"background_threshold": 0.5, "cpu_threads": 2}
    rows = [
        {"scene_id": "items", "items": [item(), item("b", [20, 0, 40, 20])]},
        {"scene_id": "empty", "items": []},
    ]
    boxes = np.array([BOX, [20, 0, 40, 20], [40, 0, 60, 20]], dtype=float)
    embeddings = np.array([[1, 0], [0, 0], [0, 0.5]])
    image, empty = Image.new("RGB", (60, 20)), Image.new("RGB", (60, 20))
    refs = {"a": np.array([[1.0, 0.0]]), "b": np.array([[0.0, 1.0]])}
    benchmark = {"seen_skus": list(refs)}

    def verify(path, directory):
        assert (path, directory) == (manifest, root)
        return benchmark

    def split(directory, metadata, name):
        assert (directory, metadata, name) == (root, benchmark, "val_dev")
        return rows

    def load_cfg(path):
        assert path == config
        return cfg

    def session(path, sess_options, providers):
        assert (sess_options.intra_op_num_threads, sess_options.inter_op_num_threads) == (2, 1)
        assert providers == ["CPUExecutionProvider"]
        return Path(path)

    def enroll(model, path, skus, options):
        assert (model, path, skus, options) == (embedder, gallery_root, list(refs), cfg)
        return refs, "unused"

    def detect(model, scene, options):
        assert (model, options) == (detector, cfg)
        return (boxes if scene is image else boxes[:0]), 0.0

    def embed_boxes(model, scene, detected, options):
        assert model == embedder and scene is image and options == cfg
        if len(detected) == 5:  # Harness latency probe.
            return None, 0.0
        np.testing.assert_array_equal(detected, boxes)
        return embeddings, 0.0

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(SessionOptions=SimpleNamespace,
                                                                   InferenceSession=session))
    monkeypatch.setattr(eh, "verify_integrity", verify)
    monkeypatch.setattr(eh, "load_split", split)
    monkeypatch.setattr(eh, "load_config", load_cfg)
    monkeypatch.setattr(eh, "read_scene", lambda _root, row: image if row is rows[0] else empty)
    monkeypatch.setattr(eh, "_enroll", enroll)
    monkeypatch.setattr(eh, "_detect", detect)
    monkeypatch.setattr(eh, "_embed_boxes", embed_boxes)

    assert sim.main([
        "--models", "--detector", str(detector), "--embedder", str(embedder), "--gallery", str(gallery_root),
        "--benchmark-root", str(root), "--manifest", str(manifest), "--config", str(config),
        "--dump-predictions", str(dump), "--output", str(output),
    ]) == 0
    dumped = [json.loads(line) for line in dump.read_text(encoding="utf-8").splitlines()]
    assert dumped == [
        rows[0] | {"predictions": [prediction("a", "b"), prediction("b", "a", bbox=[40, 0, 60, 20])]},
        rows[1] | {"predictions": []},
    ]
    expected, _, _ = eh._evaluate_split(rows, root, detector, embedder, eh.Gallery(refs), cfg)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report.pop("val_end_to_end_f1") == expected["end_to_end_f1"] == 0.5
    assert report == sim.summarize(sim.simulate_scene(row["items"], row["predictions"]) for row in dumped)


@pytest.mark.parametrize("interaction_report", [
    None,
    {"m3_median": 3.0, "m3_p90": 4.8},
    {"m3_median": 3.0, "m3_p90": 4.8, "val_end_to_end_f1": 0.5},
    {"m3_median": 3.0, "m3_p90": 4.8, "val_end_to_end_f1": 0.6},
])
def test_record_interactions(tmp_path, monkeypatch, capsys, interaction_report):
    ledger, metrics, m3 = (tmp_path / name for name in ("results.tsv", "metrics.json", "m3.json"))
    digest = "a" * 64
    report = dict.fromkeys((*loop_controller.FRACTIONS, *loop_controller.NONNEGATIVE), 0.5)
    report.update(dict.fromkeys(loop_controller.DIGESTS, digest))
    report["splits"] = {"val_dev": {"end_to_end_f1": 0.5}, "unseen_index_test": {}}
    metrics.write_text(json.dumps(report), encoding="utf-8")
    header = "\t".join(loop_controller.FIELDS) + "\n"
    ledger.write_text(header, encoding="utf-8")
    args = ["loop_controller.py", "--results", str(ledger), "record", "--iteration", loop_controller.BASELINE,
            "--metrics", str(metrics), "--hypothesis", "test interactions"]
    if interaction_report is not None:
        m3.write_text(json.dumps(interaction_report), encoding="utf-8")
        args.extend(["--interactions", str(m3)])
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(loop_controller, "verify_locked", lambda *_args, **_kwargs: digest)

    if interaction_report and interaction_report.get("val_end_to_end_f1") == 0.6:
        assert loop_controller.main() == 2
        error = capsys.readouterr().err
        assert "val_end_to_end_f1" in error and "differs" in error
        assert ledger.read_text(encoding="utf-8") == header
    else:
        assert loop_controller.main() == 0
        assert "\tval_end_to_end_f1\tm3_median\tm3_p90\tbox_precision\t" in header
        with ledger.open(encoding="utf-8", newline="") as file:
            row, = loop_controller.read_rows(file)
        expected = ("", "") if interaction_report is None else ("3.0", "4.8")
        assert (row["m3_median"], row["m3_p90"]) == expected
