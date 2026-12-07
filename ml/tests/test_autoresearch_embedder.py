import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness, postproc_sweep, train_iteration


def test_sweep_cache_uses_candidate_preprocessing(tmp_path, monkeypatch):
    ort = pytest.importorskip("onnxruntime")
    config = tmp_path / "config.json"
    config.write_text('{"embedder_size": 256, "embedder_mean": [0.2, 0.3, 0.4]}')
    cfg = eval_harness.load_config(config)
    monkeypatch.setattr(eval_harness, "verify_integrity", lambda *args: {"seen_skus": ["a"]})
    monkeypatch.setattr(eval_harness, "load_split", lambda *args: [])
    monkeypatch.setattr(ort, "InferenceSession", lambda *args, **kwargs: object())

    def enroll(session, gallery, skus, candidate):
        assert candidate["embedder_size"] == 256
        assert candidate["embedder_mean"] == [0.2, 0.3, 0.4]
        return {}, ""

    monkeypatch.setattr(eval_harness, "_enroll", enroll)
    args = SimpleNamespace(benchmark_root=tmp_path, detector="det.onnx", embedder="emb.onnx", gallery=tmp_path)
    postproc_sweep.build_cache(args, cfg)


def test_pk_batches_pack_siblings_and_mix_reference_with_scene_views():
    pytest.importorskip("torch")
    from ml.train.run_v3_embedder import BrandFamilyPKSampler

    rows = [
        {"sku_id": sku, "source": source, "lookalike_group": group, "weight": 1.0}
        for sku, group, sources in (
            ("a", "sibling", ["reference", "reference", "cutpaste", "photoreal"]),
            ("b", "sibling", ["reference", "cutpaste", "cutpaste"]),
            ("c", "", ["reference", "reference"]),
            ("d", "", ["cutpaste"]),
        )
        for source in sources
    ]
    samplers = [BrandFamilyPKSampler(rows, 3, 4, 8, seed=42, reference_views=2) for _ in range(2)]
    batches = list(samplers[0])
    assert batches == list(samplers[1])
    for batch in batches:
        counts = Counter(rows[i]["sku_id"] for i in batch)
        assert len(counts) == 3 and set(counts.values()) == {4}
        assert counts["a"] == counts["b"] == 4
        assert set(i for i in batch if rows[i]["sku_id"] == "a") == {0, 1, 2, 3}
        assert set(i for i in batch if rows[i]["sku_id"] == "b") == {4, 5, 6}


def test_backbone_loader_checks_resolution_and_uses_model_embedding_width(monkeypatch):
    torch = pytest.importorskip("torch")
    from ml.train import run_v3_embedder

    vision = SimpleNamespace(config=SimpleNamespace(image_size=256, hidden_size=768))
    model = SimpleNamespace(vision_model=SimpleNamespace(config=vision.config))
    monkeypatch.setattr(run_v3_embedder, "build_siglip2_v3_model", lambda **kwargs: (model, [], True))
    config = dict(backbone="google/siglip2-base-patch16-256", side=256, lora_rank=8,
                  lora_alpha=16, unfreeze_last2=False, lora_lr=0.001, head_lr=0.001, block_lr=0.001)
    assert train_iteration.build_embedder(config, torch.device("cpu")) == (model, [], 768)
    with pytest.raises(ValueError, match="256"):
        train_iteration.build_embedder(config | {"side": 224}, torch.device("cpu"))
    with pytest.raises(ValueError, match="backbone"):
        train_iteration.build_embedder(config | {"backbone": "private/checkpoint"}, torch.device("cpu"))


def test_metric_embedder_export_passes_locked_harness_with_multiple_crops(tmp_path):
    torch = pytest.importorskip("torch")
    ort = pytest.importorskip("onnxruntime")
    pytest.importorskip("onnx")

    model = torch.nn.AdaptiveAvgPool2d(1)
    model = torch.nn.Sequential(model, torch.nn.Flatten(1))
    image_path = tmp_path / "crop.png"
    image = Image.new("RGB", (12, 8), (255, 0, 64))
    image.save(image_path)
    output = train_iteration.export_iteration_embedder(
        model, [{"_abs_path": str(image_path)}], tmp_path, {"side": 16}, 3
    )
    cfg = eval_harness.load_config(tmp_path / "embedding_config.json")
    assert cfg["embedder_size"] == 16
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    session = ort.InferenceSession(str(output), options, providers=["CPUExecutionProvider"])
    vectors, _ = eval_harness._embed(session, [image] * 3, cfg)
    assert vectors.shape == (3, 3)
    norms = torch.linalg.vector_norm(torch.from_numpy(vectors), dim=1)
    torch.testing.assert_close(norms, torch.ones(3))
