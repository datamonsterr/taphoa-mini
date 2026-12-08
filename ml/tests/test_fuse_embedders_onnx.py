"""CPU parity for small spatially sensitive ONNX embedders."""

import json
import subprocess
import sys

import numpy as np
import pytest
from PIL import Image

onnx = pytest.importorskip("onnx")
ort = pytest.importorskip("onnxruntime")


def _model(path, size, dimensions, *, batch="N", opset=17, external=False, symbolic_width=False):
    helper = onnx.helper
    rng = np.random.default_rng(size)
    matrix = rng.normal(size=(3 * size * size, dimensions)).astype(np.float32)
    nodes = [
        helper.make_node("Flatten", ["image"], ["flat"], name="flatten"),
        helper.make_node("MatMul", ["flat", "weights"], ["pooled"], name="projection"),
    ]
    graph = helper.make_graph(
        nodes, "embedder",
        [helper.make_tensor_value_info("image", onnx.TensorProto.FLOAT, [batch, 3, size, size])],
        [helper.make_tensor_value_info(
            "pooled", onnx.TensorProto.FLOAT, [batch, "exported_width" if symbolic_width else dimensions],
        )],
        [onnx.numpy_helper.from_array(matrix, name="weights")],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
    onnx.save_model(
        model, path, save_as_external_data=external,
        location=f"{path.name}.source-data", size_threshold=0,
    )
    return matrix


def _session(path):
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


def _reference_resize(pixels, target):
    source = pixels.shape[-1]
    scale = np.float32(target / source)
    if float(scale) * source < target:
        scale = np.nextafter(scale, np.float32(np.inf))
    result = np.empty((*pixels.shape[:2], target, target), dtype=np.float64)
    coords = np.clip((np.arange(target) + 0.5) / float(scale) - 0.5, 0, source - 1)
    for y, row in enumerate(coords):
        y0 = int(row)
        y1 = min(y0 + 1, source - 1)
        dy = row - y0
        for x, col in enumerate(coords):
            x0 = int(col)
            x1 = min(x0 + 1, source - 1)
            dx = col - x0
            result[:, :, y, x] = (
                (1 - dy) * ((1 - dx) * pixels[:, :, y0, x0] + dx * pixels[:, :, y0, x1])
                + dy * ((1 - dx) * pixels[:, :, y1, x0] + dx * pixels[:, :, y1, x1])
            )
    return result


@pytest.mark.parametrize(("input_size", "second_size", "symbolic_width"), [(16, 24, False), (24, 24, True), (7, 31, False)])
def test_fused_cpu_parity_and_dynamic_shapes(tmp_path, input_size, second_size, symbolic_width):
    from ml.autoresearch import fuse_embedders_onnx as fusion

    first, second, output = (tmp_path / f"{name}.onnx" for name in ("a", "b", "fused"))
    matrices = [_model(first, 16, 8), _model(second, second_size, 9, opset=16, symbolic_width=symbolic_width)]
    specs = fusion.parse_model_specs([f"{first}:16:2", f"{second}:{second_size}:5"])
    fusion.fuse_embedders(specs, input_size, output)

    model = onnx.load(output)
    assert {item.domain: item.version for item in model.opset_import}[""] == 17
    assert {"b0_flatten", "b1_flatten"} <= {node.name for node in model.graph.node}
    session = _session(output)
    inp, = session.get_inputs()
    out, = session.get_outputs()
    assert (inp.name, inp.type, inp.shape[1:]) == ("pixel_values", "tensor(float)", [3, input_size, input_size])
    assert (out.name, out.type, out.shape[1:]) == ("embedding", "tensor(float)", [17])
    assert isinstance(inp.shape[0], str)
    assert inp.shape[0] == out.shape[0]
    assert sum(node.op_type == "Resize" for node in model.graph.node) == sum(
        size != input_size for size in (16, second_size)
    )
    rng = np.random.default_rng(10)
    for batch in (1, 3):
        pixels = rng.uniform(-1, 1, (batch, 3, input_size, input_size)).astype(np.float32)
        branches = []
        for size, matrix, weight in zip((16, second_size), matrices, (2, 5), strict=True):
            resized = pixels if size == input_size else _reference_resize(pixels, size)
            raw = resized.reshape(batch, -1) @ matrix
            branches.append(np.sqrt(weight / 7) * raw / np.linalg.norm(raw, axis=1, keepdims=True))
        expected = np.concatenate(branches, axis=1)
        expected /= np.linalg.norm(expected, axis=1, keepdims=True)
        actual, = session.run(None, {"pixel_values": pixels})
        assert actual.shape == (batch, 17)
        norms = np.linalg.norm(actual, axis=1)
        np.testing.assert_allclose(norms, 1, atol=1e-5, rtol=0)
        assert np.all((actual * expected).sum(axis=1) / norms >= 0.99999)


@pytest.mark.parametrize("bad", ["missing", ":16:1", "b:0:1", "b:16.5:1", "b:16:0", "b:16:-1", "b:16:nan", "b:16:inf", "b:16:"])
def test_invalid_model_specs_raise_value_error(bad):
    from ml.autoresearch import fuse_embedders_onnx as fusion

    with pytest.raises(ValueError):
        fusion.parse_model_specs(["a:24:1", bad])


def test_requires_two_models_and_compatible_dynamic_batch(tmp_path):
    from ml.autoresearch import fuse_embedders_onnx as fusion

    with pytest.raises(ValueError):
        fusion.parse_model_specs(["a:16:1"])
    first, fixed = tmp_path / "dynamic.onnx", tmp_path / "fixed.onnx"
    _model(first, 16, 8)
    _model(fixed, 24, 9, batch=1)
    with pytest.raises(ValueError, match="batch"):
        fusion.fuse_embedders(fusion.parse_model_specs([f"{first}:16:1", f"{fixed}:24:1"]), 16, tmp_path / "fused.onnx")


def test_external_source_can_embed_or_use_one_output_sidecar(tmp_path):
    from ml.autoresearch import fuse_embedders_onnx as fusion

    first, second = tmp_path / "a.onnx", tmp_path / "b.onnx"
    _model(first, 16, 8, external=True)
    _model(second, 24, 9)
    specs = fusion.parse_model_specs([f"{first}:16:1e308", f"{second}:24:1e308"])
    embedded = tmp_path / "embedded.onnx"
    fusion.fuse_embedders(specs, 24, embedded)
    assert all(not tensor.external_data for tensor in onnx.load(embedded, load_external_data=False).graph.initializer)

    external = tmp_path / "external.onnx"
    fusion.fuse_embedders(specs, 24, external, external_data_threshold=1)
    graph = onnx.load(external, load_external_data=False).graph
    locations = {
        entry.value for tensor in graph.initializer for entry in tensor.external_data if entry.key == "location"
    }
    assert len(locations) == 1
    sidecar = tmp_path / locations.pop()
    assert sidecar.is_file()
    assert sidecar.name != "a.onnx.source-data"
    (tmp_path / "a.onnx.source-data").unlink()
    inputs = {"pixel_values": np.ones((3, 3, 24, 24), dtype=np.float32)}
    np.testing.assert_array_equal(_session(external).run(None, inputs), _session(embedded).run(None, inputs))


@pytest.mark.parametrize("report_is_source", [False, True])
def test_parity_report_path_collision_is_rejected_before_saving(tmp_path, report_is_source):
    first, second = tmp_path / "a.onnx", tmp_path / "b.onnx"
    report, output = tmp_path / "onnx_parity.json", tmp_path / "fused.onnx"
    if report_is_source:
        first = report
    else:
        output = report
    _model(first, 16, 8)
    _model(second, 24, 9)
    before = first.read_bytes()
    result = subprocess.run([
        sys.executable, "-m", "ml.autoresearch.fuse_embedders_onnx",
        "--models", f"{first}:16:1", f"{second}:24:1", "--input-size", "16", "--output", str(output),
    ], capture_output=True, text=True)
    assert result.returncode == 2
    assert "onnx_parity.json" in result.stderr
    assert not output.exists()
    assert first.read_bytes() == before


@pytest.mark.parametrize("use_images", [False, True])
def test_cli_verifies_both_batches_and_writes_report(tmp_path, use_images):
    first, second, output = (tmp_path / f"{name}.onnx" for name in ("a", "b", "fused"))
    _model(first, 16, 8)
    _model(second, 24, 9)
    args = [
        sys.executable, "-m", "ml.autoresearch.fuse_embedders_onnx",
        "--models", f"{first}:16:3", f"{second}:24:1", "--input-size", "16", "--output", str(output),
    ]
    if use_images:
        images = tmp_path / "images"
        images.mkdir()
        pixels = np.random.default_rng(42).integers(0, 256, (27, 32, 3), dtype=np.uint8)
        Image.fromarray(pixels).save(images / "crop.png")
        extra = tmp_path / "extra.png"
        Image.fromarray(pixels[::-1]).save(extra)
        args += ["--verify-images", str(images), str(extra)]
    subprocess.run(args, check=True, capture_output=True, text=True)
    report = json.loads((tmp_path / "onnx_parity.json").read_text())
    assert report["source"] == ("images" if use_images else "random")
    assert report["passed"] is True
    assert [batch["batch_size"] for batch in report["batches"]] == [1, 4]
    for batch in report["batches"]:
        assert len(batch["cosines"]) == batch["batch_size"]
        assert min(batch["cosines"]) >= 0.999
