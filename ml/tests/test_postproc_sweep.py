import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh, postproc_sweep as sweep


class Detector:
    def __init__(self, rows):
        self.rows = rows

    def get_inputs(self):
        return [SimpleNamespace(name="x", shape=(1, 3, 100, 100), type="tensor(float)")]

    def run(self, _outputs, _inputs):
        return [self.rows[None]]


@pytest.mark.parametrize("fmt,rows", [
    ("raw_xywh", [[25, 20, 24, 28, .8], [26, 20, 24, 28, .8], [60, 60, 22, 22, .05]]),
    ("xyxy", [[13, 6, 37, 34, .8, 0], [14, 6, 38, 34, .8, 0], [49, 49, 71, 71, .05, 0]]),
])
def test_cached_detections_match_locked_harness(fmt, rows):
    model = Detector(np.array(rows, dtype=np.float32).T)
    image = Image.new("RGB", (90, 74))
    cfg = eh.load_config(None) | {"detector_format": fmt, "detector_conf": .04}
    boxes, scores, _ = sweep.detect_all(model, image, cfg)
    for conf, iou, limit, side in [(.04, .45, 64, 12), (.1, .98, 2, 12), (.7, .98, 1, 12), (.04, .45, 64, 22)]:
        variant = cfg | {"detector_conf": conf, "detector_nms_iou": iou, "max_detections": limit, "min_box_side": side}
        kept = sweep.select(boxes, scores, variant)
        expected, _ = eh._detect(model, image, variant)
        np.testing.assert_array_equal(boxes[kept], expected)
    np.testing.assert_allclose(scores[sweep.select(boxes, scores, cfg)], [.8, .05])


def test_detection_cache_does_not_truncate_before_nms():
    rows = np.tile([25, 25, 20, 20, .9], (301, 1)).tolist() + [[60, 60, 20, 20, .8]]
    model = Detector(np.array(rows, dtype=np.float32))
    image = Image.new("RGB", (100, 100))
    cfg = eh.load_config(None)
    boxes, scores, _ = sweep.detect_all(model, image, cfg)
    np.testing.assert_array_equal(boxes[sweep.select(boxes, scores, cfg)], eh._detect(model, image, cfg)[0])


def test_multicrop_reuses_individual_embeddings_and_matches_harness(monkeypatch):
    batches = []

    def embed(_model, crops, cfg):
        batches.extend((crop.size, cfg["embedder_letterbox"]) for crop in crops)
        vectors = [[crop.width, crop.height * (1 if cfg["embedder_letterbox"] else 2)] for crop in crops]
        return eh._normalize(np.array(vectors, dtype=np.float32)), 0.0

    monkeypatch.setattr(eh, "_embed", embed)
    cfg = eh.load_config(None)
    image = Image.new("RGB", (100, 100))
    boxes = np.array([[20, 20, 60, 40], [30, 20, 60, 50]])
    for letterbox in (True, False):
        cfg["embedder_letterbox"] = letterbox
        batches.clear()
        cache = sweep.embed_pads(None, image, boxes, [0, .05, .08], cfg)
        assert len(batches) == 6
        for pads in [[0], [.05, 0], [0, .08]]:
            actual = sweep.combine_pads(cache, pads)
            expected, _ = eh._embed_boxes(None, image, boxes, cfg | {"crop_pads": pads})
            np.testing.assert_array_equal(actual, expected)


def test_grid_covers_locked_knobs_and_preserves_base():
    base = eh.load_config(None) | {"detector_conf": .225, "min_box_side": 18, "crop_pads": [.12]}
    configs = sweep.config_grid(base)
    assert base in configs
    for key in ("detector_conf", "detector_nms_iou", "background_threshold", "crop_pads", "rerank_top_k",
                "rerank_weight", "embedder_letterbox", "min_box_side", "max_detections"):
        assert len({repr(cfg[key]) for cfg in configs}) > 1
    assert any(cfg["crop_pads"] == [0, .05] for cfg in configs)
    assert all(0 <= p <= .5 for cfg in configs for p in cfg["crop_pads"])


def test_grid_keeps_embedder_calibration_trials():
    base = eh.load_config(None) | {"embedder_size": 256}
    configs = sweep.config_grid(base)
    assert base | {"detector_conf": .35, "detector_nms_iou": .55, "crop_pads": [0.],
                   "background_threshold": .90, "rerank_top_k": 5, "rerank_weight": .75} in configs


def test_sweep_scores_match_locked_split(monkeypatch):
    image = Image.new("RGB", (100, 100))
    rows = [{"items": [{"sku_id": "a", "bbox": [15, 15, 35, 35]}]}]
    detector = Detector(np.array([[25, 25, 20, 20, .9], [70, 70, 14, 14, .3]], dtype=np.float32))
    cfg = eh.load_config(None)
    gallery = eh.Gallery({"a": np.array([[1., 0.]]), "b": np.array([[0., 1.]])})
    monkeypatch.setattr(eh, "read_scene", lambda *_: image)
    monkeypatch.setattr(
        eh, "_embed",
        lambda _model, crops, cfg: (
            eh._normalize(np.array([[crop.width, crop.height if cfg["embedder_letterbox"] else 0.]
                                    for crop in crops], dtype=np.float32)), 0.0
        ),
    )
    configs = [
        cfg | {"crop_pads": [0, .05], "rerank_top_k": 2, "rerank_weight": .5},
        cfg | {"detector_conf": .4, "embedder_letterbox": False, "background_threshold": .8},
    ]
    scored = sweep.sweep_split(rows, None, detector, None, {True: gallery, False: gallery}, configs)
    for actual, variant in zip(scored, configs, strict=True):
        expected, _, _ = eh._evaluate_split(rows, None, detector, None, gallery, variant)
        assert actual.keys() == expected.keys() - {"per_basket_size"}
        assert actual["latency_ms_5crop_est"] >= 0
        assert {key: actual[key] for key in actual if key != "latency_ms_5crop_est"} == {
            key: expected[key] for key in actual if key != "latency_ms_5crop_est"
        }
