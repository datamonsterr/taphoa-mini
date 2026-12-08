"""Detector fusion contracts exercised with small input-dependent ONNX models."""

import json
import subprocess
import sys

import numpy as np
import pytest
from PIL import Image

from ml.autoresearch import eval_harness

onnx = pytest.importorskip("onnx")
ort = pytest.importorskip("onnxruntime")


def _model(path, size, rows, drift, *, layout="rows", input_shape=None, output_shape=None):
    values = np.asarray(rows, dtype=np.float32)
    delta = np.broadcast_to(np.asarray(drift, dtype=np.float32), values.shape)
    if layout == "channels":
        values, delta = values.T, delta.T
    if layout != "unbatched":
        values, delta = values[None], delta[None]
    helper = onnx.helper
    graph = helper.make_graph(
        [
            helper.make_node("GatherND", ["image", "pixel_index"], ["sample"], name="sample_pixel"),
            helper.make_node("Mul", ["sample", "delta"], ["adjusted"], name="adjust"),
            helper.make_node("Add", ["base", "adjusted"], ["predictions"], name="prediction"),
        ],
        "detector",
        [helper.make_tensor_value_info(
            "image", onnx.TensorProto.FLOAT, input_shape or [1, 3, size, size],
        )],
        [helper.make_tensor_value_info(
            "predictions", onnx.TensorProto.FLOAT, output_shape or values.shape,
        )],
        [onnx.numpy_helper.from_array(value, name) for name, value in (
            ("base", values), ("delta", delta), ("pixel_index", np.array([0, 0, 1, 2], np.int64)),
        )],
    )
    onnx.save_model(helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 17)]), path)


def _session(path):
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


@pytest.fixture
def sources(tmp_path):
    raw, corners = tmp_path / "raw:branch.onnx", tmp_path / "corners.onnx"
    _model(
        raw, 32, [[3, 3, 2, 2, .4], [5, 6, 4, 6, .9], [31, 29, 8, 8, .9]]
        + [[2, 2, 2, 2, .1]] * 9, [1, 0, 0, 0, .125], layout="channels",
    )
    _model(
        corners, 24, [[2, 12, 6, 16, .75, 3], [1, 2, 4, 6, .2, 5], [-2, 3, 12, 9, .95, 7]]
        + [[7, 7, 8, 9, .1, 6]] * 7, [1, 0, 1, 0, .125, 0],
    )
    return [f"{raw}:raw_xywh:32:.5:2", f"{corners}:xyxy:24:1.2:2"]


def _expected(raw_pixel, corner_pixel):
    factor = 32 / 24
    raw_score = (.9 + raw_pixel / 8) * .5
    return np.array([[
        [3 + raw_pixel, 3, 7 + raw_pixel, 9, raw_score, 0],
        [27 + raw_pixel, 25, 32, 32, raw_score, 0],
        [0, 4, (12 + corner_pixel) * factor, 12, (.95 + corner_pixel / 8) * 1.2, 7],
        [(2 + corner_pixel) * factor, 16, (6 + corner_pixel) * factor, 16 * factor,
         (.75 + corner_pixel / 8) * 1.2, 3],
    ]], dtype=np.float32)


def test_cli_cpu_parity_static_contract_and_harness(tmp_path, sources):
    output = tmp_path / "export" / "detector.onnx"
    result = subprocess.run([
        sys.executable, "-m", "ml.autoresearch.fuse_detectors_onnx", "--detectors", *sources,
        "--input-size", "32", "--output", str(output),
    ], capture_output=True, text=True, check=True)
    report_path = output.with_name("onnx_parity.json")
    assert str(report_path) in result.stdout
    report = json.loads(report_path.read_text())
    assert report["passed"] is True
    assert report["provider"] == "CPUExecutionProvider"
    assert report["output_shape"] == [1, 4, 6]
    assert 0 <= report["max_abs_box_error"] <= 1e-4
    assert 0 <= report["max_abs_score_error"] <= 1e-4

    graph = onnx.load(output)
    onnx.checker.check_model(graph)
    assert [(item.domain, item.version) for item in graph.opset_import] == [("", 17)]
    for index in range(2):
        prefix = f"d{index}_"
        assert any(node.name == prefix + "sample_pixel" for node in graph.graph.node)
        assert any(tensor.name == prefix + "base" for tensor in graph.graph.initializer)
    assert sum(node.op_type == "Resize" for node in graph.graph.node) == 1
    assert sum(node.op_type == "TopK" for node in graph.graph.node) == 2
    assert sum(node.op_type == "GatherND" and node.name.endswith("_selected") for node in graph.graph.node) == 2

    session = _session(output)
    image_input, = session.get_inputs()
    detections, = session.get_outputs()
    assert (image_input.name, image_input.shape, image_input.type) == ("images", [1, 3, 32, 32], "tensor(float)")
    assert (detections.name, detections.shape, detections.type) == ("detections", [1, 4, 6], "tensor(float)")

    y, x = np.mgrid[:32, :32]
    pixels = np.broadcast_to((2 * x + y).astype(np.float32) / 128, (1, 3, 32, 32)).copy()
    actual, = session.run(None, {"images": pixels})
    raw_pixel = (2 * 2 + 1) / 128
    half_pixel_x, half_pixel_y = (2.5 * 32 / 24 - .5), (1.5 * 32 / 24 - .5)
    corner_pixel = (2 * half_pixel_x + half_pixel_y) / 128
    assert actual.dtype == np.float32
    assert np.isfinite(actual).all()
    assert np.all((0 <= actual[..., :4]) & (actual[..., :4] <= 32))
    np.testing.assert_allclose(actual, _expected(raw_pixel, corner_pixel), atol=1e-5, rtol=0)

    image = Image.new("RGB", (32, 32), (64, 64, 64))
    config = dict(eval_harness.DEFAULT_CONFIG, detector_format="xyxy", detector_size=32, min_box_side=1)
    boxes, elapsed = eval_harness._detect(session, image, config)
    assert elapsed >= 0
    np.testing.assert_allclose(boxes, _expected(64 / 255, 64 / 255)[0, [2, 3, 0, 1], :4], atol=1e-5, rtol=0)


@pytest.mark.parametrize(("raw_layout", "corner_layout", "k"), [
    ("rows", "unbatched", 5),
    ("channels", "rows", 5),
    ("channels", "rows", 8),
])
def test_raw_topk_keeps_score_order_even_at_capacity_and_xyxy_preserves_order(tmp_path, raw_layout, corner_layout, k):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    raw, corners, output = (tmp_path / f"{name}.onnx" for name in ("raw", "corners", "fused"))
    scores = [.1, .8, .3, .8, .2]
    count = 6 if raw_layout == "rows" else 5
    _model(raw, 24, [[3 + i, 4, 2, 2, score] for i, score in enumerate((scores + [.15])[:count])],
           [0, 0, 0, 0, 0], layout=raw_layout)
    _model(corners, 24, [[1, 1, 2, 2, score, i + 1] for i, score in enumerate(scores)],
           [0, 0, 0, 0, 0, 0], layout=corner_layout)
    values = [f"{raw}:raw_xywh:24:1:{k}", f"{corners}:xyxy:24:1:{k}"]
    fusion.fuse_detectors(fusion.parse_model_specs(values), 24, output)
    actual, = _session(output).run(None, {"images": np.zeros((1, 3, 24, 24), np.float32)})
    order = [1, 3, 2, 4, 5 if count == 6 else 0]
    np.testing.assert_allclose(actual[0, :5, 0], np.array(order) + 2)
    np.testing.assert_allclose(actual[0, :5, 4], np.array((scores + [.15])[:count])[order])
    np.testing.assert_array_equal(actual[0, :, 5], [0] * 5 + [1, 2, 3, 4, 5])
    assert sum(node.op_type == "TopK" for node in onnx.load(output).graph.node) == 1


@pytest.mark.parametrize("requires_probe", [False, True])
def test_symbolic_output_axes_recover_static_count(tmp_path, sources, requires_probe):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    corners, output = tmp_path / "symbolic.onnx", tmp_path / "fused.onnx"
    _model(corners, 24, [[2, 3, 6, 7, .2, 8], [3, 4, 7, 8, .9, 9]],
           [0, 0, 0, 0, .1, 0], input_shape=["batch", 3, 24, 24], output_shape=["batch", "count", 6])
    model = onnx.load(corners)
    assert model.graph.output[0].type.tensor_type.shape.dim[1].dim_param == "count"
    if requires_probe:
        # The dynamic Slice end is always >= two for normalized images.
        graph = model.graph
        graph.node[-1].output[0] = "before_slice"
        graph.initializer.extend(onnx.numpy_helper.from_array(np.array(data, np.int64), name) for name, data in (
            ("start", [0]), ("axis", [1]), ("minimum", [2]),
        ))
        graph.node.extend([
            onnx.helper.make_node("Cast", ["sample"], ["sample_int"], to=onnx.TensorProto.INT64),
            onnx.helper.make_node("Add", ["sample_int", "minimum"], ["end"]),
            onnx.helper.make_node("Slice", ["before_slice", "start", "end", "axis"], ["predictions"]),
        ])
        onnx.save_model(model, corners)
        assert not isinstance(_session(corners).get_outputs()[0].shape[1], int)
    specs = fusion.parse_model_specs([sources[0], f"{corners}:xyxy:24:1:99"])
    # 24 / 23 rounds down to float32, so incorrect scales would lose a pixel.
    assert float(np.float32(24 / 23)) * 23 < 24
    fusion.fuse_detectors(specs, 23, output)
    session = _session(output)
    assert session.get_outputs()[0].shape == [1, 4, 6]
    actual, = session.run(None, {"images": np.zeros((1, 3, 23, 23), np.float32)})
    np.testing.assert_array_equal(actual[0, :, 5], [0, 0, 8, 9])


def test_parity_matches_cpu_resize_precision(tmp_path, sources):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    corners, output = tmp_path / "sensitive.onnx", tmp_path / "fused.onnx"
    _model(corners, 24, [[1, 2, 3, 4, 0, 6]], [0, 0, 0, 0, 65536, 0])
    specs = fusion.parse_model_specs([sources[0], f"{corners}:xyxy:24:1:1"])
    fusion.fuse_detectors(specs, 32, output)
    report = json.loads(output.with_name("onnx_parity.json").read_text())
    assert report["max_abs_score_error"] == 0


@pytest.mark.parametrize("bad", [
    "missing-fields", ":xyxy:24:1:1", "x:unsupported:24:1:1", "x:raw_xywh:0:1:1",
    "x:xyxy:24:0:1", "x:xyxy:24:-1:1", "x:xyxy:24:nan:1", "x:xyxy:24:inf:1",
    "x:xyxy:24:1e100:1", "x:xyxy:24:1e-100:1", "x:xyxy:24:1:0", "x:xyxy:24:1:1.5",
])
def test_rejects_invalid_specs(bad):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    with pytest.raises(ValueError, match="invalid detector spec"):
        fusion.parse_model_specs([bad, "y:xyxy:24:1:2"])


@pytest.mark.parametrize(("input_shape", "rows", "message"), [
    ([1, 3, 20, 20], [[1, 1, 3, 3, .5, 3]], "input.*24"),
    ([2, 3, 24, 24], [[1, 1, 3, 3, .5, 3]], "input.*24"),
    ([1, 1, 24, 24], [[1, 1, 3, 3, .5, 3]], "input.*24"),
    (None, [[1, 1, 3, 3, .5]], "xyxy.*shape"),
])
def test_rejects_incompatible_source(tmp_path, sources, input_shape, rows, message):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    model, output = tmp_path / "bad.onnx", tmp_path / "fused.onnx"
    _model(model, 24, rows, [0] * len(rows[0]), input_shape=input_shape)
    specs = fusion.parse_model_specs([sources[0], f"{model}:xyxy:24:1:5"])
    with pytest.raises(ValueError, match=message):
        fusion.fuse_detectors(specs, 32, output)
    assert not output.exists()


def test_rejects_too_few_and_invalid_input_size(tmp_path, sources):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    with pytest.raises(ValueError, match="at least two"):
        fusion.parse_model_specs(sources[:1])
    specs = fusion.parse_model_specs(sources)
    with pytest.raises(ValueError, match="input size"):
        fusion.fuse_detectors(specs, 0, tmp_path / "fused.onnx")


def test_failed_parity_preserves_existing_model_and_report(tmp_path, sources):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    output, invalid = tmp_path / "fused.onnx", tmp_path / "nonfinite.onnx"
    fusion.fuse_detectors(fusion.parse_model_specs(sources), 32, output)
    report = output.with_name("onnx_parity.json")
    previous = output.read_bytes(), report.read_bytes()
    _model(invalid, 24, [[-np.inf, 2, 3, 4, .5, 9]], [0, 0, 0, 0, 0, 0])
    specs = fusion.parse_model_specs([sources[0], f"{invalid}:xyxy:24:1:9"])
    with pytest.raises(ValueError, match="parity.*nonfinite"):
        fusion.fuse_detectors(specs, 32, output)
    assert (output.read_bytes(), report.read_bytes()) == previous


@pytest.mark.parametrize(("drift", "message"), [
    ([.001, 0, 0, 0, 0, 0], "box"),
    ([0, 0, 0, 0, .001, 0], "score"),
    ([0, 0, 0, 0, 0, 1], "classes"),
])
def test_parity_rejects_finite_fused_drift(tmp_path, sources, monkeypatch, drift, message):
    from ml.autoresearch import fuse_detectors_onnx as fusion

    check_model = onnx.checker.check_model

    def check_corrupted_model(path):
        model = onnx.load(path)
        model.graph.node[-1].output[0] = "before_drift"
        model.graph.initializer.append(onnx.numpy_helper.from_array(np.array(drift, np.float32), "drift"))
        model.graph.node.append(onnx.helper.make_node("Add", ["before_drift", "drift"], ["detections"]))
        onnx.save_model(model, path)
        check_model(path)

    monkeypatch.setattr(onnx.checker, "check_model", check_corrupted_model)
    output = tmp_path / "fused.onnx"
    with pytest.raises(ValueError, match=f"parity.*{message}"):
        fusion.fuse_detectors(fusion.parse_model_specs(sources), 32, output)
    assert not output.exists()
