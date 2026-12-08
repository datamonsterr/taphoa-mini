"""Fuse SigLIP2-style embedders behind one normalized NCHW float32 input.

Branches must accept dynamic batches and return one rank-2 float32 embedding.
External output data, when needed, lives in one sidecar next to the ONNX file.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np
import onnx
from onnx import TensorProto, checker, compose, defs, external_data_helper, helper, numpy_helper, shape_inference

OPSET = 17
EXTERNAL_DATA_THRESHOLD = 1_800_000_000
MAX_ONNX_BYTES = 2_147_483_647
FP16_MIN_ELEMENTS = 1024
FP16_MAX_ABS = 65000
WEIGHT_INPUTS = {"Conv": (1,), "ConvTranspose": (1,), "Gemm": (0, 1), "MatMul": (0, 1)}
EPSILON = 1e-12
MIN_COSINE = 0.999
PARITY_REPORT = "onnx_parity.json"
IMAGE_SUFFIXES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}


@dataclass(frozen=True)
class ModelSpec:
    path: Path
    size: int
    weight: float

    def __post_init__(self) -> None:
        _positive_size(self.size, "model size")
        if not math.isfinite(self.weight) or self.weight <= 0:
            raise ValueError("model weight must be finite and positive")


@dataclass
class _WeightCandidate:
    graph: onnx.GraphProto
    tensor: onnx.TensorProto
    consumers: list[tuple[onnx.NodeProto, int]] = field(default_factory=list)
    value_info: list[onnx.ValueInfoProto] = field(default_factory=list)
    exported: bool = False


def _positive_size(size: int, label: str) -> None:
    if type(size) is not int or not 0 < size < 2**63:
        raise ValueError(f"{label} must be a positive ONNX dimension")


def parse_model_specs(values: list[str]) -> list[ModelSpec]:
    """Parse at least two PATH:SIZE:WEIGHT arguments."""
    specs = []
    for value in values:
        try:
            path, size, weight = value.rsplit(":", 2)
            if not path:
                raise ValueError("model path is empty")
            specs.append(ModelSpec(Path(path), int(size), float(weight)))
        except ValueError as exc:
            raise ValueError(f"invalid model spec {value!r}: {exc}") from exc
    if len(specs) < 2:
        raise ValueError("at least two model specs are required")
    return specs


def _weight_scales(specs: list[ModelSpec]) -> list[float]:
    largest_root = math.sqrt(max(spec.weight for spec in specs))
    roots = [math.sqrt(spec.weight) / largest_root for spec in specs]
    norm = math.hypot(*roots)
    return [root / norm for root in roots]


def _report_path(specs: list[ModelSpec], output: Path) -> Path:
    report = output.with_name(PARITY_REPORT)
    resolved = report.resolve()
    if output.name == PARITY_REPORT or output.resolve() == resolved:
        raise ValueError(f"{PARITY_REPORT} is reserved for the parity report")
    if any(spec.path.resolve() == resolved for spec in specs):
        raise ValueError(f"parity report {report} would overwrite a source model")
    return report


def _resize_scale(source_size: int, target_size: int) -> np.float32:
    scale = np.float32(target_size / source_size)
    # Resize floors the scaled dimension. A rounded-down ratio can lose a pixel.
    if float(scale) * source_size < target_size:
        scale = np.nextafter(scale, np.float32(np.inf))
    return scale


def _tensor_shape(value: onnx.ValueInfoProto, rank: int, label: str):
    tensor = value.type.tensor_type
    if tensor.elem_type != TensorProto.FLOAT or not tensor.HasField("shape") or len(tensor.shape.dim) != rank:
        raise ValueError(f"{label} must be a rank-{rank} float32 tensor")
    dims = tensor.shape.dim
    if dims[0].HasField("dim_value"):
        raise ValueError(f"{label} must have a dynamic batch dimension")
    return dims


def _branch_dimensions(model: onnx.ModelProto, spec: ModelSpec) -> int:
    graph = model.graph
    if len(graph.input) != 1 or len(graph.output) != 1:
        raise ValueError("requires exactly one graph input and one graph output")
    if any(tensor.name == graph.input[0].name for tensor in graph.initializer):
        raise ValueError("the pixel input cannot also be an initializer")
    _, channels, height, width = _tensor_shape(graph.input[0], 4, "pixel input")
    if channels.dim_value != 3 or any(dim.HasField("dim_value") and dim.dim_value != spec.size for dim in (height, width)):
        raise ValueError(f"pixel input must accept NCHW RGB at size {spec.size}")
    _, dimension = _tensor_shape(graph.output[0], 2, "embedding output")
    if not dimension.HasField("dim_value"):
        try:
            if model.ByteSize() < EXTERNAL_DATA_THRESHOLD:
                inferred = shape_inference.infer_shapes(model, strict_mode=True, data_prop=True)
            else:
                with TemporaryDirectory() as temporary:
                    inferred_path = Path(temporary) / "inferred.onnx"
                    shape_inference.infer_shapes_path(spec.path, inferred_path, strict_mode=True, data_prop=True)
                    inferred = onnx.load(inferred_path, load_external_data=False)
        except (shape_inference.InferenceError, RuntimeError, ValueError) as exc:
            raise ValueError(f"could not infer embedding width: {exc}") from exc
        _, dimension = _tensor_shape(inferred.graph.output[0], 2, "inferred embedding output")
    if dimension.dim_value <= 0:
        raise ValueError("embedding width must be a fixed positive dimension after ONNX shape inference")
    return dimension.dim_value


def _check_graph_compatibility(graph: onnx.GraphProto, opset: int) -> None:
    if graph.sparse_initializer or graph.quantization_annotation:
        raise ValueError("sparse initializers and quantization annotations are unsupported")
    for node in graph.node:
        if not node.domain and opset != OPSET:
            try:
                original = defs.get_schema(node.op_type, opset).since_version
                fused = defs.get_schema(node.op_type, OPSET).since_version
            except defs.SchemaError as exc:
                raise ValueError(f"{node.op_type} is incompatible with main opset {OPSET}") from exc
            if original != fused:
                raise ValueError(f"{node.op_type} changes between main opsets {opset} and {OPSET}")
        for attribute in node.attribute:
            if attribute.HasField("g"):
                _check_graph_compatibility(attribute.g, opset)
            if attribute.graphs or attribute.HasField("sparse_tensor") or attribute.sparse_tensors:
                raise ValueError("graph-list and sparse-tensor attributes are unsupported")


def _import_branch(model: onnx.ModelProto, imports: dict[str, int]) -> None:
    if model.functions or model.training_info:
        raise ValueError("local functions and training graphs are unsupported")
    domains = {item.domain: item.version for item in model.opset_import}
    if "" not in domains or "ai.onnx" in domains or domains[""] <= 0:
        raise ValueError("expected a standard ONNX main opset import")
    _check_graph_compatibility(model.graph, domains.pop(""))
    for domain, version in domains.items():
        if imports.setdefault(domain, version) != version:
            raise ValueError(f"conflicting opset versions for domain {domain!r}")


def _store_fp16_weights(graph: onnx.GraphProto) -> set[str]:
    names: set[str] = set()
    initializer_names: set[str] = set()
    candidates: list[_WeightCandidate] = []

    def collect(scope: onnx.GraphProto, inherited: dict[str, _WeightCandidate]) -> None:
        inputs = {value.name for value in scope.input}
        initializers = {tensor.name for tensor in scope.initializer}
        local = inputs | initializers | {name for node in scope.node for name in node.output}
        names.update(local)
        initializer_names.update(initializers)
        visible = {name: use for name, use in inherited.items() if name not in local}
        for tensor in scope.initializer:
            if (tensor.name not in inputs and tensor.data_type == TensorProto.FLOAT
                    and len(tensor.dims) >= 2 and math.prod(tensor.dims) >= FP16_MIN_ELEMENTS):
                use = _WeightCandidate(scope, tensor)
                visible[tensor.name] = use
                candidates.append(use)
        for value in scope.output:
            names.add(value.name)
            if value.name in visible:
                visible[value.name].exported = True
        for value in scope.value_info:
            names.add(value.name)
            if value.name in visible:
                visible[value.name].value_info.append(value)
        for node in scope.node:
            for index, name in enumerate(node.input):
                names.add(name)
                if name in visible:
                    visible[name].consumers.append((node, index))
            for attribute in node.attribute:
                if attribute.HasField("g"):
                    collect(attribute.g, visible)

    collect(graph, {})
    for candidate in candidates:
        if candidate.exported or not any(
            not node.domain and index in WEIGHT_INPUTS.get(node.op_type, ())
            for node, index in candidate.consumers
        ):
            continue
        tensor = candidate.tensor
        values = numpy_helper.to_array(tensor)
        if not (-FP16_MAX_ABS <= values.min() and values.max() <= FP16_MAX_ABS):
            continue
        cast_output = f"{tensor.name}_fp32"
        while cast_output in names:
            cast_output += "_"
        names.add(cast_output)
        tensor.raw_data = numpy_helper.from_array(values.astype(np.float16)).raw_data
        tensor.ClearField("float_data")
        tensor.data_type = TensorProto.FLOAT16
        for value in candidate.value_info:
            value.type.tensor_type.elem_type = TensorProto.FLOAT16
        for node, index in candidate.consumers:
            node.input[index] = cast_output
        candidate.graph.node.insert(0, helper.make_node("Cast", [tensor.name], [cast_output], to=TensorProto.FLOAT))
    return initializer_names


def _constant(graph: onnx.GraphProto, name: str, value, dtype=np.float32) -> str:
    graph.initializer.append(numpy_helper.from_array(np.asarray(value, dtype=dtype), name))
    return name


def _normalize(graph: onnx.GraphProto, value: str, output: str) -> None:
    square, squared_norm, norm, denominator = (
        f"{output}_{suffix}" for suffix in ("square", "squared_norm", "norm", "denominator")
    )
    graph.node.extend([
        helper.make_node("Mul", [value, value], [square]),
        helper.make_node("ReduceSum", [square, "fusion_axes"], [squared_norm], keepdims=1),
        helper.make_node("Sqrt", [squared_norm], [norm]),
        helper.make_node("Max", [norm, "fusion_epsilon"], [denominator]),
        helper.make_node("Div", [value, denominator], [output]),
    ])


def _append_branch(
    graph: onnx.GraphProto, branch: onnx.GraphProto, index: int, input_size: int, size: int, weight_scale: float,
) -> str:
    pixels, = branch.input
    embedding, = branch.output
    if size == input_size:
        adapter = helper.make_node("Identity", ["pixel_values"], [pixels.name])
    else:
        scale = _resize_scale(input_size, size)
        scales = _constant(graph, f"fusion_scales_{index}", [1, 1, scale, scale])
        adapter = helper.make_node(
            "Resize", ["pixel_values", "", scales], [pixels.name],
            mode="linear", coordinate_transformation_mode="half_pixel",
        )
    graph.node.append(adapter)
    graph.node.extend(branch.node)
    graph.initializer.extend(branch.initializer)
    graph.value_info.extend(branch.value_info)
    normalized, weighted = f"fusion_normalized_{index}", f"fusion_weighted_{index}"
    _normalize(graph, embedding.name, normalized)
    weight = _constant(graph, f"fusion_weight_{index}", weight_scale)
    graph.node.append(helper.make_node("Mul", [normalized, weight], [weighted]))
    return weighted


def _save_model(model: onnx.ModelProto, output: Path, external_data_threshold: int | None) -> None:
    size = model.ByteSize()
    if external_data_threshold is None and size > MAX_ONNX_BYTES:
        raise ValueError("fused model exceeds the single-file ONNX limit after FP16 weight storage")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / output.name
        if external_data_threshold is not None and size >= external_data_threshold:
            # Publish a new sidecar before replacing the protobuf that refers to it.
            location = f"{output.name}.{uuid4().hex}.data"
            first_weight = next(tensor for tensor in model.graph.initializer if tensor.name == "fusion_weight_0")
            external_data_helper.set_external_data(first_weight, location)
            onnx.save_model(
                model, staged, save_as_external_data=True, all_tensors_to_one_file=True,
                location=location, size_threshold=1024, convert_attribute=True,
            )
            checker.check_model(str(staged))
            sidecar = staged.with_name(location)
            sidecar.replace(output.with_name(location))
            try:
                staged.replace(output)
            except OSError:
                output.with_name(location).unlink(missing_ok=True)
                raise
            return
        else:
            onnx.save_model(model, staged)
            checker.check_model(str(staged))
        staged.replace(output)


def fuse_embedders(
    specs: list[ModelSpec], input_size: int, output: Path, *,
    external_data_threshold: int = EXTERNAL_DATA_THRESHOLD,
    fp16_weights: bool = False,
) -> Path:
    """Write an opset-17 ensemble, embedding all data when fp16_weights is set."""
    _positive_size(input_size, "input size")
    if len(specs) < 2:
        raise ValueError("at least two model specs are required")
    output = Path(output)
    _report_path(specs, output)
    imports = {"": OPSET}
    model = helper.make_model(helper.make_graph([], "fused_embedders", [], []), producer_name=__name__)
    model.ir_version = 8
    graph = model.graph
    graph.input.append(helper.make_tensor_value_info(
        "pixel_values", TensorProto.FLOAT, ["batch", 3, input_size, input_size],
    ))
    _constant(graph, "fusion_axes", [-1], np.int64)
    _constant(graph, "fusion_epsilon", EPSILON)
    parts, width = [], 0
    for index, (spec, weight_scale) in enumerate(zip(specs, _weight_scales(specs), strict=True)):
        if output.resolve() == spec.path.resolve():
            raise ValueError("output must differ from every source model")
        branch = onnx.load(spec.path, load_external_data=True)
        try:
            _import_branch(branch, imports)
            width += _branch_dimensions(branch, spec)
        except ValueError as exc:
            raise ValueError(f"{spec.path}: {exc}") from exc
        model.ir_version = max(model.ir_version, branch.ir_version)
        prefix = f"b{index}_"
        initializer_names = _store_fp16_weights(branch.graph) if fp16_weights else ()
        # Prefix captured initializers even when compose visits their subgraphs first.
        compose.add_prefix_graph(
            branch.graph, prefix, inplace=True, name_map={name: prefix + name for name in initializer_names},
        )
        parts.append(_append_branch(graph, branch.graph, index, input_size, spec.size, weight_scale))
        del branch
    graph.node.append(helper.make_node("Concat", parts, ["fusion_concat"], axis=-1))
    _normalize(graph, "fusion_concat", "embedding")
    graph.output.append(helper.make_tensor_value_info("embedding", TensorProto.FLOAT, ["batch", width]))
    del model.opset_import[:]
    model.opset_import.extend(helper.make_opsetid(domain, version) for domain, version in imports.items())
    _save_model(model, output, None if fp16_weights else external_data_threshold)
    return output


def _resize_reference(pixels: np.ndarray, size: int) -> np.ndarray:
    """Separable bilinear sampling at half-pixel centers with clamped borders."""
    source = pixels.shape[-1]
    if source == size:
        return pixels
    scale = _resize_scale(source, size)
    coordinate = (np.arange(size, dtype=np.float64) + 0.5) / float(scale) - 0.5
    lower = np.floor(coordinate).astype(np.intp)
    fraction = (coordinate - lower).astype(np.float32)
    upper = (lower + 1).clip(0, source - 1)
    lower = lower.clip(0, source - 1)
    rows = pixels[:, :, lower, :] * (1 - fraction[:, None]) + pixels[:, :, upper, :] * fraction[:, None]
    return rows[:, :, :, lower] * (1 - fraction) + rows[:, :, :, upper] * fraction


def _image_batches(paths: list[Path], size: int):
    from PIL import Image

    from ml.autoresearch.eval_harness import _resize_canvas

    files = []
    for path in paths:
        path = Path(path)
        if path.is_dir():
            files.extend(sorted(item for item in path.rglob("*") if item.is_file() and item.suffix.lower() in IMAGE_SUFFIXES))
        elif path.is_file():
            files.append(path)
        else:
            raise ValueError(f"verification image path does not exist: {path}")
    if not files:
        raise ValueError("no verification images found")
    for start in range(0, len(files), 4):
        pixels = []
        for path in files[start:start + 4]:
            with Image.open(path) as image:
                crop, _, _ = _resize_canvas(image.convert("RGB"), size, size, (128, 128, 128), Image.Resampling.BICUBIC)
                pixels.append(((np.asarray(crop, dtype=np.float32) / 255 - 0.5) / 0.5).transpose(2, 0, 1))
        if start == 0:
            yield np.ascontiguousarray(np.stack(pixels[:1]))
        yield np.ascontiguousarray(np.stack(pixels + [pixels[-1]] * (4 - len(pixels))))


def _unit_rows(values: np.ndarray) -> np.ndarray:
    return values / np.maximum(np.linalg.norm(values, axis=1, keepdims=True), EPSILON)


def verify_parity(
    specs: list[ModelSpec], input_size: int, output: Path, images: list[Path] | None = None,
) -> Path:
    """Compare CPU ONNX Runtime outputs and save per-row cosine similarities."""
    import onnxruntime as ort

    report = _report_path(specs, Path(output))
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    paths = [output, *(spec.path for spec in specs)]
    fused, *branches = [
        ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"]) for path in paths
    ]
    source_names = [branch.get_inputs()[0].name for branch in branches]
    weights = np.sqrt(np.array([spec.weight for spec in specs], dtype=np.float64))
    weights /= weights.max()
    scales = weights / np.linalg.norm(weights)
    rng = np.random.default_rng(0)
    batches = _image_batches(images, input_size) if images is not None else (
        rng.uniform(-1, 1, (batch, 3, input_size, input_size)).astype(np.float32) for batch in (1, 4)
    )
    results = []
    for pixels in batches:
        parts = []
        for branch, spec, name, scale in zip(branches, specs, source_names, scales, strict=True):
            raw, = branch.run(None, {name: _resize_reference(pixels, spec.size)})
            if raw.ndim != 2 or raw.shape[0] != len(pixels):
                raise ValueError(f"{spec.path} did not return one embedding per input image")
            parts.append(_unit_rows(raw.astype(np.float64)) * scale)
        expected = _unit_rows(np.concatenate(parts, axis=1))
        actual, = fused.run(["embedding"], {"pixel_values": pixels})
        if actual.shape != expected.shape:
            raise ValueError(f"fused embedding shape {actual.shape} differs from reference {expected.shape}")
        actual = actual.astype(np.float64)
        denominator = np.linalg.norm(expected, axis=1) * np.linalg.norm(actual, axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            cosines = np.clip(np.sum(expected * actual, axis=1) / denominator, -1, 1)
        results.append({
            "batch_size": len(pixels),
            "cosines": [float(value) if np.isfinite(value) else None for value in cosines],
        })
    passed = all(cosine is not None and cosine >= MIN_COSINE for batch in results for cosine in batch["cosines"])
    with TemporaryDirectory(dir=report.parent) as temporary:
        staged = Path(temporary) / report.name
        staged.write_text(json.dumps({
            "model": Path(output).name, "provider": "CPUExecutionProvider", "threshold": MIN_COSINE,
            "source": "images" if images is not None else "random", "batches": results, "passed": passed,
        }, indent=2) + "\n", encoding="utf-8")
        staged.replace(report)
    if not passed:
        raise ValueError(f"fused ONNX parity failed; see {report}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", required=True, metavar="PATH:SIZE:WEIGHT")
    parser.add_argument("--input-size", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fp16-weights", action="store_true", help="Store eligible weights as FP16 in one ONNX file")
    parser.add_argument("--verify-images", nargs="+", type=Path, metavar="PATH")
    args = parser.parse_args()
    try:
        specs = parse_model_specs(args.models)
        output = fuse_embedders(specs, args.input_size, args.output, fp16_weights=args.fp16_weights)
        report = verify_parity(specs, args.input_size, output, args.verify_images)
    except (OSError, ValueError, checker.ValidationError) as exc:
        parser.error(str(exc))
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
