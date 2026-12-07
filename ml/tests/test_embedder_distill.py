import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness


def test_bakeoff_cli_uses_train_gallery_and_scores_clutter(tmp_path, monkeypatch):
    from ml.autoresearch import embedder_bakeoff as bakeoff

    scene = Image.new("RGB", (120, 100), "blue")
    draw = ImageDraw.Draw(scene)
    boxes = [[10, 10, 28, 28], [56, 10, 74, 28], [10, 56, 28, 74]]
    for box, color in zip(boxes, ("red", "lime", "lime"), strict=True):
        draw.rectangle(box, fill=color)
    refs = []
    for sku, color, source in (("a", "red", "local_photo"), ("b", "lime", "procedural_fallback"),
                               ("hidden", "blue", "local_photo")):
        file = f"{sku}.png"
        Image.new("RGB", (16, 16), color).save(tmp_path / file)
        refs.append({"sku_id": sku, "source": source, "cutout_path": file, "raw_path": file})
    (tmp_path / "references_index.json").write_text(json.dumps({"references": refs}))
    row = {"items": [{"sku_id": sku, "bbox": box} for sku, box in zip(("a", "b", "b"), boxes)]}
    requested = []

    def load_split(_root, _manifest, split):
        requested.append(split)
        assert split == "photoreal_train"
        return [row]

    class Session:
        def get_inputs(self):
            return [SimpleNamespace(name="pixels", shape=[None, 3, 16, 16], type="tensor(float)")]

        def run(self, _output, inputs):
            pixels = inputs["pixels"][:, :, 8, 8]
            return [np.eye(3)[pixels.argmax(axis=1)]]

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        set_num_threads=lambda _: None, cuda=SimpleNamespace(empty_cache=lambda: None),
    ))
    monkeypatch.setattr(bakeoff, "train_manifest", lambda *_: {"seen_skus": ["b", "a"]})
    monkeypatch.setattr(eval_harness, "load_split", load_split)
    monkeypatch.setattr(eval_harness, "read_scene", lambda *_: scene)
    monkeypatch.setattr(bakeoff, "open_backbone", lambda *_: (Session(), Session()))
    monkeypatch.setattr(bakeoff, "BACKBONES", {"test": ("stub", 16)})
    monkeypatch.setattr(bakeoff, "CACHE", tmp_path)
    output = tmp_path / "bakeoff.json"
    assert bakeoff.main(["--gallery", str(tmp_path), "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert requested == ["photoreal_train"]
    result, = report["models"]
    assert result["overall"] == {"skus": 2, "crops": 3, "top1": 1.0, "top5": 1.0}
    assert result["photo_ref"]["skus"] == result["procedural_only"]["skus"] == 1
    assert result["photo_ref"]["crops"] == 1 and result["procedural_only"]["crops"] == 2
    assert result["clutter_crops"] > 0 and result["clutter_auroc"] == 1.0
    assert result["cpu_5crop_ms"] > 0


def test_imagenet_normalization_keeps_128_letterbox_fill():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.embedder_distill import ImageNetInput, crop_tensor

    image = Image.new("RGB", (8, 4), (255, 0, 32))
    pixels = crop_tensor(image, 8)[None]
    assert eval_harness.DEFAULT_CONFIG["embedder_mean"] == [0.5] * 3
    expected = (torch.tensor([128, 128, 128]) / 255 - torch.tensor([.485, .456, .406])) / torch.tensor([.229, .224, .225])
    actual = ImageNetInput(torch.nn.Identity())(pixels)
    torch.testing.assert_close(actual[0, :, 0, 0], expected)
    assert actual[0, 0, 3, 3] > actual[0, 1, 3, 3]


def test_relational_kl_matches_reference_and_null_axis_has_gradient():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.embedder_distill import GatedNullAxis, relational_kl

    student = torch.tensor([[1., 0.], [.6, .8], [0., 1.]], requires_grad=True)
    teacher = torch.tensor([[1., 0., 0.], [0., .8, .6], [0., 0., 1.]], requires_grad=True)
    mask = ~torch.eye(3, dtype=torch.bool)
    p = ((teacher.detach() @ teacher.detach().T)[mask].reshape(3, 2) / .08).softmax(dim=1)
    log_q = ((student @ student.T)[mask].reshape(3, 2) / .08).log_softmax(dim=1)
    loss = relational_kl(student, teacher, .08)
    torch.testing.assert_close(loss, (p * (p.log() - log_q)).sum() / 3)
    loss.backward()
    assert student.grad.abs().sum() > 0 and teacher.grad is None
    torch.testing.assert_close(relational_kl(teacher.detach(), teacher, .08), torch.zeros(()), atol=1e-6, rtol=0)

    head = GatedNullAxis(2)
    with torch.no_grad():
        head.gate.weight.copy_(torch.tensor([[10., 0.]]))
        head.gate.bias.zero_()
    result = head(torch.tensor([[1., 0.], [-1., 0.]]))
    torch.testing.assert_close(result.norm(dim=1), torch.ones(2))
    assert result[0, 0] > .999 and result[1, -1] > .999
    result[:, -1].sum().backward()
    assert head.gate.weight.grad.abs().sum() > 0


def test_onnx_export_parity_and_harness_dynamic_batch(tmp_path):
    torch = pytest.importorskip("torch")
    ort = pytest.importorskip("onnxruntime")
    onnx = pytest.importorskip("onnx")
    from ml.autoresearch.embedder_distill import (
        GatedNullAxis,
        ImageNetInput,
        crop_tensor,
        export_onnx,
    )

    backbone = torch.nn.Sequential(torch.nn.AdaptiveAvgPool2d(1), torch.nn.Flatten(1))
    model = torch.nn.Sequential(ImageNetInput(backbone), GatedNullAxis(3))
    images = [Image.new("RGB", (i, 8), (20, 45, i * 10)) for i in range(2, 9)]
    pixels = torch.stack([crop_tensor(image, 8) for image in images])
    path = tmp_path / "embedder.onnx"
    assert export_onnx(model, pixels, path) >= .9999
    assert onnx.load(path).opset_import[0].version == 17
    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    assert not isinstance(session.get_inputs()[0].shape[0], int)
    cfg = eval_harness.DEFAULT_CONFIG | {"embedder_size": 8, "embedder_batch": 3}
    vectors, _ = eval_harness._embed(session, images, cfg)
    np.testing.assert_allclose(vectors, model(pixels).detach().numpy(), atol=1e-5)


def test_onnx_export_rejects_nonfinite_parity_in_the_last_batch(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    ort = pytest.importorskip("onnxruntime")
    from ml.autoresearch.embedder_distill import export_onnx

    model = torch.nn.Sequential(torch.nn.AdaptiveAvgPool2d(1), torch.nn.Flatten(1))
    pixels = torch.ones(6, 3, 2, 2)

    class Session:
        def run(self, _output, inputs):
            batch = inputs["pixels"]
            return [np.full((len(batch), 3), 1 if len(batch) == 5 else np.nan, dtype=np.float32)]

    def fake_export(_model, _example, path, **_kwargs):
        Path(path).touch()

    monkeypatch.setattr(torch.onnx, "export", fake_export)
    monkeypatch.setattr(ort, "InferenceSession", lambda *_args, **_kwargs: Session())
    dest = tmp_path / "embedder.onnx"
    with pytest.raises(ValueError, match="parity"):
        export_onnx(model, pixels, dest)
    assert not dest.exists()
