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
    assert sampler.by_sku["chinsu-a"] == [0, 1]
    assert sampler.sku_weights["chinsu-a"] == [6.0, 1.0]
    batches = [sampler.draw() for _ in range(10)]
    assert all(
        {rows[i]["sku"] for i in batch[:4]} == {"chinsu-a", "chinsu-b"}
        for batch in batches
    )
    assert all(batch[-1] == 8 for batch in batches)


def test_pk_sampler_photoreal_boost_is_deterministic_and_preserves_batch_shape():
    from ml.autoresearch.embedder_v4_data import PKSampler

    rows = [
        {"sku": "sku-a", "source": "photoreal"},
        {"sku": "sku-a", "source": "synthetic"},
        {"sku": "sku-b", "source": "photoreal"},
        {"sku": "sku-b", "source": "synthetic"},
        {"sku": None, "source": "texture"},
    ]
    # Positional backwards compatibility defaults to photoreal_boost=6.0.
    boosted_a = PKSampler(rows, [], 2, 2, 1, 13)
    boosted_b = PKSampler(rows, [], 2, 2, 1, 13, photoreal_boost=6.0)
    unboosted = PKSampler(rows, [], 2, 2, 1, 13, photoreal_boost=1.0)
    assert boosted_a.photoreal_boost == pytest.approx(6.0)

    draws_a = [boosted_a.draw() for _ in range(200)]
    draws_b = [boosted_b.draw() for _ in range(200)]
    draws_u = [unboosted.draw() for _ in range(200)]
    assert draws_a == draws_b
    assert all(len(batch) == 5 and batch[-1] == 4 for batch in draws_a)
    assert all(
        {rows[idx]["sku"] for idx in batch[:-1]} == {"sku-a", "sku-b"}
        for batch in draws_a
    )

    photo_rate_boosted = sum(
        rows[idx]["source"] == "photoreal" for batch in draws_a for idx in batch[:-1]
    ) / (200 * 4)
    photo_rate_unboosted = sum(
        rows[idx]["source"] == "photoreal" for batch in draws_u for idx in batch[:-1]
    ) / (200 * 4)
    assert photo_rate_boosted > 0.75
    assert photo_rate_boosted > photo_rate_unboosted + 0.20


def test_prototype_margin_loss_increases_with_margin_and_handles_empty():
    torch = pytest.importorskip("torch")
    from torch.nn import functional as F

    from ml.autoresearch.embedder_v4 import calibration_loss, prototype_margin_loss

    scores = torch.tensor(
        [[0.80, 0.20], [0.50, 0.50], [0.10, 0.90]],
        dtype=torch.float32,
        requires_grad=True,
    )
    prototypes = torch.tensor([0, 1, -1])
    products = torch.tensor([True, True, False])

    loss_no_margin = prototype_margin_loss(scores, prototypes, margin=0.0, scale=24.0)
    expected_no_margin = F.cross_entropy(scores[:2] * 24.0, prototypes[:2])
    torch.testing.assert_close(loss_no_margin, expected_no_margin)

    loss_with_margin = prototype_margin_loss(scores, prototypes, margin=0.15, scale=24.0)
    margin_logits = scores[:2].detach().clone()
    margin_logits[0, 0] -= 0.15
    margin_logits[1, 1] -= 0.15
    expected_with_margin = F.cross_entropy(margin_logits * 24.0, prototypes[:2])
    torch.testing.assert_close(loss_with_margin, expected_with_margin)
    assert loss_with_margin.item() > loss_no_margin.item()

    total = loss_with_margin + calibration_loss(scores, prototypes, products)
    total.backward()
    assert torch.isfinite(scores.grad).all()

    empty_scores = torch.tensor([[0.1, 0.2]], requires_grad=True)
    empty_loss = prototype_margin_loss(
        empty_scores, torch.tensor([-1]), margin=0.15, scale=24.0
    )
    assert empty_loss.item() == 0.0
    empty_loss.backward()
    assert torch.isfinite(empty_scores.grad).all()


def test_gallery_bank_refresh_uses_live_weights_and_momentum(tmp_path):
    torch = pytest.importorskip("torch")
    from torch import nn
    from torch.nn import functional as F

    from ml.autoresearch.embedder_v4 import GalleryBank, ParameterEMA

    for name, color in (("a.png", (200, 40, 40)), ("b.png", (40, 40, 200))):
        Image.new("RGB", (32, 32), color).save(tmp_path / name)
    bank = GalleryBank(tmp_path, {"sku-a": ["a.png"], "sku-b": ["b.png"]}, batch_size=2)

    class TinyEmbedder(nn.Module):
        def __init__(self):
            super().__init__()
            self.proj = nn.Linear(3, 4, bias=False)
            with torch.no_grad():
                self.proj.weight.copy_(
                    torch.tensor(
                        [
                            [1.0, 0.0, 0.0],
                            [0.0, 1.0, 0.0],
                            [0.0, 0.0, 1.0],
                            [0.0, 0.0, 0.0],
                        ]
                    )
                )

        def forward(self, pixels):
            pooled = pixels.mean(dim=(2, 3))
            return F.normalize(self.proj(pooled), dim=-1)

    model = TinyEmbedder()
    ema = ParameterEMA(model, decay=0.99)
    device = torch.device("cpu")

    bank.refresh(model, device, momentum=0.5)
    assert model.training
    first_centroids = bank.centroids.clone()

    # Mutate live weights while keeping EMA shadow frozen at initial weights.
    with torch.no_grad():
        model.proj.weight.copy_(
            torch.tensor(
                [
                    [0.0, 1.0, 0.0],
                    [0.0, 0.0, 1.0],
                    [1.0, 0.0, 0.0],
                    [0.5, 0.5, 0.5],
                ]
            )
        )
    with torch.inference_mode():
        model.eval()
        live_raw = model(bank.inputs)
        live_centers = F.normalize(
            torch.stack([live_raw[start:end].mean(0) for start, end in bank.ranges])
        )
        model.train()

    bank.refresh(model, device, momentum=0.5)
    expected_half = F.normalize(0.5 * first_centroids + 0.5 * live_centers)
    torch.testing.assert_close(bank.centroids, expected_half)
    # Confirm EMA shadow stayed separate from live refresh.
    assert not torch.allclose(ema.shadow["proj.weight"], model.proj.weight)

    prev_centroids = bank.centroids.clone()
    bank.refresh(model, device, momentum=0.9)
    expected_high = F.normalize(0.9 * prev_centroids + 0.1 * live_centers)
    torch.testing.assert_close(bank.centroids, expected_high)

    bank.refresh(model, device, momentum=0.0)
    torch.testing.assert_close(bank.centroids, live_centers)


def test_query_effects_preserves_hue_channel_ratios():
    import random

    pytest.importorskip("torch")
    from ml.autoresearch.embedder_v4 import query_effects

    class LightingOnlyRng(random.Random):
        def __init__(self, seed):
            super().__init__(seed)
            self._inner = random.Random(seed)
            self._flags = iter((0.9, 0.9, 0.0, 0.9, 0.9))

        def random(self):
            return next(self._flags)

        def uniform(self, a, b):
            return self._inner.uniform(a, b)

    base = Image.new("RGB", (32, 32), (200, 120, 60))
    brightness_values = set()
    for seed in range(40):
        out = query_effects(base, LightingOnlyRng(seed))
        r, g, b = out.getpixel((16, 16))
        assert r > g > b > 0
        brightness_values.add(r)
        rg_drift = (r / g) / (200 / 120)
        gb_drift = (g / b) / (120 / 60)
        # Tiny white-balance jitter [0.97, 1.03] keeps channel ratios within ~6.2% (plus rounding).
        assert 0.92 <= rg_drift <= 1.09
        assert 0.92 <= gb_drift <= 1.09
    assert len(brightness_values) > 5


def test_cli_and_export_weights_selection():
    torch = pytest.importorskip("torch")
    from torch import nn

    from ml.autoresearch.embedder_v4 import ParameterEMA, parse_args, select_export_weights

    defaults = parse_args([])
    assert defaults.export_weights == "live"
    assert defaults.kd_weight == pytest.approx(0.10)
    assert defaults.bank_refresh == 50
    assert defaults.bank_momentum == pytest.approx(0.5)
    assert defaults.proto_margin == pytest.approx(0.15)
    assert defaults.proto_scale == pytest.approx(24.0)
    assert defaults.ema_decay == pytest.approx(0.99)

    custom = parse_args(
        [
            "--export-weights",
            "ema",
            "--kd-weight",
            "0.25",
            "--bank-refresh",
            "25",
            "--bank-momentum",
            "0.75",
            "--proto-margin",
            "0.0",
            "--proto-scale",
            "16.0",
            "--ema-decay",
            "0.995",
            "--steps",
            "2000",
            "--classes",
            "6",
            "--backgrounds",
            "4",
            "--embed-batch",
            "16",
            "--workers",
            "2",
            "--resume",
            "--device",
            "cpu",
        ]
    )
    assert custom.export_weights == "ema"
    assert custom.kd_weight == pytest.approx(0.25)
    assert custom.bank_refresh == 25
    assert custom.bank_momentum == pytest.approx(0.75)
    assert custom.proto_margin == pytest.approx(0.0)
    assert custom.proto_scale == pytest.approx(16.0)
    assert custom.ema_decay == pytest.approx(0.995)
    assert custom.steps == 2000
    assert custom.resume is True
    assert custom.device == "cpu"

    for bad in (
        ["--export-weights", "invalid"],
        ["--kd-weight", "-0.1"],
        ["--bank-momentum", "1.5"],
        ["--bank-refresh", "0"],
    ):
        with pytest.raises(SystemExit):
            parse_args(bad)

    layer = nn.Linear(2, 2, bias=False)
    with torch.no_grad():
        layer.weight.fill_(1.0)
    ema = ParameterEMA(layer, decay=0.99)
    with torch.no_grad():
        layer.weight.fill_(3.0)
    ema.update()
    torch.testing.assert_close(ema.shadow["weight"], torch.full((2, 2), 1.02))

    select_export_weights(ema, "live")
    torch.testing.assert_close(layer.weight, torch.full((2, 2), 3.0))

    select_export_weights(ema, "ema")
    torch.testing.assert_close(layer.weight, torch.full((2, 2), 1.02))


def test_train_refreshes_from_live_weights_and_respects_export_weights(
    tmp_path, monkeypatch
):
    import json
    from types import SimpleNamespace

    torch = pytest.importorskip("torch")
    from torch import nn
    from torch.nn import functional as F

    from ml.autoresearch import embedder_v4

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "textures").mkdir()
    Image.new("RGB", (16, 16), (128, 128, 128)).save(corpus / "textures" / "bg.png")
    Image.new("RGBA", (16, 16), (200, 80, 40, 255)).save(corpus / "ref.png")
    Image.new("RGB", (16, 16), (200, 80, 40)).save(corpus / "scene.jpg")
    dataset = {
        "enrollment": {"sku-a": ["ref.png"], "sku-b": ["ref.png"]},
        "clusters": [["sku-a", "sku-b"]],
        "rows": [
            {"path": "ref.png", "sku": "sku-a", "source": "reference"},
            {"path": "scene.jpg", "sku": "sku-a", "source": "photoreal"},
            {"path": "scene.jpg", "sku": "sku-a", "source": "synthetic"},
            {"path": "scene.jpg", "sku": "sku-b", "source": "photoreal"},
            {"path": "scene.jpg", "sku": "sku-b", "source": "synthetic"},
            {"path": "scene.jpg", "sku": None, "source": "texture"},
            {"path": "scene.jpg", "sku": None, "source": "fragment"},
        ],
    }
    (corpus / "dataset.json").write_text(json.dumps(dataset))

    class TinyModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.linear = nn.Linear(3, 8, bias=False)
            self.gate = nn.Linear(8, 1)

        def encode(self, pixels):
            pooled = pixels.mean(dim=(2, 3))
            features = F.normalize(self.linear(pooled), dim=-1)
            logits = self.gate(features).flatten()
            return features, logits, embedder_v4.gated_embedding(features, logits.sigmoid())

        def forward(self, pixels):
            return self.encode(pixels)[-1]

    class TinyTeacher(nn.Module):
        def forward(self, pixel_values):
            pooled = pixel_values.mean(dim=(2, 3))
            out = F.pad(pooled, (0, 5))
            return SimpleNamespace(pooler_output=F.normalize(out, dim=-1))

    def fake_build_model(device, pretrained=None):
        model = TinyModel().to(device)
        return model, TinyTeacher().to(device), [{"params": list(model.parameters()), "lr": 1e-1}]

    refresh_weights = []
    original_refresh = embedder_v4.GalleryBank.refresh

    def spy_refresh(self, model, device, momentum=0.5):
        refresh_weights.append(model.linear.weight.detach().clone())
        return original_refresh(self, model, device, momentum=momentum)

    exported_weights = []

    def fake_export(model, samples, output):
        exported_weights.append(model.linear.weight.detach().clone())
        return {"min_cosine": 1.0, "samples": len(samples)}

    monkeypatch.setattr(embedder_v4, "CACHE", tmp_path)
    monkeypatch.setattr(embedder_v4, "build_model", fake_build_model)
    monkeypatch.setattr(embedder_v4.GalleryBank, "refresh", spy_refresh)
    monkeypatch.setattr(embedder_v4, "export_onnx", fake_export)

    out_live = tmp_path / "train_live"
    args_live = embedder_v4.parse_args(
        [
            "--corpus",
            str(corpus),
            "--output",
            str(out_live),
            "--steps",
            "2",
            "--classes",
            "2",
            "--backgrounds",
            "1",
            "--embed-batch",
            "2",
            "--workers",
            "0",
            "--bank-refresh",
            "1",
            "--device",
            "cpu",
        ]
    )
    embedder_v4.train(args_live)

    ckpt = torch.load(out_live / "checkpoint.pt", map_location="cpu", weights_only=True)
    assert "trainable" in ckpt and "shadow" in ckpt
    assert not torch.allclose(ckpt["trainable"]["linear.weight"], ckpt["shadow"]["linear.weight"])
    # Step 1 refresh ran after step 0 optimizer update with live weights, not initial/EMA shadow.
    assert len(refresh_weights) == 2
    assert not torch.allclose(refresh_weights[1], refresh_weights[0])
    torch.testing.assert_close(exported_weights[0], ckpt["trainable"]["linear.weight"])

    out_ema = tmp_path / "train_ema"
    args_ema = embedder_v4.parse_args(
        [
            "--corpus",
            str(corpus),
            "--output",
            str(out_ema),
            "--steps",
            "2",
            "--classes",
            "2",
            "--backgrounds",
            "1",
            "--embed-batch",
            "2",
            "--workers",
            "0",
            "--bank-refresh",
            "1",
            "--export-weights",
            "ema",
            "--device",
            "cpu",
        ]
    )
    embedder_v4.train(args_ema)
    ckpt_ema = torch.load(out_ema / "checkpoint.pt", map_location="cpu", weights_only=True)
    torch.testing.assert_close(exported_weights[1], ckpt_ema["shadow"]["linear.weight"])


def test_query_occlusion_respects_remaining_product_visibility():
    from ml.autoresearch.embedder_v4_data import paste_budget

    assert paste_budget(1.0) == 0.55
    assert paste_budget(0.55) == pytest.approx(0.25)
    assert paste_budget(0.40) == 0.0
