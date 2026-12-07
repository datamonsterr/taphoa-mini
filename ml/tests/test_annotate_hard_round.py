import numpy as np
import pytest
from PIL import Image

from ml.autoresearch import annotate_hard_round as annotation


def test_full_image_reaches_florence_and_thin_candidate_survives():
    class Florence:
        def detect(self, image, prompt, task):
            assert image.size == (1600, 1100)
            if task == "<OD>":
                return [[20, 20, 54, 71], [60, 60, 75, 150], [0, 0, 400, 400]], [
                    "snack",
                    "box",
                    "table",
                ]
            return [], []

    boxes = annotation.florence_candidates(Florence(), Image.new("RGB", (1600, 1100)))
    assert [box.bbox for box in boxes] == [[20, 20, 54, 71]]


def test_wbf_uses_actual_confidences_and_preserves_unmatched_boxes():
    candidate = annotation.Candidate
    fused = annotation.fuse_candidates(
        [
            candidate([0, 0, 50, 50], 0.9, "onnx"),
            candidate([5, 0, 55, 50], 0.3, "florence"),
            candidate([100, 100, 155, 180], 0.4, "onnx"),
        ]
    )
    assert fused[0]["bbox"] == pytest.approx([1.25, 0, 51.25, 50])
    assert fused[0]["sources"] == ["florence", "onnx"]
    assert fused[1]["bbox"] == [100, 100, 155, 180]


def test_label_assignment_abstains_and_outputs_extras_and_hidden_items():
    boxes = [
        {
            "bbox": [0, 0, 20, 30],
            "sources": ["florence", "onnx"],
            "visible_fraction": 0.45,
        },
        {"bbox": [40, 1, 60, 31], "sources": ["onnx"], "visible_fraction": 0.2},
        {"bbox": [80, 2, 100, 32], "sources": ["florence"]},
    ]
    scores = np.asarray(
        [[0.90, 0.10, 0.04, 0.20], [0.08, 0.88, 0.02, 0.05], [0.20, 0.12, 0.09, 0.87]]
    )
    result = annotation.assign_items(
        boxes,
        scores,
        ["visible", "hidden", "missing", "extra"],
        ["visible", "hidden", "missing"],
        0.5,
    )
    assert result["items"] == [
        {"bbox": [0, 0, 20, 30], "sku_id": "visible", "visible_fraction": 0.45}
    ]
    assert {
        "below_visibility_threshold",
        "missing_planned_sku",
        "unexpected_extra",
    } <= {row["reason"] for row in result["qa_flags"]}
    assert result["candidates"][-1]["top5"][0]["sku_id"] == "extra"


def test_low_confidence_geometry_and_duplicate_identity_require_review():
    boxes = [
        {"bbox": [0, 0, 20, 30], "sources": ["onnx"]},
        {"bbox": [30, 0, 65, 30], "sources": ["onnx", "florence"]},
        {"bbox": [70, 0, 100, 30], "sources": ["onnx"]},
    ]
    scores = np.asarray([[0.81, 0.3], [0.92, 0.18], [0.40, 0.32]])
    result = annotation.assign_items(boxes, scores, ["sku", "other"], ["sku"], 0.5)
    assert result["items"] == [
        {"bbox": [30, 0, 65, 30], "sku_id": "sku", "visible_fraction": None}
    ]
    assert {"duplicate_planned_sku", "low_identity_score", "visibility_unverified"} <= {
        row["reason"] for row in result["qa_flags"]
    }


def test_hidden_sku_without_candidate_keeps_reviewed_fraction_for_qa():
    result = annotation.assign_items(
        [], np.empty((0, 1)), ["hidden"], ["hidden"], 0.5, {"hidden": 0.15}
    )
    assert result["items"] == []
    assert result["qa_flags"] == [
        {
            "sku_id": "hidden",
            "reason": "below_visibility_threshold",
            "visible_fraction": 0.15,
        }
    ]
