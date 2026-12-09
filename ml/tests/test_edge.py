import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ml" / "autoresearch"))
sys.path.insert(0, str(ROOT / "ml" / "edge"))

import edge_bench
import make_fixture

EDGE = ROOT / "ml" / "edge"


def test_bench_stats_percentiles():
    stats = edge_bench._stats([float(v) for v in range(1, 101)])
    assert stats["min_ms"] == 1.0
    assert stats["p50_ms"] == 50.5
    assert stats["p95_ms"] == 95.0
    assert stats["max_ms"] == 100.0


def test_fixture_synthetic_images_are_reproducible():
    solid = make_fixture.synthetic({"kind": "solid", "width": 3, "height": 2, "rgb": [155, 85, 130]})
    assert solid.size == (3, 2) and solid.getpixel((2, 1)) == (155, 85, 130)
    gradient = np.asarray(make_fixture.synthetic({"kind": "gradient", "width": 320, "height": 200, "b": 64}))
    assert gradient.shape == (200, 320, 3)
    assert tuple(gradient[0, 0]) == (0, 0, 64)
    assert tuple(gradient[199, 319]) == (255, 255, 64)
    assert gradient[10, 160, 0] == 160 * 255 // 319


def test_models_json_follows_backend_contract():
    card = json.loads((EDGE / "models.json").read_text())
    assert set(card) >= {"version", "hf_revision", "detector", "embedder"}
    assert len(card["hf_revision"]) == 40
    detector_keys = {"id", "path", "sha256", "input_side", "letterbox_fill", "mean", "std", "conf",
                     "nms_iou", "max_detections", "output_layout"}
    embedder_keys = {"id", "path", "sha256", "input_side", "letterbox_fill", "mean", "std", "output_dim"}
    assert set(card["detector"]) == detector_keys
    assert set(card["embedder"]) - {"thresholds"} == embedder_keys
    thresholds = card["embedder"].get("thresholds", {})
    assert set(thresholds) <= {"system1_high", "system1_margin", "match", "margin"}
    assert all(0 <= value <= 1 for value in thresholds.values())
    assert card["detector"]["output_layout"] in ("xyxy_score_cls", "xyxy_score")
    assert card["embedder"]["output_dim"] == 768
    assert card["embedder"]["letterbox_fill"] == [round(v * 255) for v in card["embedder"]["mean"]]
    for role in ("detector", "embedder"):
        assert "/" not in card[role]["path"] and len(card[role]["sha256"]) == 64


def test_parity_fixture_matches_card():
    card = json.loads((EDGE / "models.json").read_text())
    fixture = json.loads((EDGE / "fixtures" / f"{card['version']}-reference.json").read_text())
    assert fixture["embedder"]["sha256"] == card["embedder"]["sha256"]
    assert fixture["min_cosine"] >= 0.999
    assert {case["source"] for case in fixture["cases"]} == {"synthetic", "gallery_v2"}
    for case in fixture["cases"]:
        vector = np.asarray(case["embedding"])
        assert vector.shape == (card["embedder"]["output_dim"],)
        assert abs(np.linalg.norm(vector) - 1) < 1e-4
