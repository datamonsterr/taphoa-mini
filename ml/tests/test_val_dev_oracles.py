import numpy as np

from ml.autoresearch import val_dev_oracles as oracle


def test_error_cohort_and_fp_audit_follow_existing_error_taxonomy():
    truth = [
        {"sku_id": "good", "bbox": [0, 0, 20, 20]},
        {"sku_id": "none", "bbox": [30, 0, 50, 20]},
        {"sku_id": "poor", "bbox": [60, 0, 80, 20]},
        {"sku_id": "rejected", "bbox": [90, 0, 110, 20]},
    ]
    boxes = np.array(
        [[0, 0, 20, 20], [75, 0, 95, 20], [0, 35, 20, 55], [90, 0, 110, 20]]
    )
    misses, false_positives = oracle.audit_scene(
        "scene",
        truth,
        boxes,
        [
            (["good"], 0.82),
            (["poor"], 0.75),
            (["none"], 0.56),
            (["rejected"], 0.41),
        ],
        0.5,
    )
    assert [(row["sku_id"], row["cause"]) for row in misses] == [
        ("none", "no_overlapping_detector_candidate"),
        ("poor", "poor_localization"),
    ]
    assert [
        (row["scene_id"], row["cause"], row["bbox"]) for row in false_positives
    ] == [
        ("scene", "poor_localization", [75, 0, 95, 20]),
        ("scene", "background_candidate", [0, 35, 20, 55]),
    ]


def test_candidate_recall_counts_any_candidate_even_if_shared_with_another_label():
    truth = np.array([[0, 0, 20, 20], [5, 0, 25, 20], [80, 80, 90, 90]])
    candidates = np.array([[2, 0, 22, 20], [80, 80, 85, 85]])
    assert oracle.best_ious(candidates, truth).tolist() == [18 / 22, 17 / 23, 0.25]
    assert oracle.best_ious(candidates[:0], truth).tolist() == [0, 0, 0]


def test_background_distribution_includes_candidates_below_rejection_gate():
    truth = np.array([[0, 0, 20, 20]])
    boxes = np.array([[0, 0, 20, 20], [30, 0, 40, 20], [50, 0, 60, 20]])
    assert oracle.background_scores(
        truth, boxes, [(["seen"], 0.9), (["seen"], 0.58), (["seen"], 0.21)]
    ) == [0.58, 0.21]
