"""Export RF-DETR as a single-image, NMS-free detector for the locked harness."""

from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch import nn

from ml.autoresearch.detr_data import letterbox
from ml.autoresearch.detr_detector_onnx import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    compare_queries,
)


class RFDETRDetectorONNX(nn.Module):
    def __init__(
        self, detector: nn.Module, size: int, top_k: int = 300, score_floor: float = 0.0
    ):
        super().__init__()
        if not 0 <= score_floor <= 1:
            raise ValueError("Score floor must be between 0 and 1")
        self.detector = detector
        self.size = size
        self.top_k = top_k
        self.score_floor = score_floor
        self.register_buffer(
            "mean",
            torch.tensor(IMAGENET_MEAN, dtype=torch.float32)[None, :, None, None],
        )
        self.register_buffer(
            "std", torch.tensor(IMAGENET_STD, dtype=torch.float32)[None, :, None, None]
        )

    def forward(self, images: torch.Tensor) -> torch.Tensor:
        result = self.detector((images - self.mean) / self.std)
        # RF-DETR's eager and export forwards return a dict and a (boxes, logits) tuple respectively.
        boxes, logits = (
            (result["pred_boxes"], result["pred_logits"])
            if isinstance(result, dict)
            else result
        )
        # The Roboflow loader remaps the sole COCO category to label 0. Slot 1 is no-object.
        scores, indices = logits[..., 0].sigmoid().topk(self.top_k, dim=1)
        boxes = boxes.gather(1, indices.unsqueeze(-1).expand(-1, -1, 4))
        centers, half_sizes = boxes[..., :2], boxes[..., 2:] / 2
        xyxy = (
            torch.cat((centers - half_sizes, centers + half_sizes), dim=-1) * self.size
        )
        detections = torch.cat(
            (xyxy, scores.unsqueeze(-1), torch.zeros_like(scores).unsqueeze(-1)), dim=-1
        )
        if self.score_floor:
            # Pad below-floor rows to preserve the static shape for fusion.
            return torch.where(
                scores.unsqueeze(-1) >= self.score_floor, detections, 0.0
            )
        return detections


@torch.inference_mode()
def export_detector(wrapper: RFDETRDetectorONNX, destination: Path) -> None:
    wrapper = deepcopy(wrapper).cpu().float().eval()
    if hasattr(wrapper.detector, "export"):
        wrapper.detector.export()
    example = torch.full(
        (1, 3, wrapper.size, wrapper.size), 114 / 255, dtype=torch.float32
    )
    torch.onnx.export(
        wrapper,
        (example,),
        str(destination),
        input_names=["images"],
        output_names=["detections"],
        opset_version=17,
        dynamo=False,
    )


@torch.inference_mode()
def verify_export(
    wrapper: RFDETRDetectorONNX,
    path: Path,
    images: Iterable[Image.Image],
    threads: int = 4,
) -> dict:
    import onnx
    import onnxruntime as ort

    graph = onnx.load(path)
    onnx.checker.check_model(graph)
    if any(node.op_type == "NonMaxSuppression" for node in graph.graph.node):
        raise ValueError("Detector graph must be NMS-free")
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(path), sess_options=options, providers=["CPUExecutionProvider"]
    )
    (input_,) = session.get_inputs()
    (output,) = session.get_outputs()
    if (input_.name, input_.shape, input_.type) != (
        "images",
        [1, 3, wrapper.size, wrapper.size],
        "tensor(float)",
    ):
        raise ValueError(
            f"Unexpected detector input: {input_.name} {input_.shape} {input_.type}"
        )
    if (output.name, output.shape, output.type) != (
        "detections",
        [1, wrapper.top_k, 6],
        "tensor(float)",
    ):
        raise ValueError(
            f"Unexpected detector output: {output.name} {output.shape} {output.type}"
        )

    wrapper = wrapper.cpu().float().eval()
    comparisons = []
    for image in images:
        pixels, *_ = letterbox(image, wrapper.size)
        pixels = pixels[None]
        eager = wrapper(torch.from_numpy(pixels)).numpy()
        (actual,) = session.run(None, {input_.name: pixels})
        if not np.isfinite(actual).all() or not np.isfinite(eager).all():
            raise ValueError("Detector produced non-finite predictions")
        comparisons.append(compare_queries(actual, eager))
    if not comparisons:
        raise ValueError("Parity requires at least one image")
    maximum = max(row["max_coordinate_error_px"] for row in comparisons)
    if maximum >= 0.05:
        raise ValueError(
            f"Detector parity error {maximum:.6f} px exceeded the strict <0.05 px limit"
        )
    return {
        "images": len(comparisons),
        "max_coordinate_error_px": maximum,
        "max_score_error": max(row["max_score_error"] for row in comparisons),
        "reordered_queries": sum(row["reordered_queries"] for row in comparisons),
        "score_floor": wrapper.score_floor,
    }
