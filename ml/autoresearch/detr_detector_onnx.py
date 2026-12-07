"""Export a NMS-free DETR graph in the locked evaluator's six-column format."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch
from PIL import Image
from scipy.optimize import linear_sum_assignment
from torch import nn

from ml.autoresearch import eval_harness
from ml.autoresearch.detr_data import letterbox

IMAGENET_MEAN = (.485, .456, .406)
IMAGENET_STD = (.229, .224, .225)
OUTPUT_SHAPE = (1, 300, 6)


class DetectorONNX(nn.Module):
    def __init__(self, detector: nn.Module, size: int):
        super().__init__()
        self.detector = detector
        self.size = size
        self.register_buffer("mean", torch.tensor(IMAGENET_MEAN, dtype=torch.float32)[None, :, None, None])
        self.register_buffer("std", torch.tensor(IMAGENET_STD, dtype=torch.float32)[None, :, None, None])

    def forward(self, images: torch.Tensor) -> torch.Tensor:
        result = self.detector(pixel_values=(images - self.mean) / self.std)
        centers, half_sizes = result.pred_boxes[..., :2], result.pred_boxes[..., 2:] / 2
        coordinates = torch.cat((centers - half_sizes, centers + half_sizes), dim=-1) * self.size
        score = result.logits.sigmoid().amax(dim=-1, keepdim=True)
        return torch.cat((coordinates, score, torch.zeros_like(score)), dim=-1)


@torch.inference_mode()
def export_detector(wrapper: DetectorONNX, destination: Path, opset: int = 17) -> None:
    if opset < 16:
        raise ValueError("DETR requires ONNX opset >= 16")
    example = torch.full((1, 3, wrapper.size, wrapper.size), 114 / 255)
    wrapper = wrapper.cpu().eval()
    if tuple(wrapper(example).shape) != OUTPUT_SHAPE:
        raise ValueError("Detector must return exactly 300 queries")
    torch.onnx.export(
        wrapper, (example,), str(destination), input_names=["images"], output_names=["detections"],
        opset_version=opset, dynamo=False,
    )


def compare_queries(actual: np.ndarray, eager: np.ndarray) -> dict[str, float]:
    # Near-tied encoder proposals can exchange query positions between runtimes.
    # Compare a one-to-one assignment of boxes and scores across all 300 queries.
    tolerances = np.array([.05, .05, .05, .05, .001], dtype=np.float32)
    distance = np.abs(actual[0, :, None, :5] - eager[0, None, :, :5]) / tolerances
    cost = distance.max(axis=-1)
    rows, columns = linear_sum_assignment(cost + 300 * (cost > 1))
    actual, eager = actual[0, rows], eager[0, columns]
    np.testing.assert_allclose(actual[:, :4], eager[:, :4], atol=.05, rtol=0)
    np.testing.assert_allclose(actual[:, 4], eager[:, 4], atol=.001, rtol=0)
    np.testing.assert_array_equal(actual[:, 5], eager[:, 5])
    return {
        "max_coordinate_error_px": float(np.abs(actual[:, :4] - eager[:, :4]).max()),
        "max_score_error": float(np.abs(actual[:, 4] - eager[:, 4]).max()),
        "reordered_queries": int(np.count_nonzero(rows != columns)),
    }


@torch.inference_mode()
def verify_export(wrapper: DetectorONNX, path: Path, image: Image.Image, threads: int) -> dict:
    import onnx
    import onnxruntime as ort

    graph = onnx.load(path)
    onnx.checker.check_model(graph)
    if any(node.op_type == "NonMaxSuppression" for node in graph.graph.node):
        raise ValueError("Detector graph must be NMS-free")
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
    info, = session.get_inputs()
    output, = session.get_outputs()
    if info.shape != [1, 3, wrapper.size, wrapper.size] or info.type != "tensor(float)":
        raise ValueError(f"Unexpected detector input: {info.shape} {info.type}")
    if output.shape != list(OUTPUT_SHAPE) or output.type != "tensor(float)":
        raise ValueError(f"Unexpected detector output: {output.shape} {output.type}")
    pixels, *_ = letterbox(image, wrapper.size)
    eager = wrapper(torch.from_numpy(pixels[None])).numpy()
    actual, = session.run(None, {info.name: pixels[None]})
    parity = compare_queries(actual, eager)
    cfg = dict(eval_harness.DEFAULT_CONFIG, detector_format="xyxy", detector_size=wrapper.size,
               detector_nms_iou=.75, detector_conf=.25)
    latency = [eval_harness._detect(session, image, cfg)[1] for _ in range(5)]
    return {
        "ort_version": ort.__version__, "cpu_threads": threads, "opset": graph.opset_import[0].version,
        "grid_sample_nodes": sum(node.op_type == "GridSample" for node in graph.graph.node),
        "detector_latency_ms_median": float(np.median(latency)),
        "detector_latency_ms_samples": latency,
    } | parity


def main() -> None:
    from transformers import DFineForObjectDetection

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--probe-image", required=True, type=Path)
    parser.add_argument("--size", default=640, type=int)
    parser.add_argument("--cpu-threads", default=4, type=int)
    args = parser.parse_args()
    torch.set_num_threads(args.cpu_threads)
    network = DFineForObjectDetection.from_pretrained(args.checkpoint, local_files_only=True)
    wrapper = DetectorONNX(network, args.size).eval()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(args.probe_image) as probe, TemporaryDirectory(dir=args.output.parent) as temp:
        path = Path(temp) / args.output.name
        export_detector(wrapper, path)
        parity = verify_export(wrapper, path, probe, args.cpu_threads)
        parity["checkpoint_sha256"] = eval_harness.sha256_file(args.checkpoint / "model.safetensors")
        parity["detector_sha256"] = eval_harness.sha256_file(path)
        path.replace(args.output)
    args.output.with_suffix(".parity.json").write_text(json.dumps(parity, indent=2) + "\n")
    print(json.dumps(parity))


if __name__ == "__main__":
    main()
