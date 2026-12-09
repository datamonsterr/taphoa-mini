import json
import os
import subprocess
from pathlib import Path

import numpy as np
import pytest
import yaml
from PIL import Image

from ml.gate import edge_gate

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "apps/backend/crates/recognition/tests/fixtures"
CARD = FIXTURES / "edge-models.json"


def test_shared_model_card_schema():
    card = edge_gate.load_card(CARD)
    assert card["detector"]["id"] == "fixture-detector@1"
    assert card["embedder"]["output_dim"] == 1152
    assert edge_gate.load_card(ROOT / "infra/edge-infer/testdata/models.json")
    production = ROOT / "ml/edge/models.json"
    if production.exists():
        assert edge_gate.load_card(production)["hf_revision"]


@pytest.mark.parametrize(
    ("role", "field", "value"),
    [
        ("detector", "sha256", "not-a-digest"),
        ("detector", "output_layout", "raw_xywh"),
        ("detector", "conf", 1.1),
        ("detector", "max_detections", 65),
        ("embedder", "output_dim", 16001),
        ("embedder", "max_batch", 0),
        ("embedder", "max_batch", 65),
        ("embedder", "id", "fixture-detector@1"),
        ("embedder", "std", [1, 1, 0]),
        ("embedder", "letterbox_fill", [0, 256, 0]),
        ("embedder", "path", "../model.onnx"),
    ],
)
def test_invalid_card(tmp_path, role, field, value):
    card = json.loads(CARD.read_text())
    card[role][field] = value
    path = tmp_path / "models.json"
    path.write_text(json.dumps(card))
    with pytest.raises(ValueError, match=field):
        edge_gate.load_card(path)


def test_card_defaults(tmp_path):
    card = json.loads(CARD.read_text())
    for key in ("input_side", "conf", "nms_iou", "max_detections"):
        del card["detector"][key]
    path = tmp_path / "models.json"
    path.write_text(json.dumps(card))
    spec = edge_gate.load_card(path)["detector"]
    assert [spec[k] for k in ("input_side", "conf", "nms_iou", "max_detections")] == [640, 0.5, 0.3, 24]


@pytest.mark.parametrize("revision", ["main", "a" * 39 + "\n"])
def test_card_rejects_unpinned_revision(tmp_path, revision):
    path = tmp_path / "models.json"
    card = json.loads(CARD.read_text())
    path.write_text(json.dumps(dict(card, hf_revision=revision)))
    with pytest.raises(ValueError, match="hf_revision"):
        edge_gate.load_card(path)


def test_card_rejects_traversing_production_hf_path(tmp_path):
    path = tmp_path / "models.json"
    card = json.loads(CARD.read_text())
    card["extra"] = {"hf_paths": {"detector": "../model.onnx"}}
    path.write_text(json.dumps(card))
    with pytest.raises(ValueError, match=r"extra\.hf_paths\.detector"):
        edge_gate.load_card(path)


def test_download_pinned_models_and_verify_cached_bytes(tmp_path, monkeypatch):
    card = edge_gate.load_card(CARD)
    model_dir, cache = tmp_path / "models", tmp_path / "hf-cache"
    with pytest.raises(ValueError, match="hf_revision"):
        edge_gate.prepare_models(card, model_dir, cache, download=True)
    card["hf_revision"] = "a" * 40
    card["detector"]["hf_path"] = "experiments/r1/detector.onnx"
    card["extra"] = {
        "hf_repo": "example/production-models",
        "hf_paths": {"embedder": "edge/release/embedder.onnx"},
    }
    monkeypatch.setenv("HF_TOKEN", "test-token")
    calls = []

    def download(**kwargs):
        calls.append(kwargs)
        return FIXTURES / card[("detector" if len(calls) == 1 else "embedder")]["path"]

    monkeypatch.setattr(edge_gate, "hf_hub_download", download)
    downloaded = edge_gate.prepare_models(card, model_dir, cache, download=True)
    assert [call["filename"] for call in calls] == [
        "experiments/r1/detector.onnx", "edge/release/embedder.onnx"
    ]
    assert all(
        (call["repo_id"], call["revision"], call["token"], Path(call["cache_dir"]))
        == ("example/production-models", "a" * 40, "test-token", cache)
        for call in calls
    )
    assert downloaded["detector"].read_bytes() == (FIXTURES / "edge-detector.onnx").read_bytes()
    assert edge_gate.prepare_models(card, model_dir, cache, download=True) == downloaded
    assert len(calls) == 2
    downloaded["embedder"].unlink()
    downloaded["embedder"].write_bytes(b"wrong weights")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        edge_gate.prepare_models(card, model_dir, cache, download=True)


@pytest.fixture
def dataset(tmp_path):
    root = tmp_path / "dataset"
    detector = root / "detector"
    images = detector / "multiclass/images/test"
    labels = detector / "multiclass/labels/test"
    openset_images = detector / "images/openset_test"
    openset_labels = detector / "labels/openset_test"
    gallery = root / "embedder/a1_seen"
    for directory in (images, labels, openset_images, openset_labels, gallery):
        directory.mkdir(parents=True)
    scene = Image.new("RGB", (80, 40), "red")
    scene.paste("lime", (40, 0, 80, 40))
    scene.save(images / "checkout.png")
    (labels / "checkout.txt").write_text("0 .25 .5 .5 1\n1 .75 .5 .5 1\n")
    scene.save(openset_images / "checkout.png")
    (openset_labels / "checkout.txt").write_text("0 .25 .5 .5 1\n0 .75 .5 .5 1\n")
    (detector / "data_multiclass.yaml").write_text("names: {0: red, 1: green}\n")
    refs = []
    for sku, color in [("red", "red"), ("green", "lime")]:
        Image.new("RGB", (40, 40), color).save(gallery / f"{sku}.png")
        refs.append({"product_id": sku, "image": f"{sku}.png"})
    (gallery / "metadata.json").write_text(json.dumps({"references": refs}))
    return root


def test_cli_scores_fixture_and_writes_report(dataset, tmp_path):
    report = tmp_path / "results/edge.json"
    parity = tmp_path / "parity/parity.json"
    card_path = tmp_path / "models.json"
    card = json.loads(CARD.read_text())
    card["extra"] = {"crop_pad": 0}
    card_path.write_text(json.dumps(card))
    args = [
        "--card", str(card_path), "--model-dir", str(FIXTURES), "--local-models",
        "--dataset-dir", str(dataset), "--output-json", str(report),
        "--parity-output", str(parity),
    ]
    assert edge_gate.main(args) == 0
    data = json.loads(report.read_text())
    assert data["status"] == "PASS"
    assert data["metrics"]["end_to_end_f1"] == data["metrics"]["top1"] == data["metrics"]["top5"] == 1
    assert data["metrics"]["scenes"] == 1
    assert data["metrics"]["openset_precision"] == data["metrics"]["openset_scenes"] == 1
    assert 0 < data["metrics"]["basket_p95_ms"] < 1200
    assert data["runtime"]["threads"] == 4
    assert data["latency_workload"] == {"detector_passes": 1, "crops": 5, "samples": 20}
    assert data["model_bytes"] == sum(p.stat().st_size for p in FIXTURES.glob("edge-*.onnx"))
    refs = json.loads(parity.read_text())
    assert len(refs["crops"]) == 2
    with Image.open(parity.parent / refs["crops"][0]["image"]) as crop:
        assert crop.size == (40, 40)
    assert len(refs["scenes"][0]["boxes"]) == 2
    assert refs["card_sha256"] == data["card_sha256"]

    limits = yaml.safe_load(edge_gate.THRESHOLDS.read_text())
    limits["common"]["model_bytes"]["max"] = 1
    threshold_path = tmp_path / "thresholds.yaml"
    threshold_path.write_text(yaml.safe_dump(limits))
    assert edge_gate.main(args + ["--thresholds", str(threshold_path)]) == 1
    check = next(c for c in json.loads(report.read_text())["checks"] if c["metric"] == "model_bytes")
    assert not check["pass"]

    labels = dataset / "detector/labels/openset_test/checkout.txt"
    labels.write_text("0 .50 .50 .1 .1\n")
    assert edge_gate.main(args) == 1
    data = json.loads(report.read_text())
    assert data["metrics"]["openset_precision"] == 0
    assert [c["metric"] for c in data["checks"] if not c["pass"]] == ["openset_precision"]


def test_accuracy_gate_fails_wrong_top1_even_if_top5_contains_the_sku(dataset):
    labels = dataset / "detector/multiclass/labels/test/checkout.txt"
    labels.write_text("1 .25 .5 .5 1\n0 .75 .5 .5 1\n")
    card = edge_gate.load_card(CARD)
    det = edge_gate.EdgeModel(FIXTURES / card["detector"]["path"], card["detector"], detector=True)
    emb = edge_gate.EdgeModel(FIXTURES / card["embedder"]["path"], card["embedder"], detector=False)
    metrics, _, _ = edge_gate.evaluate_accuracy(
        det, emb, edge_gate._ci_gallery(dataset), edge_gate._ci_scenes(dataset)
    )
    assert metrics["end_to_end_f1"] == metrics["top1"] == 0
    assert metrics["top5"] == 1
    metrics.update(basket_p95_ms=1, model_bytes=1, openset_precision=1)
    checks = edge_gate._checks(edge_gate.THRESHOLDS, "ci", metrics)
    assert {c["metric"] for c in checks if not c["pass"]} == {"end_to_end_f1", "top1"}


def test_ci_and_internal_use_separate_accuracy_floors():
    metrics = {"end_to_end_f1": 0.80, "top1": 0.91, "top5": 0.97,
               "openset_precision": 1, "basket_p95_ms": 1200, "model_bytes": 600_000_000}
    ci = edge_gate._checks(edge_gate.THRESHOLDS, "ci", metrics)
    assert {c["metric"] for c in ci if not c["pass"]} == {"end_to_end_f1", "top1", "top5"}
    del metrics["openset_precision"]
    internal = edge_gate._checks(edge_gate.THRESHOLDS, "internal", metrics)
    assert all(c["pass"] for c in internal)


def test_internal_profile_scores_manifest_locked_val_dev(dataset, tmp_path, monkeypatch):
    harness = edge_gate.harness
    scene_path = dataset / "detector/multiclass/images/test/checkout.png"
    row = {"scene_id": "scene", "family_id": "val_dev",
           "image_path": str(scene_path.relative_to(dataset)), "image_sha256": edge_gate.sha256_file(scene_path),
           "items": [{"sku_id": "red", "bbox": [0, 0, 40, 40]},
                     {"sku_id": "green", "bbox": [40, 0, 80, 40]}]}
    splits = {}
    for split in harness.SPLITS:
        path = dataset / f"{split}.json"
        path.write_text(json.dumps([row] if split == "val_dev" else []))
        splits[split] = {"path": path.name, "sha256": edge_gate.sha256_file(path), "family_ids": [split],
                         "item_count_histogram": {"2": 1} if split == "val_dev" else {}}
    manifest = dataset / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "splits": splits, "seen_skus": ["red", "green"], "unseen_skus": ["blue"],
        "eval_harness_sha256": edge_gate.sha256_file(Path(harness.__file__)),
    }))
    manifest.with_suffix(".sha256").write_text(edge_gate.sha256_file(manifest))
    monkeypatch.setattr(harness, "MANIFEST", manifest)
    gallery = dataset / "embedder/a1_seen"
    (gallery / "references_index.json").write_text(json.dumps({"references": [
        {"sku_id": sku, "source": "reference", "cutout_path": f"{sku}.png", "raw_path": f"{sku}.png"}
        for sku in ("red", "green")
    ]}))
    report = tmp_path / "internal.json"
    args = [
        "--card", str(CARD), "--model-dir", str(FIXTURES), "--local-models",
        "--profile", "internal", "--benchmark-dir", str(dataset), "--gallery-dir", str(gallery),
        "--output-json", str(report),
    ]
    assert edge_gate.main(args) == 0
    assert json.loads(report.read_text())["metrics"]["end_to_end_f1"] == 1
    scene_path.write_bytes(b"substituted input")
    assert edge_gate.main(args) == 2
    assert "SHA-256 mismatch" in json.loads(report.read_text())["error"]


def test_latency_uses_one_detector_and_one_five_crop_batch_per_sample():
    class Runner:
        def __init__(self):
            self.calls = []

        def detect(self, scene):
            self.calls.append(("detect", scene.size))
            return []

        def embed(self, crops):
            self.calls.append(("embed", len(crops)))

    detector, embedder = Runner(), Runner()
    scene = Image.new("RGB", (80, 40))
    elapsed = edge_gate.basket_p95(detector, embedder, [(scene, [[0, 0, 40, 40]])])
    assert elapsed > 0
    assert detector.calls == [("detect", (80, 40))] * 23
    assert embedder.calls == [("embed", 5)] * 23


def test_detector_reverses_harness_letterbox_at_unrounded_scale(monkeypatch):
    detector = edge_gate.EdgeModel.__new__(edge_gate.EdgeModel)
    detector.spec = {
        "conf": 0.5, "output_layout": "xyxy_score", "max_detections": 4, "nms_iou": 0.3,
    }
    detector.side = 10
    detector.min_box_side = 0
    detector.fill = (114, 114, 114)
    detector.resize = Image.Resampling.BILINEAR
    detector.mean = np.zeros(3, dtype=np.float32)
    detector.std = np.ones(3, dtype=np.float32)
    rows = np.array([[[0, 4, 10, 6, 0.9]]], dtype=np.float32)
    monkeypatch.setattr(detector, "infer", lambda _: rows)

    image = Image.new("RGB", (4, 1), "white")
    tensor, _, _ = detector.preprocess(image)
    assert np.flatnonzero(tensor[0, :, 0] == 1).tolist() == [4, 5]
    np.testing.assert_allclose(detector.detect(image), [[0, 0, 4, 0.8]])
    detector.min_box_side = 1
    assert detector.detect(image).size == 0


@pytest.mark.parametrize("score", [-0.01, 1.01, float("nan")])
def test_detector_rejects_out_of_range_scores(score, monkeypatch):
    detector = edge_gate.EdgeModel.__new__(edge_gate.EdgeModel)
    detector.spec = {"conf": 0.5, "output_layout": "xyxy_score"}
    monkeypatch.setattr(detector, "preprocess", lambda _: (None, 1, (0, 0)))
    rows = np.array([[[0, 0, 8, 8, score]]], dtype=np.float32)
    monkeypatch.setattr(detector, "infer", lambda _: rows)
    with pytest.raises(ValueError, match=r"score.*\[0, 1\]"):
        detector.detect(Image.new("RGB", (8, 8)))


def workflow_step(workflow, job, step):
    steps = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"][job]["steps"]
    return next(entry["run"] for entry in steps if entry.get("name") == step)


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    [
        ("ml-accuracy-gate.yml", "edge", "Check production card and Hugging Face access"),
        ("edge-infer.yml", "deploy", "Build CPU image with pinned private models"),
    ],
)
def test_edge_jobs_fail_clearly_when_production_card_is_missing(tmp_path, workflow, job, step):
    result = subprocess.run(
        ["bash", "-e", "-c", workflow_step(workflow, job, step)],
        cwd=tmp_path,
        env=dict(os.environ, HF_TOKEN="", EVENT_NAME="pull_request",
                 GITHUB_OUTPUT=str(tmp_path / "output"), GITHUB_STEP_SUMMARY=str(tmp_path / "summary")),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert "ml/edge/models.json" in result.stdout


def test_edge_ci_exports_pinned_runtime_when_multiple_libraries_exist(tmp_path):
    capi = tmp_path / "onnxruntime" / "capi"
    capi.mkdir(parents=True)
    (capi.parent / "__init__.py").touch()
    expected = capi / "libonnxruntime.so.1.23.2"
    expected.touch()
    (capi / "libonnxruntime.so.1.24.0").touch()
    output = tmp_path / "env"
    result = subprocess.run(
        ["bash", "-e", "-c", workflow_step("ml-accuracy-gate.yml", "edge",
                                           "Export ONNX Runtime library for Rust")],
        cwd=tmp_path,
        env=dict(os.environ, GITHUB_ENV=str(output), RUNNER_TEMP=str(tmp_path)),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert f"ORT_DYLIB_PATH={expected}" in output.read_text().splitlines()
