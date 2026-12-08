"""Regenerate the tiny edge ONNX fixtures with Python onnx and numpy installed."""

import hashlib
import json
import re
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto as F, helper as h, numpy_helper

HERE = Path(__file__).parent


def write(name, side, batch, shape, nodes, initializers):
    file = HERE / f"{name}.onnx"
    graph = h.make_graph(
        nodes,
        name,
        [h.make_tensor_value_info("input", F.FLOAT, [batch, 3, side, side])],
        [h.make_tensor_value_info("output", F.FLOAT, shape)],
        initializer=[
            numpy_helper.from_array(np.asarray(values, dtype=np.float32), name)
            for name, values in initializers.items()
        ],
    )
    model = h.make_model(graph, ir_version=8, opset_imports=[h.make_opsetid("", 13)])
    onnx.checker.check_model(model)
    file.write_bytes(model.SerializeToString(deterministic=True))
    return dict(path=file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest(), input_side=side)


dim = 1152
detector = write(
    "edge-detector", 8, 1, [1, 4, 6], [h.make_node("Identity", ["boxes"], ["output"])],
    {"boxes": [[[0, 2, 4, 6, .95, 0], [0, 2, 4, 6, .85, 1],
                [4, 2, 8, 6, .75, 1], [4, 2, 8, 6, .30, 0]]]},
)
embedder = write(
    "edge-embedder", 8, "batch", ["batch", dim],
    [h.make_node("ReduceMean", ["input"], ["rgb"], axes=[2, 3], keepdims=0),
     h.make_node("MatMul", ["rgb", "weights"], ["output"])],
    {"weights": np.tile(np.eye(3), (1, dim // 3))},
)
card = dict(
    version="1",
    detector=dict(detector, id="fixture-detector@1", letterbox_fill=[114] * 3, mean=[0] * 3,
                  std=[1] * 3, output_layout="xyxy_score_cls", conf=.5, nms_iou=.3, max_detections=24),
    embedder=dict(embedder, id="fixture-embedder@1", letterbox_fill="mean", mean=[.5] * 3,
                  std=[.5] * 3, output_dim=dim),
)
card_json = re.sub(
    r"\[\s+([0-9.]+),\s+([0-9.]+),\s+([0-9.]+)\s+\]",
    r"[\1, \2, \3]",
    json.dumps(card, indent=2),
)
(HERE / "edge-models.json").write_text(card_json + "\n")
