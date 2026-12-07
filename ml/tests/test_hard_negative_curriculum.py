from collections import Counter
from random import Random

import numpy as np
import pytest
from PIL import Image


def test_analysis_accounts_for_each_error_without_exporting_scene_data():
    from ml.autoresearch.diagnose_val_errors import ValErrors

    items = [
        {"sku_id": "a", "bbox": (10, 10, 30, 30)},
        {"sku_id": "b", "bbox": (50, 10, 55, 30)},
    ]
    detections = [
        {"bbox": (10, 10, 30, 30), "ranked_skus": ["c", "a"], "accepted": True},
        {"bbox": (11, 11, 29, 29), "ranked_skus": ["a"], "accepted": True},
        {"bbox": (50, 10, 55, 30), "ranked_skus": ["b"], "accepted": False},
        {"bbox": (70, 70, 80, 80), "ranked_skus": ["c"], "accepted": True},
    ]
    errors = ValErrors(categories={"a": "drinks", "b": "soap"})
    errors.add(items, detections, (100, 100), background="counter", angle=55)
    report = errors.report()
    assert report["fn"]["cause"] == {"background_rejected": 1}
    assert report["fn"]["category"] == {"soap": 1}
    assert report["fn"]["relative_area"] == {"under_2pct": 1}
    assert report["fp"]["cause"] == {"duplicate": 1, "background_candidate": 1}
    assert report["identity"]["top5"] == {"gt_in_top5": 1}
    assert report["top_confusion_pairs"] == [
        {"truth": "a", "predicted": "c", "count": 1, "gt_in_top5": 1},
    ]
    assert report["confusion_pair_profiles"][0]["box_fit"] == {"close": 1}
    assert "bbox" not in str(report)


def test_errors_distinguish_split_and_merged_boxes():
    from ml.autoresearch.diagnose_val_errors import ValErrors

    def detection(box):
        return {"bbox": box, "ranked_skus": ["a"], "accepted": True}

    items = [
        {"sku_id": "a", "bbox": (10, 10, 30, 30)},
        {"sku_id": "b", "bbox": (35, 10, 55, 30)},
        {"sku_id": "c", "bbox": (70, 10, 90, 30)},
    ]
    errors = ValErrors(categories={})
    errors.add(
        items,
        [
            detection((10, 10, 55, 30)),
            detection((70, 10, 80, 30)),
            detection((80, 10, 90, 30)),
        ],
        (100, 100),
        background="counter",
        angle=55,
    )
    report = errors.report()
    assert report["fp"]["cause"] == {"merge_candidate": 1, "split_candidate": 1}
    assert report["identity"]["top5"] == {"gt_missing_top5": 1}


def test_confusions_accept_only_seen_skus_and_collapse_reverse_pairs():
    from ml.autoresearch.hard_negative_curriculum import seen_confusion_pairs

    assert seen_confusion_pairs(
        [["b", "a"], ["a", "b"], ["a", "c"]], {"a", "b", "c"}
    ) == [
        ("a", "b"),
        ("a", "c"),
    ]
    with pytest.raises(ValueError, match="seen"):
        seen_confusion_pairs([["a", "unseen"]], {"a", "b"})


def test_pk_sampler_packs_a_complete_pair_and_samples_background_separately():
    pytest.importorskip("torch")
    from ml.train.run_v3_embedder import BrandFamilyPKSampler

    rows = [{"sku_id": sku, "weight": 1.0} for sku in "aabbccdd"]
    sampler = BrandFamilyPKSampler(
        rows,
        p_classes=3,
        k_instances=2,
        batches_per_epoch=20,
        background_indices=[8, 9],
        background_per_batch=2,
    )
    sampler.update_confused_pairs([("a", "b"), ("c", "d")])
    for batch in sampler:
        classes = Counter(rows[i]["sku_id"] for i in batch[:6])
        assert len(classes) == 3 and set(classes.values()) == {2}
        assert {8, 9} == set(batch[6:])
        assert ({"a", "b"} <= classes.keys()) ^ ({"c", "d"} <= classes.keys())


def test_crop_curriculum_trims_and_keeps_actual_neighbor_pixels():
    from ml.autoresearch.hard_negative_curriculum import detector_crop

    image = Image.new("RGB", (100, 100), "blue")
    image.paste("red", (20, 20, 80, 80))
    box = (20, 20, 80, 80)
    tight = detector_crop(image, box, "tight", Random(7))
    partial = detector_crop(image, box, "partial", Random(7))
    loose = detector_crop(image, box, "context", Random(7))
    assert tight.size == (60, 60)
    assert 0.60 <= partial.width * partial.height / 3600 <= 0.85
    assert {tuple(pixel) for pixel in np.asarray(loose).reshape(-1, 3)} == {
        (0, 0, 255),
        (255, 0, 0),
    }
    assert detector_crop(image, (0, 0, 1, 1), "context", Random(7)).width > 0


def test_background_hinge_pushes_only_hard_backgrounds():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.hard_negative_curriculum import background_push_loss

    products = torch.tensor([[1.0, 0.0]], requires_grad=True)
    backgrounds = torch.tensor([[0.8, 0.6], [0.1, 0.995]], requires_grad=True)
    loss = background_push_loss(backgrounds, products, margin=0.5)
    assert loss.item() == pytest.approx(0.045)
    loss.backward()
    assert backgrounds.grad[:, 0].tolist() == pytest.approx([0.3, 0.0])
    assert products.grad is None
