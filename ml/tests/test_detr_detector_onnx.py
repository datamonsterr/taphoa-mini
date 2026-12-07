import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw

from ml.autoresearch import eval_harness


def test_letterbox_has_harness_geometry_fill_and_scaling():
    from ml.autoresearch.detr_data import letterbox, target_boxes

    image = Image.new("RGB", (70, 35), (22, 111, 194))
    cfg = dict(eval_harness.DEFAULT_CONFIG, detector_size=64, detector_format="xyxy")
    harness_input = {}

    def run(_, feeds):
        harness_input.update(feeds)
        return [np.zeros((1, 300, 6), np.float32)]

    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name="pixels", shape=[1, 3, 64, 64], type="tensor(float)")],
        run=run,
    )
    eval_harness._detect(session, image, cfg)
    pixels, scale, offset = letterbox(image, 64)
    assert pixels.dtype == np.float32 and pixels.flags.c_contiguous
    np.testing.assert_array_equal(pixels[None], harness_input["pixels"])
    np.testing.assert_array_equal(pixels[:, 0, 0], np.full(3, 114 / 255, np.float32))
    assert (scale, offset) == (64 / 70, (0, 16))
    np.testing.assert_allclose(target_boxes([[0, 0, 70, 35]], 64, scale, offset), [[.5, .5, 1, .5]])
    assert target_boxes([], 64, scale, offset).shape == (0, 4)


@pytest.fixture
def wrapped_detector():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.detr_detector_onnx import DetectorONNX

    class FakeDETR(torch.nn.Module):
        def __init__(self):
            super().__init__()
            boxes = torch.zeros((1, 300, 4))
            boxes[0, :2] = torch.tensor([[.5, .5, .5, .25], [.5, .5, .5, .25]])
            self.register_buffer("boxes", boxes)
            logits = torch.full((1, 300, 2), -12.)
            logits[0, 0, 1] = 5.
            logits[0, 1, 1] = 4.
            self.register_buffer("logits", logits)

        def forward(self, pixel_values):
            probe = pixel_values[:, :, 0, 0].mean(dim=1)[:, None, None]
            return SimpleNamespace(logits=self.logits + probe, pred_boxes=self.boxes)

    return DetectorONNX(FakeDETR(), 64).eval()


def test_wrapper_applies_imagenet_normalization_and_decodes_all_queries(wrapped_detector):
    import torch

    with torch.no_grad():
        rows = wrapped_detector(torch.full((1, 3, 64, 64), .5)).numpy()
    assert rows.shape == (1, 300, 6)
    np.testing.assert_array_equal(rows[0, 0, :4], [16, 24, 48, 40])
    np.testing.assert_array_equal(rows[0, :, 5], np.zeros(300))
    probe = np.mean((.5 - np.array([.485, .456, .406])) / [.229, .224, .225])
    assert rows[0, 0, 4] == pytest.approx(1 / (1 + np.exp(-5 - probe)))


def test_onnx_cpu_parity_and_locked_detector_compatibility(wrapped_detector, tmp_path):
    import torch

    onnx = pytest.importorskip("onnx")
    ort = pytest.importorskip("onnxruntime")
    from ml.autoresearch.detr_data import letterbox
    from ml.autoresearch.detr_detector_onnx import compare_queries, export_detector

    path = tmp_path / "detector.onnx"
    export_detector(wrapped_detector, path)
    assert onnx.load(path).opset_import[0].version >= 16
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
    info, = session.get_inputs()
    assert info.shape == [1, 3, 64, 64] and info.type == "tensor(float)"
    assert session.get_outputs()[0].shape == [1, 300, 6]
    image = Image.new("RGB", (64, 32), "white")
    pixels, *_ = letterbox(image, 64)
    with torch.no_grad():
        expected = wrapped_detector(torch.from_numpy(pixels[None])).numpy()
    actual, = session.run(None, {info.name: pixels[None]})
    np.testing.assert_allclose(actual, expected, atol=1e-6)
    actual[:, [0, 10]] = actual[:, [10, 0]]
    assert compare_queries(actual, expected)["max_coordinate_error_px"] < 1e-6
    actual[0, 10, 4] -= .01
    with pytest.raises(AssertionError):
        compare_queries(actual, expected)
    cfg = dict(eval_harness.DEFAULT_CONFIG, detector_format="xyxy", detector_nms_iou=.75,
               detector_conf=.25)
    boxes, elapsed = eval_harness._detect(session, image, cfg)
    np.testing.assert_array_equal(boxes, [[16, 8, 48, 24]])
    assert elapsed > 0


def test_stage_a_rejects_eval_images_unseen_brands_crops_and_unverified_rows(tmp_path, monkeypatch):
    from ml.autoresearch.detr_data import LeakageIndex, RetailScene

    root = tmp_path / "benchmark"
    refs = tmp_path / "refs"
    root.mkdir()
    refs.mkdir()
    splits = {}
    for n, split in enumerate(eval_harness.SPLITS):
        pixels = np.random.default_rng(n).integers(0, 256, (96, 96, 3), dtype=np.uint8)
        path = root / f"{split}.png"
        Image.fromarray(pixels).save(path)
        meta = root / f"{split}.json"
        # Test labels remain opaque to the protection index.
        meta.write_text(json.dumps([{
            "image_path": path.name, "image_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }]))
        splits[split] = {"path": meta.name, "sha256": hashlib.sha256(meta.read_bytes()).hexdigest()}
    manifest = {"splits": splits, "unseen_skus": ["withheld"]}
    monkeypatch.setattr(eval_harness, "verify_integrity", lambda *_: manifest)
    monkeypatch.setattr(eval_harness, "load_split", lambda *_a, **_k: pytest.fail("loaded evaluation labels"))

    unseen = Image.new("RGB", (64, 64), "white")
    draw = ImageDraw.Draw(unseen)
    draw.polygon([(2, 3), (60, 17), (20, 60)], fill="red")
    unseen.save(refs / "unseen.png")
    (refs / "references_index.json").write_text(json.dumps({"references": [
        {"sku_id": "withheld", "raw_path": "unseen.png"},
    ]}))
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"skus": [{"id": "withheld", "brand": "Kinh Đô (Mondelez)"}]}))
    index = LeakageIndex.from_benchmark(root, refs, catalog)

    def rejection(path, brands=("safe cereal",), complete=True, boxes=((0, 0, 32, 32),)):
        return index.rejection(RetailScene(path, boxes, brands, complete))

    for split in ("val_dev", "locked_test", "unseen_index_test"):
        assert rejection(root / f"{split}.png") == "exact match"
    enlarged = tmp_path / "enlarged.png"
    with Image.open(root / "locked_test.png") as original:
        original.resize((192, 192), Image.Resampling.BICUBIC).save(enlarged)
    assert rejection(enlarged) == "pHash match"
    collage = tmp_path / "collage.png"
    canvas = Image.new("RGB", (192, 192), "blue")
    canvas.paste(unseen, (32, 32))
    canvas.save(collage)
    assert rejection(collage, boxes=((32, 32, 96, 96),)) == "pHash match"

    fresh = tmp_path / "fresh.png"
    Image.fromarray(np.random.default_rng(99).integers(0, 256, (96, 96, 3), dtype=np.uint8)).save(fresh)
    assert rejection(fresh) is None
    assert rejection(fresh, ("KINH DO - sweet bread",)) == "withheld brand"
    assert rejection(fresh, ("a Mondelez biscuit",)) == "withheld brand"
    assert rejection(fresh, ("multi_item_scene",)) == "unverified brands"
    assert rejection(fresh, complete=False) == "unverified brands"
    assert rejection(fresh, ()) == "unverified brands"
    assert rejection(fresh, boxes=((0, 0, 128, 128),)) == "invalid boxes"

    (refs / "unseen.png").unlink()
    with pytest.raises(ValueError, match="Missing unseen reference"):
        LeakageIndex.from_benchmark(root, refs, catalog)
