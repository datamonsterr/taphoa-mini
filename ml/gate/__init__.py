"""Contract-driven, model-agnostic ONNX accuracy gate for taphoa-mini."""

from .contract import (
    DETECTOR_PRESETS,
    EMBEDDER_PRESETS,
    ContractVerificationError,
    ContractVerificationResult,
    DetectorContract,
    EmbedderContract,
    load_registry,
    resolve_detector_contract,
    resolve_embedder_contract,
    verify_detector_contract,
    verify_embedder_contract,
)

__all__ = [
    "DETECTOR_PRESETS",
    "EMBEDDER_PRESETS",
    "ContractVerificationError",
    "ContractVerificationResult",
    "DetectorContract",
    "EmbedderContract",
    "load_registry",
    "resolve_detector_contract",
    "resolve_embedder_contract",
    "verify_detector_contract",
    "verify_embedder_contract",
]
