"""Declarative ONNX model contracts, presets, registry loading, and strict pre-eval verification.

Zero-PyTorch: depends only on ``onnx``, ``onnxruntime``, ``numpy``, and ``pyyaml``.
Mirrors production Rust inference contracts in:
  - ``apps/backend/crates/recognition/src/embed.rs``
  - ``apps/backend/crates/recognition/src/crop.rs``
  - ``ml/reports/model_techniques_research.md`` (§3.1–§3.4)
"""

from __future__ import annotations

import copy
import hashlib
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import onnx
import onnxruntime as ort
import yaml

PoolingType = Literal["pooled", "cls", "mean"]
DetectorOutputFormat = Literal["yolo_raw", "rtdetr", "onnx_nms"]
DetectorPreprocess = Literal["letterbox_114", "resize"]

IMAGENET_MEAN: list[float] = [0.485, 0.456, 0.406]
IMAGENET_STD: list[float] = [0.229, 0.224, 0.225]
SIGLIP2_MEAN: list[float] = [0.5, 0.5, 0.5]
SIGLIP2_STD: list[float] = [0.5, 0.5, 0.5]

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent / "registry.yaml"


class ContractVerificationError(RuntimeError):
    """Raised when an ONNX model violates its declared contract."""


@dataclass
class EmbedderContract:
    """Declarative ONNX contract for a visual product embedder."""

    name: str
    uri: str
    input_name: str = "pixel_values"
    output_name: str = "output"
    pooling: PoolingType = "pooled"
    dim: int = 768
    side: int = 224
    letterbox: bool = True
    pad_color: int | list[int] | None = None
    mean: list[float] = field(default_factory=lambda: list(SIGLIP2_MEAN))
    std: list[float] = field(default_factory=lambda: list(SIGLIP2_STD))
    crop_pad: float = 0.08
    max_opset: int = 17
    allow_external_data: bool = False
    sha256: str | None = None
    batch_size: int = 8

    def validate_fields(self) -> None:
        if not self.name:
            raise ContractVerificationError("EmbedderContract.name must be non-empty")
        if not self.uri:
            raise ContractVerificationError("EmbedderContract.uri must be non-empty")
        if self.pooling not in ("pooled", "cls", "mean"):
            raise ContractVerificationError(
                f"EmbedderContract.pooling must be 'pooled', 'cls', or 'mean', got {self.pooling!r}"
            )
        if self.dim <= 0:
            raise ContractVerificationError(f"EmbedderContract.dim must be > 0, got {self.dim}")
        if self.side <= 0:
            raise ContractVerificationError(f"EmbedderContract.side must be > 0, got {self.side}")
        if len(self.mean) != 3 or len(self.std) != 3:
            raise ContractVerificationError("EmbedderContract.mean and std must each have 3 floats")
        if any(s <= 0 for s in self.std):
            raise ContractVerificationError(f"EmbedderContract.std values must be > 0, got {self.std}")
        if self.crop_pad < 0.0 or self.crop_pad > 0.5:
            raise ContractVerificationError(
                f"EmbedderContract.crop_pad must be in [0.0, 0.5], got {self.crop_pad}"
            )
        if self.max_opset < 1:
            raise ContractVerificationError(f"EmbedderContract.max_opset must be >= 1, got {self.max_opset}")
        if self.batch_size < 1:
            raise ContractVerificationError(f"EmbedderContract.batch_size must be >= 1, got {self.batch_size}")

    def resolved_pad_rgb(self) -> tuple[int, int, int]:
        if self.pad_color is None:
            return tuple(int(min(255, max(0, round(m * 255.0)))) for m in self.mean)  # type: ignore[return-value]
        if isinstance(self.pad_color, int):
            v = int(min(255, max(0, self.pad_color)))
            return (v, v, v)
        if isinstance(self.pad_color, (list, tuple)) and len(self.pad_color) == 3:
            return tuple(int(min(255, max(0, c))) for c in self.pad_color)  # type: ignore[return-value]
        raise ContractVerificationError(f"Invalid pad_color: {self.pad_color!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DetectorContract:
    """Declarative ONNX contract for a product detector."""

    name: str
    uri: str
    input_name: str = "images"
    output_format: DetectorOutputFormat = "yolo_raw"
    output_names: list[str] = field(default_factory=lambda: ["output0"])
    imgsz: int = 640
    preprocess: DetectorPreprocess = "letterbox_114"
    conf_threshold: float = 0.25
    nms_iou: float = 0.55
    class_agnostic: bool = True
    max_det: int = 64
    max_opset: int = 17
    allow_external_data: bool = False
    sha256: str | None = None

    def validate_fields(self) -> None:
        if not self.name:
            raise ContractVerificationError("DetectorContract.name must be non-empty")
        if not self.uri:
            raise ContractVerificationError("DetectorContract.uri must be non-empty")
        if self.output_format not in ("yolo_raw", "rtdetr", "onnx_nms"):
            raise ContractVerificationError(
                f"DetectorContract.output_format must be 'yolo_raw', 'rtdetr', or 'onnx_nms', "
                f"got {self.output_format!r}"
            )
        if not self.output_names:
            raise ContractVerificationError("DetectorContract.output_names must be non-empty")
        if self.imgsz <= 0:
            raise ContractVerificationError(f"DetectorContract.imgsz must be > 0, got {self.imgsz}")
        if self.preprocess not in ("letterbox_114", "resize"):
            raise ContractVerificationError(
                f"DetectorContract.preprocess must be 'letterbox_114' or 'resize', got {self.preprocess!r}"
            )
        if not (0.0 <= self.conf_threshold <= 1.0):
            raise ContractVerificationError(
                f"DetectorContract.conf_threshold must be in [0, 1], got {self.conf_threshold}"
            )
        if not (0.0 <= self.nms_iou <= 1.0):
            raise ContractVerificationError(
                f"DetectorContract.nms_iou must be in [0, 1], got {self.nms_iou}"
            )
        if self.max_opset < 1:
            raise ContractVerificationError(f"DetectorContract.max_opset must be >= 1, got {self.max_opset}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ContractVerificationResult:
    """Result of strict pre-eval ONNX contract verification."""

    passed: bool
    model_path: str
    sha256: str
    onnx_size_mb: float
    opset_version: int
    has_external_data: bool
    input_specs: dict[str, list[Any]]
    output_specs: dict[str, list[Any]]
    output_shapes_observed: dict[str, list[int]]
    cpu_4t_mean_ms: float
    cpu_4t_median_ms: float
    ort_version: str
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


EMBEDDER_PRESETS: dict[str, dict[str, Any]] = {
    "siglip2-b16-224": {
        "input_name": "pixel_values",
        "output_name": "output",
        "pooling": "pooled",
        "dim": 768,
        "side": 224,
        "letterbox": True,
        "pad_color": 128,
        "mean": list(SIGLIP2_MEAN),
        "std": list(SIGLIP2_STD),
        "crop_pad": 0.08,
        "max_opset": 17,
        "allow_external_data": False,
        "batch_size": 8,
    },
    "dinov2-vits14-224": {
        "input_name": "pixel_values",
        "output_name": "last_hidden_state",
        "pooling": "cls",
        "dim": 384,
        "side": 224,
        "letterbox": False,
        "pad_color": 124,
        "mean": list(IMAGENET_MEAN),
        "std": list(IMAGENET_STD),
        "crop_pad": 0.08,
        "max_opset": 17,
        "allow_external_data": False,
        "batch_size": 8,
    },
    "dinov2-vits14-112": {
        "input_name": "pixel_values",
        "output_name": "last_hidden_state",
        "pooling": "cls",
        "dim": 384,
        "side": 112,
        "letterbox": False,
        "pad_color": 124,
        "mean": list(IMAGENET_MEAN),
        "std": list(IMAGENET_STD),
        "crop_pad": 0.08,
        "max_opset": 17,
        "allow_external_data": False,
        "batch_size": 8,
    },
    "convnext-tiny-224": {
        "input_name": "pixel_values",
        "output_name": "output",
        "pooling": "pooled",
        "dim": 768,
        "side": 224,
        "letterbox": True,
        "pad_color": 124,
        "mean": list(IMAGENET_MEAN),
        "std": list(IMAGENET_STD),
        "crop_pad": 0.08,
        "max_opset": 17,
        "allow_external_data": False,
        "batch_size": 8,
    },
    "custom": {
        "input_name": "pixel_values",
        "output_name": "output",
        "pooling": "pooled",
        "dim": 768,
        "side": 224,
        "letterbox": True,
        "pad_color": None,
        "mean": list(SIGLIP2_MEAN),
        "std": list(SIGLIP2_STD),
        "crop_pad": 0.08,
        "max_opset": 17,
        "allow_external_data": False,
        "batch_size": 8,
    },
}

DETECTOR_PRESETS: dict[str, dict[str, Any]] = {
    "yolo11-nc1-640": {
        "input_name": "images",
        "output_format": "yolo_raw",
        "output_names": ["output0"],
        "imgsz": 640,
        "preprocess": "letterbox_114",
        "conf_threshold": 0.25,
        "nms_iou": 0.55,
        "class_agnostic": True,
        "max_det": 64,
        "max_opset": 17,
        "allow_external_data": False,
    },
    "rtdetr-nc1-640": {
        "input_name": "images",
        "output_format": "rtdetr",
        "output_names": ["logits", "boxes"],
        "imgsz": 640,
        "preprocess": "resize",
        "conf_threshold": 0.25,
        "nms_iou": 0.75,
        "class_agnostic": True,
        "max_det": 64,
        "max_opset": 17,
        "allow_external_data": False,
    },
    "rtdetr-ultralytics-nc1-640": {
        "input_name": "images",
        "output_format": "rtdetr",
        "output_names": ["output0"],
        "imgsz": 640,
        "preprocess": "resize",
        "conf_threshold": 0.25,
        "nms_iou": 0.75,
        "class_agnostic": True,
        "max_det": 64,
        "max_opset": 17,
        "allow_external_data": False,
    },
    "onnx-nms-640": {
        "input_name": "images",
        "output_format": "onnx_nms",
        "output_names": ["output0"],
        "imgsz": 640,
        "preprocess": "letterbox_114",
        "conf_threshold": 0.25,
        "nms_iou": 0.55,
        "class_agnostic": True,
        "max_det": 64,
        "max_opset": 17,
        "allow_external_data": False,
    },
    "custom": {
        "input_name": "images",
        "output_format": "yolo_raw",
        "output_names": ["output0"],
        "imgsz": 640,
        "preprocess": "letterbox_114",
        "conf_threshold": 0.25,
        "nms_iou": 0.55,
        "class_agnostic": True,
        "max_det": 64,
        "max_opset": 17,
        "allow_external_data": False,
    },
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_registry(registry_path: Path | None = None) -> dict[str, Any]:
    path = registry_path or DEFAULT_REGISTRY_PATH
    if not path.exists():
        return {"models": {"detectors": {}, "embedders": {}}, "datasets": {}}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data


def _filter_dataclass_fields(cls: type, payload: dict[str, Any]) -> dict[str, Any]:
    valid_keys = set(cls.__dataclass_fields__.keys())
    unknown = set(payload.keys()) - valid_keys
    if unknown:
        raise ContractVerificationError(
            f"Unknown contract override keys for {cls.__name__}: {sorted(unknown)}"
        )
    return {k: v for k, v in payload.items() if k in valid_keys}


def resolve_embedder_contract(
    uri_or_key: str,
    preset: str | None = None,
    overrides: dict[str, Any] | None = None,
    registry: dict[str, Any] | None = None,
) -> EmbedderContract:
    """Resolve an EmbedderContract from a registry key or URI + preset + overrides."""
    reg = registry if registry is not None else load_registry()
    reg_models = reg.get("models", {}).get("embedders", {})

    entry: dict[str, Any] = {}
    if uri_or_key in reg_models:
        entry = copy.deepcopy(reg_models[uri_or_key])
        name = entry.pop("name", uri_or_key)
        uri = entry.pop("uri")
        entry_preset = entry.pop("preset", None)
        chosen_preset = preset or entry_preset or "siglip2-b16-224"
        entry.pop("description", None)
        entry.pop("baseline_metrics", None)
    else:
        name = Path(uri_or_key.split("@")[0]).stem or uri_or_key
        uri = uri_or_key
        chosen_preset = preset or "siglip2-b16-224"

    if chosen_preset not in EMBEDDER_PRESETS:
        raise ContractVerificationError(
            f"Unknown embedder preset {chosen_preset!r}. Valid presets: {sorted(EMBEDDER_PRESETS)}"
        )

    merged: dict[str, Any] = copy.deepcopy(EMBEDDER_PRESETS[chosen_preset])
    merged.update(entry)
    if overrides:
        # Allow nested {"embedder": {...}} or flat dict
        sub = overrides.get("embedder", overrides) if isinstance(overrides, dict) else {}
        if isinstance(sub, dict):
            merged.update(sub)
    merged["name"] = merged.get("name") or name
    merged["uri"] = merged.get("uri") or uri

    filtered = _filter_dataclass_fields(EmbedderContract, merged)
    contract = EmbedderContract(**filtered)
    contract.validate_fields()
    return contract


def resolve_detector_contract(
    uri_or_key: str,
    preset: str | None = None,
    overrides: dict[str, Any] | None = None,
    registry: dict[str, Any] | None = None,
) -> DetectorContract:
    """Resolve a DetectorContract from a registry key or URI + preset + overrides."""
    reg = registry if registry is not None else load_registry()
    reg_models = reg.get("models", {}).get("detectors", {})

    entry: dict[str, Any] = {}
    if uri_or_key in reg_models:
        entry = copy.deepcopy(reg_models[uri_or_key])
        name = entry.pop("name", uri_or_key)
        uri = entry.pop("uri")
        entry_preset = entry.pop("preset", None)
        chosen_preset = preset or entry_preset or "yolo11-nc1-640"
        entry.pop("description", None)
        entry.pop("baseline_metrics", None)
    else:
        name = Path(uri_or_key.split("@")[0]).stem or uri_or_key
        uri = uri_or_key
        chosen_preset = preset or "yolo11-nc1-640"

    if chosen_preset not in DETECTOR_PRESETS:
        raise ContractVerificationError(
            f"Unknown detector preset {chosen_preset!r}. Valid presets: {sorted(DETECTOR_PRESETS)}"
        )

    merged: dict[str, Any] = copy.deepcopy(DETECTOR_PRESETS[chosen_preset])
    merged.update(entry)
    if overrides:
        sub = overrides.get("detector", overrides) if isinstance(overrides, dict) else {}
        if isinstance(sub, dict):
            merged.update(sub)
    merged["name"] = merged.get("name") or name
    merged["uri"] = merged.get("uri") or uri

    filtered = _filter_dataclass_fields(DetectorContract, merged)
    contract = DetectorContract(**filtered)
    contract.validate_fields()
    return contract


def create_ort_session(
    model_path: Path, threads: int = 4, *, spinning: bool = True
) -> ort.InferenceSession:
    """Create a deterministic CPU ONNX Runtime session matching Rust `ort` settings."""
    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.intra_op_num_threads = max(1, int(threads))
    so.inter_op_num_threads = 1
    if not spinning:
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        so.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return ort.InferenceSession(
        str(model_path),
        sess_options=so,
        providers=["CPUExecutionProvider"],
    )


def _inspect_onnx_file(
    model_path: Path,
    max_opset: int,
    allow_external_data: bool,
    expected_sha256: str | None,
) -> tuple[str, float, int, bool, list[str]]:
    errors: list[str] = []
    if not model_path.exists() or not model_path.is_file():
        raise ContractVerificationError(f"ONNX model file not found: {model_path}")

    digest = sha256_file(model_path)
    size_mb = model_path.stat().st_size / (1024.0 * 1024.0)

    if expected_sha256 and digest.lower() != expected_sha256.lower():
        errors.append(
            f"SHA-256 mismatch: expected {expected_sha256.lower()}, got {digest.lower()}"
        )

    try:
        model_proto = onnx.load(str(model_path), load_external_data=False)
    except Exception as exc:
        raise ContractVerificationError(f"Failed to parse ONNX protobuf: {exc}") from exc

    has_external = any(
        init.data_location == onnx.TensorProto.EXTERNAL
        for init in model_proto.graph.initializer
    )
    if has_external and not allow_external_data:
        errors.append(
            "ONNX model references external data tensors, but allow_external_data=False"
        )

    # Check sidecar external data files if external data is forbidden
    if not allow_external_data:
        for sidecar_suffix in (".data", ".onnx_data"):
            sidecar = Path(str(model_path) + sidecar_suffix)
            if sidecar.exists():
                has_external = True
                errors.append(
                    f"External data sidecar found ({sidecar.name}) while allow_external_data=False"
                )

    ai_onnx_opsets = [
        int(op.version) for op in model_proto.opset_import if op.domain in ("", "ai.onnx")
    ]
    opset_version = max(ai_onnx_opsets) if ai_onnx_opsets else 0
    if opset_version == 0:
        errors.append("ONNX model is missing default ai.onnx opset_import")
    elif opset_version > max_opset:
        errors.append(
            f"ONNX opset {opset_version} exceeds contract max_opset={max_opset}"
        )

    try:
        onnx.checker.check_model(str(model_path))
    except Exception as exc:
        errors.append(f"onnx.checker.check_model failed: {exc}")

    return digest, size_mb, opset_version, has_external, errors


def verify_embedder_contract(
    model_path: Path,
    contract: EmbedderContract,
    threads: int = 4,
    warmup: int = 2,
    runs: int = 5,
) -> ContractVerificationResult:
    """Strictly verify an embedder ONNX file against its EmbedderContract."""
    contract.validate_fields()
    digest, size_mb, opset_version, has_external, errors = _inspect_onnx_file(
        model_path=model_path,
        max_opset=contract.max_opset,
        allow_external_data=contract.allow_external_data,
        expected_sha256=contract.sha256,
    )

    try:
        session = create_ort_session(model_path, threads=threads)
    except Exception as exc:
        raise ContractVerificationError(f"Failed to load ONNX Runtime session: {exc}") from exc

    input_specs = {inp.name: list(inp.shape) for inp in session.get_inputs()}
    output_specs = {out.name: list(out.shape) for out in session.get_outputs()}

    if contract.input_name not in input_specs:
        errors.append(
            f"Missing input {contract.input_name!r}; available inputs: {sorted(input_specs)}"
        )
    else:
        in_shape = input_specs[contract.input_name]
        if len(in_shape) != 4:
            errors.append(
                f"Input {contract.input_name!r} must have rank 4 [B, 3, H, W], got {in_shape}"
            )

    if contract.output_name not in output_specs:
        errors.append(
            f"Missing output {contract.output_name!r}; available outputs: {sorted(output_specs)}"
        )

    observed_shapes: dict[str, list[int]] = {}
    mean_ms = 0.0
    median_ms = 0.0

    if not errors:
        dummy = np.full(
            (1, 3, contract.side, contract.side), 0.25, dtype=np.float32
        )
        try:
            outputs = session.run([contract.output_name], {contract.input_name: dummy})
            arr = np.asarray(outputs[0], dtype=np.float32)
            observed_shapes[contract.output_name] = list(arr.shape)

            if not np.all(np.isfinite(arr)):
                errors.append(
                    f"Output {contract.output_name!r} contains NaN or Inf on dummy forward pass"
                )
            elif contract.pooling == "pooled":
                if arr.ndim != 2 or arr.shape != (1, contract.dim):
                    errors.append(
                        f"Pooled embedder must output shape [1, {contract.dim}], got {list(arr.shape)}"
                    )
                else:
                    vec = arr[0]
                    if not np.any(vec != 0.0):
                        errors.append("Embedder returned all-zero embedding on dummy input")
            else:
                if arr.ndim != 3 or arr.shape[0] != 1 or arr.shape[1] < 1 or arr.shape[2] != contract.dim:
                    errors.append(
                        f"{contract.pooling!r} embedder must output shape [1, T>=1, {contract.dim}], "
                        f"got {list(arr.shape)}"
                    )
                else:
                    vec = arr[0, 0] if contract.pooling == "cls" else arr[0].mean(axis=0)
                    if not np.any(vec != 0.0):
                        errors.append("Embedder returned all-zero pooled vector on dummy input")

            if not errors:
                for _ in range(max(0, warmup)):
                    session.run([contract.output_name], {contract.input_name: dummy})
                timings_ms: list[float] = []
                for _ in range(max(1, runs)):
                    t0 = time.perf_counter()
                    session.run([contract.output_name], {contract.input_name: dummy})
                    timings_ms.append((time.perf_counter() - t0) * 1000.0)
                mean_ms = float(np.mean(timings_ms))
                median_ms = float(np.median(timings_ms))
        except Exception as exc:
            errors.append(f"Dummy forward pass failed: {exc}")

    result = ContractVerificationResult(
        passed=len(errors) == 0,
        model_path=str(model_path),
        sha256=digest,
        onnx_size_mb=round(size_mb, 2),
        opset_version=opset_version,
        has_external_data=has_external,
        input_specs=input_specs,
        output_specs=output_specs,
        output_shapes_observed=observed_shapes,
        cpu_4t_mean_ms=round(mean_ms, 2),
        cpu_4t_median_ms=round(median_ms, 2),
        ort_version=ort.__version__,
        errors=errors,
    )
    if not result.passed:
        raise ContractVerificationError(
            f"Embedder contract verification failed for {contract.name}: "
            + "; ".join(errors)
        )
    return result


def verify_detector_contract(
    model_path: Path,
    contract: DetectorContract,
    threads: int = 4,
    warmup: int = 2,
    runs: int = 5,
) -> ContractVerificationResult:
    """Strictly verify a detector ONNX file against its DetectorContract."""
    contract.validate_fields()
    digest, size_mb, opset_version, has_external, errors = _inspect_onnx_file(
        model_path=model_path,
        max_opset=contract.max_opset,
        allow_external_data=contract.allow_external_data,
        expected_sha256=contract.sha256,
    )

    try:
        session = create_ort_session(model_path, threads=threads)
    except Exception as exc:
        raise ContractVerificationError(f"Failed to load ONNX Runtime session: {exc}") from exc

    input_specs = {inp.name: list(inp.shape) for inp in session.get_inputs()}
    output_specs = {out.name: list(out.shape) for out in session.get_outputs()}

    if contract.input_name not in input_specs:
        errors.append(
            f"Missing input {contract.input_name!r}; available inputs: {sorted(input_specs)}"
        )
    else:
        in_shape = input_specs[contract.input_name]
        if len(in_shape) != 4:
            errors.append(
                f"Input {contract.input_name!r} must have rank 4 [B, 3, H, W], got {in_shape}"
            )

    for out_name in contract.output_names:
        if out_name not in output_specs:
            errors.append(
                f"Missing output {out_name!r}; available outputs: {sorted(output_specs)}"
            )

    observed_shapes: dict[str, list[int]] = {}
    mean_ms = 0.0
    median_ms = 0.0

    if not errors:
        dummy = np.full(
            (1, 3, contract.imgsz, contract.imgsz), 0.25, dtype=np.float32
        )
        feeds: dict[str, Any] = {contract.input_name: dummy}
        # Support optional orig_target_sizes input on RT-DETR exports
        if "orig_target_sizes" in input_specs:
            feeds["orig_target_sizes"] = np.array(
                [[contract.imgsz, contract.imgsz]], dtype=np.int64
            )
        try:
            outputs = session.run(contract.output_names, feeds)
            arrs = [np.asarray(o, dtype=np.float32) for o in outputs]
            for name, arr in zip(contract.output_names, arrs):
                observed_shapes[name] = list(arr.shape)
                if not np.all(np.isfinite(arr)):
                    errors.append(f"Detector output {name!r} contains NaN or Inf")

            if not errors:
                if contract.output_format == "yolo_raw":
                    arr = arrs[0]
                    if arr.ndim != 3 or arr.shape[0] != 1 or (arr.shape[1] < 5 and arr.shape[2] < 5):
                        errors.append(
                            f"yolo_raw output must have shape [1, 4+nc, N] (or [1, N, 4+nc]), "
                            f"got {list(arr.shape)}"
                        )
                elif contract.output_format == "rtdetr":
                    if len(arrs) == 2:
                        logits, boxes = arrs[0], arrs[1]
                        if logits.ndim != 3 or logits.shape[0] != 1 or logits.shape[2] < 1:
                            errors.append(
                                f"rtdetr logits must have shape [1, Q, C>=1], got {list(logits.shape)}"
                            )
                        if boxes.ndim != 3 or boxes.shape[0] != 1 or boxes.shape[2] != 4:
                            errors.append(
                                f"rtdetr boxes must have shape [1, Q, 4], got {list(boxes.shape)}"
                            )
                        if logits.ndim == 3 and boxes.ndim == 3 and logits.shape[1] != boxes.shape[1]:
                            errors.append(
                                f"rtdetr logits/boxes query count mismatch: {logits.shape[1]} vs {boxes.shape[1]}"
                            )
                    elif len(arrs) == 1:
                        arr = arrs[0]
                        if arr.ndim != 3 or arr.shape[0] != 1 or arr.shape[2] < 5:
                            errors.append(
                                f"Single-tensor rtdetr output must have shape [1, Q, 4+nc], got {list(arr.shape)}"
                            )
                    else:
                        errors.append(
                            f"rtdetr expects 1 or 2 outputs, got {len(arrs)}"
                        )
                elif contract.output_format == "onnx_nms":
                    arr = arrs[0]
                    if not (
                        (arr.ndim == 3 and arr.shape[0] == 1 and arr.shape[2] == 6)
                        or (arr.ndim == 2 and arr.shape[1] == 6)
                    ):
                        errors.append(
                            f"onnx_nms output must have shape [1, N, 6] or [N, 6], got {list(arr.shape)}"
                        )

            if not errors:
                for _ in range(max(0, warmup)):
                    session.run(contract.output_names, feeds)
                timings_ms: list[float] = []
                for _ in range(max(1, runs)):
                    t0 = time.perf_counter()
                    session.run(contract.output_names, feeds)
                    timings_ms.append((time.perf_counter() - t0) * 1000.0)
                mean_ms = float(np.mean(timings_ms))
                median_ms = float(np.median(timings_ms))
        except Exception as exc:
            errors.append(f"Dummy forward pass failed: {exc}")

    result = ContractVerificationResult(
        passed=len(errors) == 0,
        model_path=str(model_path),
        sha256=digest,
        onnx_size_mb=round(size_mb, 2),
        opset_version=opset_version,
        has_external_data=has_external,
        input_specs=input_specs,
        output_specs=output_specs,
        output_shapes_observed=observed_shapes,
        cpu_4t_mean_ms=round(mean_ms, 2),
        cpu_4t_median_ms=round(median_ms, 2),
        ort_version=ort.__version__,
        errors=errors,
    )
    if not result.passed:
        raise ContractVerificationError(
            f"Detector contract verification failed for {contract.name}: "
            + "; ".join(errors)
        )
    return result
