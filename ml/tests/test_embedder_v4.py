"""Regression tests for the W1 gallery, crop, and gated embedding contracts."""

import numpy as np
import pytest
from PIL import Image


def test_reference_pixels_and_ceiling_match_locked_enrollment(tmp_path, monkeypatch):
    import json

    from ml.autoresearch import eval_harness as eh
    from ml.autoresearch.embedder_v4_data import composite, gallery_views, image_tensor

    refs = []
    for idx in range(6):
        path = f"{idx}.png"
        Image.new("RGBA", (17, 9), (idx * 30, 20, 30, 127)).save(tmp_path / path)
        refs.append(
            {
                "sku_id": "sku",
                "cutout_path": path,
                "raw_path": path,
                "source": "procedural_fallback" if idx == 0 else "photo",
            }
        )
    (tmp_path / "references_index.json").write_text(json.dumps({"references": refs}))
    captured = []

    def embed(_session, images, _cfg):
        captured.extend(images)
        return np.ones((len(images), 2)), 0

    monkeypatch.setattr(eh, "_embed", embed)
    expected, _ = eh._enroll(None, tmp_path, ["sku"], {})
    by_sku, all_refs = gallery_views(tmp_path, ["sku"])
    assert len(all_refs) == 6
    assert len(by_sku["sku"]) == len(expected["sku"]) == 4
    for path, image in zip(by_sku["sku"], captured, strict=True):
        np.testing.assert_array_equal(
            image_tensor(composite(Image.open(path))), image_tensor(image)
        )
    np.testing.assert_allclose(
        image_tensor(captured[0])[:, 0, 0], 128 / 127.5 - 1, atol=1e-7
    )


def test_external_brand_sku_phash_and_family_filters_fail_closed():
    from ml.autoresearch.embedder_v4_data import external_allowed, perceptual_hash

    pixels = np.tile(np.arange(32, dtype=np.uint8) * 8, (32, 1))
    fingerprint = perceptual_hash(Image.fromarray(pixels))
    manifest = {
        "unseen_skus": ["7up-can"],
        "splits": {
            "val_dev": {"family_ids": ["held"]},
            "locked_test": {"family_ids": []},
            "unseen_index_test": {"family_ids": ["unseen-family"]},
        },
    }
    clean = {"brand": "Fanta", "original_label": "Orange", "id": "orange"}
    args = manifest, {"7up"}, [fingerprint]
    assert external_allowed(clean, fingerprint ^ 0xFFFF, *args)
    assert not external_allowed(clean, fingerprint ^ 1, *args)
    assert not external_allowed(clean | {"brand": "7 Up"}, fingerprint ^ 0xFFFF, *args)
    assert not external_allowed(clean | {"brand": ""}, fingerprint ^ 0xFFFF, *args)
    assert not external_allowed(
        clean | {"sku_id": "7up-can"}, fingerprint ^ 0xFFFF, *args
    )
    with pytest.raises(AssertionError, match="unseen-family"):
        external_allowed(
            clean | {"family_id": "unseen-family"}, fingerprint ^ 0xFFFF, *args
        )


def test_negative_boxes_cover_fragments_merges_and_true_background():
    from ml.autoresearch.embedder_v4_data import negative_kind

    truth = [[0, 0, 10, 10], [20, 0, 30, 10], [40, 0, 50, 10]]
    assert negative_kind([0, 0, 30, 10], truth) == "merged"
    assert negative_kind([0, 0, 3, 8], truth) == "fragment"
    assert negative_kind([0, 0, 9, 10], truth) is None
    assert negative_kind([12, 1, 19, 8], truth) == "detector_fp"
    assert negative_kind([0, 0, 30, 10], [[0, 0, 10, 10], [29, 0, 39, 10]]) is None


def test_phase3_supports_requested_occlusion(tmp_path, monkeypatch):
    from ml.autoresearch import synth_scene_generator as synth

    monkeypatch.setattr(synth, "load_references", lambda *a: {"sku": []})
    monkeypatch.setattr(synth, "choose_backgrounds", lambda *a: ([], False))
    with pytest.raises(IndexError):
        synth.generate_scenes({"max_occlusion": 0.55}, 1, 1, tmp_path, tmp_path, {})


def test_gated_output_preserves_product_cosine_and_rejects_background():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.embedder_v4 import gated_embedding

    product = gated_embedding(torch.tensor([[3.0, 4.0], [0.0, 1.0]]), torch.ones(2))
    null = gated_embedding(torch.tensor([[3.0, 4.0]]), torch.zeros(1))
    torch.testing.assert_close(
        product, torch.tensor([[0.6, 0.8, 0.0], [0.0, 1.0, 0.0]])
    )
    torch.testing.assert_close(null @ product.T, torch.zeros(1, 2))
    torch.testing.assert_close(null.norm(dim=1), torch.ones(1))


def test_calibration_uses_own_hardest_other_and_background_hinges():
    torch = pytest.importorskip("torch")
    from ml.autoresearch.embedder_v4 import calibration_loss

    scores = torch.tensor([[0.40, 0.60], [0.05, 0.30]])
    assert calibration_loss(
        scores, torch.tensor([0, -1]), torch.tensor([True, False])
    ).item() == pytest.approx(0.65)


def test_pk_draw_keeps_configured_lookalikes_and_oversamples_photos():
    from ml.autoresearch.embedder_v4_data import PKSampler

    rows = [
        {"sku": sku, "source": source}
        for sku in ("chinsu-a", "chinsu-b", "other", "world:a")
        for source in ("photoreal", "synthetic")
    ] + [{"sku": None, "source": "texture"}]
    sampler = PKSampler(rows, [("chinsu-a", "chinsu-b")], 2, 2, 1, 7)
    assert sampler.by_sku["chinsu-a"] == [0, 0, 0, 0, 1]
    batches = [sampler.draw() for _ in range(10)]
    assert all(
        {rows[i]["sku"] for i in batch[:4]} == {"chinsu-a", "chinsu-b"}
        for batch in batches
    )
    assert all(batch[-1] == 8 for batch in batches)


def test_query_occlusion_respects_remaining_product_visibility():
    from ml.autoresearch.embedder_v4_data import paste_budget

    assert paste_budget(1.0) == 0.55
    assert paste_budget(0.55) == pytest.approx(0.25)
    assert paste_budget(0.40) == 0.0
