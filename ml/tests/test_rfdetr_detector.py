import hashlib
import json

import numpy as np
import pytest
from PIL import Image


def samples(tmp_path):
    rows = []
    for index in range(10):
        path = tmp_path / f"{index}.png"
        Image.new("RGB", (32, 24), (index, 123, 234)).save(path)
        rows.append((path, [[3, 4, 15, 14]], "phase3"))
    return rows


def test_coco_layout_keeps_training_and_holdouts_disjoint(tmp_path):
    from ml.autoresearch.train_rfdetr_retail import split_pool, write_coco

    rows = samples(tmp_path)
    splits = split_pool(rows, seed=42)
    assert splits == split_pool(rows, seed=42)
    assert set(splits) == {"train", "valid", "test"}
    assert {key: len(value) for key, value in splits.items()} == {
        "train": 8,
        "valid": 1,
        "test": 1,
    }
    root = tmp_path / "coco"
    write_coco(root, splits, protected=set())

    digests = set()
    for split in splits:
        folder = root / split
        data = json.loads((folder / "_annotations.coco.json").read_text())
        assert data["categories"] == [{"id": 1, "name": "product"}]
        assert len(data["images"]) == len(data["annotations"]) == len(splits[split])
        for image, annotation in zip(data["images"], data["annotations"], strict=True):
            assert (image["width"], image["height"]) == (32, 24)
            assert annotation["image_id"] == image["id"]
            assert annotation["bbox"] == [3, 4, 12, 10]
            assert annotation["area"] == 120
            assert annotation["category_id"] == 1 and annotation["iscrowd"] == 0
            digest = hashlib.sha256(
                (folder / image["file_name"]).read_bytes()
            ).hexdigest()
            assert digest not in digests
            digests.add(digest)
    assert digests == {
        hashlib.sha256(path.read_bytes()).hexdigest() for path, *_ in rows
    }


def test_coco_conversion_retains_verified_w3_json_boxes(tmp_path):
    pytest.importorskip("transformers")
    from ml.autoresearch.train_detr_pretraining import load_bundle
    from ml.autoresearch.train_rfdetr_retail import split_pool, write_coco

    source = tmp_path / "phase3.json"
    manifest_sha = "a" * 64
    source.write_text(
        json.dumps(
            {
                "schema": 1,
                "stage": "b",
                "benchmark_manifest_sha256": manifest_sha,
                "records": [
                    {
                        "image": path.name,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "boxes": boxes,
                        "source": kind,
                    }
                    for path, boxes, kind in samples(tmp_path)
                ],
            }
        )
    )
    rows, _ = load_bundle(source, "b", manifest_sha)
    output = tmp_path / "coco"
    counts = write_coco(output, split_pool(rows, seed=42), protected=set())
    assert counts["train"] == {"images": 8, "annotations": 8}
    train = json.loads((output / "train/_annotations.coco.json").read_text())
    assert all(
        annotation["bbox"] == [3, 4, 12, 10] for annotation in train["annotations"]
    )


def test_coco_rejects_protected_or_duplicate_image_bytes_before_writing(tmp_path):
    from ml.autoresearch.train_rfdetr_retail import split_pool, write_coco

    rows = samples(tmp_path)
    splits = split_pool(rows, seed=7)
    root = tmp_path / "coco"
    digest = hashlib.sha256(splits["train"][0][0].read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="protected"):
        write_coco(root, splits, protected={digest})
    assert not root.exists()
    splits["test"][0][0].write_bytes(splits["train"][0][0].read_bytes())
    with pytest.raises(ValueError, match="Duplicate"):
        write_coco(root, splits, protected=set())
    assert not root.exists()


@pytest.fixture
def training_scope(tmp_path, monkeypatch):
    from ml.autoresearch import eval_harness as eh
    from ml.autoresearch.train_rfdetr_retail import split_pool, write_coco

    rows = samples(tmp_path)
    phase = "stage_b/0.20"
    splits = split_pool(rows, seed=7)
    write_coco(tmp_path / "datasets" / phase, splits, protected=set())
    inventory = tmp_path / "datasets/sku_scope.json"
    inventory.write_text(
        json.dumps(
            {
                "val_dev": ["seen"],
                "locked_test": ["seen"],
                "unseen_index_test": ["seen"],
            }
        )
    )
    protected = {
        name: [
            {
                "image_sha256": str(index) * 64,
                "items": [],
                "planned_skus": ["unseen"] if name == "unseen_index_test" else ["seen"],
            }
        ]
        for index, name in enumerate(("val_dev", "locked_test", "unseen_index_test"))
    }
    monkeypatch.setattr(eh, "verify_integrity", lambda **_: {"unseen_skus": ["unseen"]})
    monkeypatch.setattr(
        eh, "load_split", lambda _root, _manifest, name, **_: protected[name]
    )
    return phase, inventory, protected, splits["train"][0][0]


def test_training_scope_allows_shared_seen_skus(tmp_path, training_scope):
    from ml.autoresearch.train_rfdetr_retail import require_training_scope

    phase, *_ = training_scope
    require_training_scope(tmp_path, (phase,), tmp_path)


def test_training_scope_rejects_manifest_unseen_skus(tmp_path, training_scope):
    from ml.autoresearch.train_rfdetr_retail import require_training_scope

    phase, inventory, *_ = training_scope
    for key in ("unseen_index_test", "training_skus"):
        data = json.loads(inventory.read_text())
        inventory.write_text(json.dumps(data | {key: ["unseen"]}))
        with pytest.raises(ValueError, match="unseen"):
            require_training_scope(tmp_path, (phase,), tmp_path)
        inventory.write_text(json.dumps(data))


@pytest.mark.parametrize("split", ["val_dev", "locked_test", "unseen_index_test"])
def test_training_scope_rejects_protected_image_bytes(tmp_path, training_scope, split):
    from ml.autoresearch.train_rfdetr_retail import require_training_scope

    phase, _, protected, image = training_scope
    folder = tmp_path / "datasets" / phase / "train"
    # Replace image bytes while keeping its original digest in the COCO filename.
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    data = (tmp_path / "0.png").read_bytes() + b"protected"
    (folder / f"{digest}.png").write_bytes(data)
    protected[split][0]["image_sha256"] = hashlib.sha256(data).hexdigest()
    with pytest.raises(ValueError, match="protected"):
        require_training_scope(tmp_path, (phase,), tmp_path)


def test_onnx_contract_and_parity(tmp_path):
    torch = pytest.importorskip("torch")
    ort = pytest.importorskip("onnxruntime")
    pytest.importorskip("onnx")
    from ml.autoresearch.detr_data import letterbox
    from ml.autoresearch.eval_harness import DEFAULT_CONFIG, _detect
    from ml.autoresearch.rfdetr_detector_onnx import (
        RFDETRDetectorONNX,
        export_detector,
        verify_export,
    )

    class MockRFDETR(torch.nn.Module):
        def forward(self, images):
            rgb = images.mean(dim=(2, 3))
            # The discarded background logits and third query must never appear in top K.
            logits = torch.stack((rgb[:, 0], rgb[:, 1] + 2, rgb[:, 2] - 2), dim=1)
            boxes = images.new_tensor(
                [[[0.25, 0.5, 0.25, 0.5], [0.75, 0.5, 0.25, 0.5], [0.5, 0.5, 0.1, 0.1]]]
            )
            return {
                "pred_boxes": boxes,
                "pred_logits": torch.stack((logits, logits + 20), dim=-1),
            }

    size = 32
    image = Image.new("RGB", (32, 16), (102, 127, 153))
    pixels, *_ = letterbox(image, size)
    assert pixels.dtype == np.float32 and 0 <= pixels.min() <= pixels.max() <= 1
    wrapper = RFDETRDetectorONNX(MockRFDETR(), size=size, top_k=2)
    path = tmp_path / "detector.onnx"
    export_detector(wrapper, path)
    parity = verify_export(wrapper, path, [image], threads=1)
    assert parity["max_coordinate_error_px"] < 0.05
    assert parity["max_score_error"] < 1e-6

    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    (input_,) = session.get_inputs()
    (output,) = session.get_outputs()
    assert (input_.name, input_.shape, input_.type) == (
        "images",
        [1, 3, size, size],
        "tensor(float)",
    )
    assert (output.name, output.shape, output.type) == (
        "detections",
        [1, 2, 6],
        "tensor(float)",
    )
    (actual,) = session.run(None, {"images": pixels[None]})
    normalized = (pixels.mean(axis=(1, 2)) - [0.485, 0.456, 0.406]) / [
        0.229,
        0.224,
        0.225,
    ]
    scores = 1 / (1 + np.exp(-np.array([normalized[1] + 2, normalized[0]])))
    np.testing.assert_allclose(
        actual[0, :, :4], [[20, 8, 28, 24], [4, 8, 12, 24]], atol=1e-6
    )
    np.testing.assert_allclose(actual[0, :, 4], scores, atol=1e-6)
    np.testing.assert_array_equal(actual[0, :, 5], [0, 0])
    cfg = dict(
        DEFAULT_CONFIG, detector_size=size, detector_format="xyxy", min_box_side=1
    )
    boxes, _ = _detect(session, image, cfg)
    np.testing.assert_allclose(boxes, [[20, 0, 28, 16], [4, 0, 12, 16]], atol=1e-6)

    screened = RFDETRDetectorONNX(MockRFDETR(), size=size, top_k=2, score_floor=0.8)
    screened_path = tmp_path / "screened.onnx"
    export_detector(screened, screened_path)
    parity = verify_export(screened, screened_path, [image], threads=1)
    assert parity["max_coordinate_error_px"] < 0.05
    assert parity["score_floor"] == 0.8
    screened_session = ort.InferenceSession(
        str(screened_path), providers=["CPUExecutionProvider"]
    )
    (detections,) = screened_session.run(None, {"images": pixels[None]})
    np.testing.assert_allclose(detections[0, 0], actual[0, 0], atol=1e-6)
    np.testing.assert_array_equal(detections[0, 1], np.zeros(6))
