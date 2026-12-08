"""Fuse static ONNX detectors into one CPU-verified xyxy detector."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import onnx
import onnxruntime as ort
from onnx import TensorProto, checker, compose, helper, numpy_helper

from ml.autoresearch.fuse_embedders_onnx import (
    OPSET, PARITY_REPORT, _constant, _import_branch, _positive_size, _resize_scale,
)

PARITY_ATOL = 1e-4


@dataclass(frozen=True)
class DetectorSpec:
    path: Path
    format: str
    size: int
    score_scale: float
    topk: int

    def __post_init__(self) -> None:
        if self.format not in ("raw_xywh", "xyxy"):
            raise ValueError("detector format must be raw_xywh or xyxy")
        _positive_size(self.size, "detector size")
        _positive_size(self.topk, "detector topk")
        with np.errstate(over="ignore", under="ignore"):
            scale = np.float32(self.score_scale)
        if not np.isfinite(scale) or scale <= 0:
            raise ValueError("score scale must be finite and positive in float32")


def parse_model_specs(values: list[str]) -> list[DetectorSpec]:
    specs = []
    for value in values:
        try:
            path, format_, size, scale, topk = value.rsplit(":", 4)
            if not path:
                raise ValueError("detector path is empty")
            specs.append(DetectorSpec(Path(path), format_, int(size), float(scale), int(topk)))
        except ValueError as exc:
            raise ValueError(f"invalid detector spec {value!r}: {exc}") from exc
    if len(specs) < 2:
        raise ValueError("at least two detector specs are required")
    return specs


def _float_shape(value: onnx.ValueInfoProto, label: str) -> tuple[int | None, ...]:
    tensor = value.type.tensor_type
    if tensor.elem_type != TensorProto.FLOAT or not tensor.HasField("shape"):
        raise ValueError(f"{label} must be a float32 tensor with shape metadata")
    return tuple(dim.dim_value if dim.HasField("dim_value") else None for dim in tensor.shape.dim)


def _reference_inputs(
    samples: list[np.ndarray], size: int, options: ort.SessionOptions,
) -> list[np.ndarray]:
    input_shape = samples[0].shape
    input_size = input_shape[-1]
    if input_size == size:
        return samples
    # Match the CPU kernel's float arithmetic before running the unmodified source model.
    scale = _resize_scale(input_size, size)
    scales = numpy_helper.from_array(np.array([1, 1, scale, scale], np.float32), "scales")
    resize = helper.make_node(
        "Resize", ["input", "", "scales"], ["resized"],
        mode="linear", coordinate_transformation_mode="half_pixel",
    )
    graph = helper.make_graph(
        [resize], "reference_resize",
        [helper.make_tensor_value_info("input", TensorProto.FLOAT, input_shape)],
        [helper.make_tensor_value_info("resized", TensorProto.FLOAT, [1, 3, size, size])],
        [scales],
    )
    model = helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", OPSET)])
    session = ort.InferenceSession(model.SerializeToString(), options, providers=["CPUExecutionProvider"])
    return [session.run(["resized"], {"input": sample})[0] for sample in samples]


def _source_reference(
    branch: onnx.GraphProto, spec: DetectorSpec, samples: list[np.ndarray], options: ort.SessionOptions,
) -> tuple[tuple[int, ...], bool, list[np.ndarray]]:
    if len(branch.input) != 1 or len(branch.output) != 1:
        raise ValueError("requires exactly one graph input and one graph output")
    pixels, = branch.input
    output, = branch.output
    input_shape = _float_shape(pixels, "input")
    if input_shape not in ((1, 3, spec.size, spec.size), (None, 3, spec.size, spec.size)) or any(
        tensor.name == pixels.name for tensor in branch.initializer
    ):
        raise ValueError(f"input must accept [1, 3, {spec.size}, {spec.size}]")
    declared = _float_shape(output, "output")
    session = ort.InferenceSession(str(spec.path), options, providers=["CPUExecutionProvider"])
    references = []
    shape = None
    for sample in _reference_inputs(samples, spec.size, options):
        values, = session.run([output.name], {pixels.name: sample})
        if len(values.shape) != len(declared) or any(
            dim is not None and dim != actual for dim, actual in zip(declared, values.shape)
        ):
            raise ValueError(f"{spec.format} output shape {values.shape} differs from metadata {declared}")
        if shape is not None and values.shape != shape:
            raise ValueError(f"{spec.format} output shape varies between parity samples")
        shape = values.shape
        references.append(_reference_rows(values, spec, samples[0].shape[-1]))
    return shape, any(dim is None for dim in declared), references


def _reference_rows(values: np.ndarray, spec: DetectorSpec, input_size: int) -> np.ndarray:
    raw = spec.format == "raw_xywh"
    if raw and values.ndim == 3 and values.shape[0] == 1 and 5 in values.shape[1:]:
        rows = values[0].T if values.shape[1] == 5 else values[0]
    elif not raw and values.ndim == 3 and values.shape[0] == 1 and values.shape[2] == 6:
        rows = values[0]
    elif not raw and values.ndim == 2 and values.shape[1] == 6:
        rows = values
    else:
        raise ValueError(f"invalid {spec.format} output shape {values.shape}")
    if not len(rows):
        raise ValueError(f"invalid {spec.format} output shape {values.shape}: no candidates")
    if values.dtype != np.float32 or not np.isfinite(rows).all():
        raise ValueError("parity failed: nonfinite or non-float32 source detections")

    scores = rows[:, 4] * np.float32(spec.score_scale)
    order = np.argsort(-scores, kind="stable")[:spec.topk] if raw or spec.topk < len(rows) else slice(None)
    boxes = rows[order, :4].copy()
    if raw:
        centers = boxes[:, :2].copy()
        half = boxes[:, 2:] / 2
        boxes[:, :2], boxes[:, 2:] = centers - half, centers + half
    boxes = np.clip(boxes * np.float32(input_size / spec.size), 0, input_size)
    classes = np.zeros(len(boxes), dtype=np.float32) if raw else rows[order, 5]
    return np.column_stack((boxes, scores[order], classes))[None]


def _append_branch(
    graph: onnx.GraphProto, branch: onnx.GraphProto, spec: DetectorSpec,
    index: int, input_size: int, shape: tuple[int, ...], symbolic: bool,
) -> str:
    # Source names use d{index}_ and adapter names use fusion_d{index}_.
    prefix = f"fusion_d{index}_"

    def constant(name, value, dtype=np.float32):
        return _constant(graph, prefix + name, value, dtype)

    def emit(op, inputs, name, **attrs):
        result = prefix + name
        graph.node.append(helper.make_node(op, inputs, [result], name=result, **attrs))
        return result

    pixels, = branch.input
    output, = branch.output
    if spec.size == input_size:
        graph.node.append(helper.make_node("Identity", ["images"], [pixels.name], name=prefix + "input"))
    else:
        scale = _resize_scale(input_size, spec.size)
        scales = constant("resize_scales", [1, 1, scale, scale])
        graph.node.append(helper.make_node(
            "Resize", ["images", "", scales], [pixels.name], name=prefix + "input",
            mode="linear", coordinate_transformation_mode="half_pixel",
        ))
    graph.node.extend(branch.node)
    graph.initializer.extend(branch.initializer)
    graph.value_info.extend(branch.value_info)

    raw = spec.format == "raw_xywh"
    rows = output.name
    if symbolic:
        rows = emit("Reshape", [rows, constant("source_shape", shape, np.int64)], "fixed_shape")
    if len(shape) == 2:
        rows = emit("Unsqueeze", [rows, constant("batch_axis", [0], np.int64)], "batched")
    if raw and shape[1] == 5:
        rows = emit("Transpose", [rows], "transposed", perm=[0, 2, 1])
        count = shape[2]
    else:
        count = shape[-2]

    def gather(name, columns):
        return emit("Gather", [rows, constant(f"{name}_columns", columns, np.int64)], name, axis=2)

    if raw:
        centers = gather("centers", [0, 1])
        sizes = gather("sizes", [2, 3])
        half = emit("Mul", [sizes, constant("half", .5)], "half_sizes")
        lo = emit("Sub", [centers, half], "min_corners")
        hi = emit("Add", [centers, half], "max_corners")
        boxes = emit("Concat", [lo, hi], "xyxy", axis=2)
        classes = constant("classes", np.zeros((1, count, 1), dtype=np.float32))
    else:
        boxes = gather("xyxy", [0, 1, 2, 3])
        classes = gather("classes", [5])

    boxes = emit("Mul", [boxes, constant("coord_scale", input_size / spec.size)], "scaled_boxes")
    boxes = emit("Clip", [boxes, constant("zero", 0), constant("side", input_size)], "boxes")
    scores = emit("Mul", [gather("confidence", [4]), constant("score_scale", spec.score_scale)], "scores")
    detections = emit("Concat", [boxes, scores, classes], "candidates", axis=2)
    if raw or spec.topk < count:
        indices = prefix + "top_indices"
        graph.node.append(helper.make_node(
            "TopK", [scores, constant("k", [min(spec.topk, count)], np.int64)],
            [prefix + "top_scores", indices], name=prefix + "topk", axis=1, largest=1, sorted=1,
        ))
        detections = emit("GatherND", [detections, indices], "selected", batch_dims=1)
    return detections


def _verify_parity(
    path: Path, samples: list[np.ndarray], expected: list[np.ndarray], options: ort.SessionOptions,
) -> dict:
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
    actual_output, = session.get_outputs()
    shape = list(expected[0].shape)
    if actual_output.name != "detections" or actual_output.type != "tensor(float)" or actual_output.shape != shape:
        raise ValueError(f"parity failed: expected float32 detections with axes {shape}, got {actual_output.shape}")
    box_errors, score_errors = [], []
    for pixels, reference in zip(samples, expected, strict=True):
        actual, = session.run(["detections"], {"images": pixels})
        if actual.shape != reference.shape or actual.dtype != np.float32:
            raise ValueError(f"parity failed: expected float32 detections with axes {shape}, got {actual.shape}")
        if not np.isfinite(actual).all() or not np.isfinite(reference).all():
            raise ValueError("parity failed: nonfinite detections")
        if not np.array_equal(actual[..., 5], reference[..., 5]):
            raise ValueError("parity failed: fused classes differ from source classes")
        boxes = actual[..., :4]
        if boxes.min() < 0 or boxes.max() > pixels.shape[-1]:
            raise ValueError("parity failed: boxes outside the fused input canvas")
        error = np.abs(actual[..., :5].astype(np.float64) - reference[..., :5])
        box_errors.append(float(error[..., :4].max()))
        score_errors.append(float(error[..., 4].max()))
    max_box_error, max_score_error = max(box_errors), max(score_errors)
    if max_box_error > PARITY_ATOL or max_score_error > PARITY_ATOL:
        raise ValueError(f"parity failed: box error {max_box_error:g}, score error {max_score_error:g}, limit {PARITY_ATOL:g}")
    return {
        "model": path.name, "provider": "CPUExecutionProvider", "output_shape": shape,
        "threshold": PARITY_ATOL, "samples": len(samples), "passed": True,
        "max_abs_box_error": max_box_error, "max_abs_score_error": max_score_error,
    }


def fuse_detectors(specs: list[DetectorSpec], input_size: int, output: Path) -> Path:
    """Write the fused model and its report only after independently verifying CPU parity."""
    _positive_size(input_size, "input size")
    if len(specs) < 2:
        raise ValueError("at least two detector specs are required")
    output = Path(output)
    report = output.with_name(PARITY_REPORT)
    if output.resolve() == report.resolve():
        raise ValueError(f"{PARITY_REPORT} is reserved for the parity report")
    if {output.resolve(), report.resolve()} & {spec.path.resolve() for spec in specs}:
        raise ValueError("output and parity report must differ from every source model")
    if report.is_dir():
        raise ValueError(f"parity report path is a directory: {report}")

    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    rng = np.random.default_rng(0)
    input_shape = [1, 3, input_size, input_size]
    samples = [rng.random(input_shape, dtype=np.float32) for _ in range(2)]
    graph = helper.make_graph([], "fused_detectors", [
        helper.make_tensor_value_info("images", TensorProto.FLOAT, input_shape),
    ], [])
    imports = {"": OPSET}
    ir_version = 8
    parts, references = [], []
    for index, spec in enumerate(specs):
        branch = onnx.load(spec.path)
        try:
            _import_branch(branch, imports)
            shape, symbolic, reference = _source_reference(branch.graph, spec, samples, options)
        except ValueError as exc:
            raise ValueError(f"{spec.path}: {exc}") from exc
        ir_version = max(ir_version, branch.ir_version)
        compose.add_prefix(branch, f"d{index}_", inplace=True)
        parts.append(_append_branch(graph, branch.graph, spec, index, input_size, shape, symbolic))
        references.append(reference)
    expected = [np.concatenate(batch, axis=1) for batch in zip(*references, strict=True)]
    graph.node.append(helper.make_node("Concat", parts, ["detections"], name="concat_detections", axis=1))
    graph.output.append(helper.make_tensor_value_info("detections", TensorProto.FLOAT, expected[0].shape))
    model = helper.make_model(
        graph, producer_name=__name__, ir_version=ir_version,
        opset_imports=[helper.make_opsetid(domain, version) for domain, version in imports.items()],
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / output.name
        onnx.save_model(model, staged)
        checker.check_model(str(staged))
        evidence = _verify_parity(staged, samples, expected, options)
        staged_report = staged.with_name(report.name)
        staged_report.write_text(json.dumps(evidence, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        staged.replace(output)
        staged_report.replace(report)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detectors", nargs="+", required=True, metavar="PATH:FORMAT:SIZE:SCORE_SCALE:TOPK")
    parser.add_argument("--input-size", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        output = fuse_detectors(parse_model_specs(args.detectors), args.input_size, args.output)
    except (OSError, ValueError, checker.ValidationError) as exc:
        parser.error(str(exc))
    print(output.with_name(PARITY_REPORT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
