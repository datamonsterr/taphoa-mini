import json
import random
import sys
import types
from pathlib import Path

import numpy as np
import pytest
import yaml
from PIL import Image, ImageDraw

from ml.autoresearch import synth_scene_generator as generator
from ml.autoresearch.synth_scene_generator import (
    EFFECT_NAMES,
    effects,
    generate,
    load_cutout,
    passes_occlusion,
    unseen_skus,
    visible_fraction,
    yolo_label,
)


def fixture_inputs(tmp_path: Path) -> tuple[Path, Path]:
    refs = tmp_path / "refs"
    raw_dir = refs / "raw" / "seen-sku"
    raw_dir.mkdir(parents=True)
    Image.new("RGB", (64, 64), (150, 115, 80)).save(tmp_path / "backgrounds.jpg")
    cutout = Image.new("RGBA", (20, 36), (0, 0, 0, 0))
    ImageDraw.Draw(cutout).rounded_rectangle((2, 1, 18, 35), radius=3, fill=(210, 35, 40, 255))
    cutout.save(raw_dir / "item.png")
    (refs / "references_index.json").write_text(json.dumps({
        "references": [{"sku_id": "seen-sku", "source": "fixture", "raw_path": "raw/seen-sku/item.png"}]
    }))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"unseen_skus": ["unseen-sku"]}))
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"synthesis": {
        "references_dir": str(refs), "background_dir": str(tmp_path), "split_manifest": str(manifest),
        "img_width": 96, "img_height": 72, "min_items": 1, "max_items": 3,
        "lying_prob": .5, "effects": {"jpeg": True, "sensor_noise": True},
    }}))
    return config, manifest


def test_same_seed_produces_identical_image_and_label_bytes(tmp_path):
    config, _ = fixture_inputs(tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    generate(config, 17, 4, a)
    generate(config, 17, 4, b)
    for p in sorted((a / "images").glob("*")):
        assert p.read_bytes() == (b / "images" / p.name).read_bytes()
    for p in sorted((a / "labels").glob("*")):
        assert p.read_bytes() == (b / "labels" / p.name).read_bytes()


def test_hard_scenes_include_dense_products_and_zero_product_clutter(tmp_path):
    config, _ = fixture_inputs(tmp_path)
    data = yaml.safe_load(config.read_text())
    data["synthesis"].update({
        "min_items": 3, "max_items": 6, "empty_scenes": 4, "small_item_probability": 1.0,
    })
    config.write_text(yaml.safe_dump(data))
    output = tmp_path / "hard"
    scenes = generate(config, 17, 8, output)
    assert {len(scene["items"]) for scene in scenes[:4]} == {3, 4, 5, 6}
    assert all(item["small_scale"] for scene in scenes[:4] for item in scene["items"])
    assert {scene["distractors"][0]["kind"] for scene in scenes[4:]} == {
        "bag", "banknote", "hand", "receipt",
    }
    for scene in scenes[4:]:
        assert not scene["items"]
        assert (output / scene["labels"]).read_text() == ""
        x1, y1, x2, y2 = scene["distractors"][0]["bbox"]
        assert 0 <= x1 < x2 <= 96 and 0 <= y1 < y2 <= 72


def test_seeded_catalog_batch_preserves_diversity_visibility_and_exact_output(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    manifest = repo / "ml/autoresearch/benchmark_manifest.json"
    split = json.loads(manifest.read_text())
    refs = tmp_path / "references"
    refs.mkdir()
    rows = []
    for i, sku in enumerate(split["seen_skus"] + split["unseen_skus"]):
        name = f"ref_{i:02}.png"
        cutout = Image.new("RGBA", (28 + i % 14, 53))
        ImageDraw.Draw(cutout).rounded_rectangle((1, 2, cutout.width - 2, 50), radius=5,
                                                fill=(i * 2, 245 - i * 2, 150, 255))
        cutout.save(refs / name)
        source = "procedural_fallback" if i % 3 == 0 else "fixture"
        rows.append({"sku_id": sku, "source": source, "raw_path": name, "cutout_path": name})
    (refs / "references_index.json").write_text(json.dumps({"references": rows}))
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"synthesis": {
        "references_dir": str(refs), "split_manifest": str(manifest),
        "background_cache_dir": str(tmp_path / "textures"), "img_width": 144, "img_height": 108,
    }}))
    a, b = tmp_path / "a", tmp_path / "b"
    scenes = generate(config, 42, 50, a)
    assert len(scenes) == 50
    items = [item for scene in scenes for item in scene["items"]]
    distinct = {item["sku_id"] for item in items}
    assert len(distinct) >= 30
    assert len(items) / len(scenes) >= 2.5
    assert distinct <= set(split["seen_skus"])
    assert not distinct.intersection(split["unseen_skus"])
    assert {len(scene["items"]) for scene in scenes} == set(range(1, 7))
    assert {scene["surface"] for scene in scenes} == {"wood", "tile", "cloth", "tray"}
    assert {item["pose"] for item in items} == {"lying", "tilted"}
    assert any(item["stacked"] and item["occlusion"] > 0 for item in items)
    assert any(item["source"] == "procedural_fallback" for item in items)
    assert any(scene["lookalike_pair"] for scene in scenes)
    assert any(prop["foreground"] for scene in scenes for prop in scene["distractors"])
    for scene in scenes:
        labels = []
        for item in scene["items"]:
            x0, y0, x1, y1 = item["bbox"]
            assert 0 <= x0 < x1 <= 144 and 0 <= y0 < y1 <= 108
            assert 0 <= item["occlusion"] <= 0.40
            labels.append(yolo_label((x0, y0, x1, y1), 144, 108))
        assert (a / scene["labels"]).read_text().splitlines() == labels
    assert generate(config, 42, 50, b) == scenes
    for path in a.rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (b / path.relative_to(a)).read_bytes()


def test_camera_effect_switches_are_independent():
    image = Image.new("RGB", (180, 130), (110, 110, 110))
    ImageDraw.Draw(image).rectangle((40, 20, 120, 80), fill=(225, 140, 65))
    disabled = dict.fromkeys(EFFECT_NAMES, False)
    for effect in EFFECT_NAMES:
        for seed in range(50):
            _, enabled, _ = effects(image, disabled | {effect: True}, random.Random(seed))
            if effect in enabled:
                break
        assert enabled == [effect]
        enabled_image, _, quality = effects(image, disabled | {effect: True}, random.Random(seed))
        plain, applied, _ = effects(image, disabled, random.Random(seed))
        assert applied == [] and plain.tobytes() == image.tobytes()
        if effect == "jpeg":
            assert 30 <= quality <= 67
        else:
            assert quality is None and enabled_image.tobytes() != plain.tobytes()


def test_yolo_box_excludes_pixels_occluded_by_other_items_and_unlabeled_clutter(tmp_path, monkeypatch):
    config, _ = fixture_inputs(tmp_path)
    cfg = yaml.safe_load(config.read_text())
    cfg["synthesis"].update(min_items=2, max_items=2, distractor_prob=1, foreground_distractor_prob=1)
    config.write_text(yaml.safe_dump(cfg))

    def layer(name, x, width):
        image = Image.new("RGBA", (width, 20), (240, 60, 20, 255))
        return generator.layer_at(image, np.ones((20, width), dtype=bool), x, 10, (96, 72), name, "", "fixture")

    monkeypatch.setattr(generator, "place_products", lambda *_: [layer("back", 10, 20), layer("front", 26, 20)])
    monkeypatch.setattr(generator, "place_distractor", lambda *_: layer("receipt", 10, 3))
    out = tmp_path / "out"
    scene, = generate(config, 7, 1, out)
    assert scene["items"][0]["occlusion"] == .35
    assert (out / scene["labels"]).read_text().splitlines() == [
        yolo_label((13, 10, 26, 30), 96, 72), yolo_label((26, 10, 46, 30), 96, 72),
    ]


def test_labels_are_normalized_and_inside_bounds(tmp_path):
    config, _ = fixture_inputs(tmp_path)
    out = tmp_path / "out"
    generate(config, 2, 5, out)
    for label in (out / "labels").glob("*.txt"):
        for line in label.read_text().splitlines():
            cls, *values = map(float, line.split())
            xc, yc, width, height = values
            assert cls == 0
            assert 0 <= xc - width / 2 < xc + width / 2 <= 1
            assert 0 <= yc - height / 2 < yc + height / 2 <= 1


def test_unseen_skus_are_never_generated(tmp_path):
    config, manifest = fixture_inputs(tmp_path)
    assert unseen_skus(manifest) == {"unseen-sku"}
    generate(config, 3, 8, tmp_path / "out")
    assert {row["sku_id"] for row in json.loads((tmp_path / "out/metadata.json").read_text())["scenes"] for row in row["items"]} <= {"seen-sku"}
    refs = json.loads((tmp_path / "refs/references_index.json").read_text())
    refs["references"].append({"sku_id": "unseen-sku", "source": "fixture", "raw_path": "raw/unseen-sku/item.jpg"})
    (tmp_path / "refs/references_index.json").write_text(json.dumps(refs))
    assert generate(config, 3, 1, tmp_path / "reject")[0]["items"]
    assert all(item["sku_id"] != "unseen-sku" for item in json.loads((tmp_path / "reject/metadata.json").read_text())["scenes"][0]["items"])


def test_occlusion_rule_flags_more_than_forty_percent():
    base = np.ones((10, 10), dtype=bool)
    later = np.zeros((10, 10), dtype=bool)
    later[:, :4] = True
    assert visible_fraction(base, [later]) == .6
    assert passes_occlusion(base, [later])
    later[:, :5] = True
    assert visible_fraction(base, [later]) == .5
    assert not passes_occlusion(base, [later])


def test_label_rejects_out_of_bounds_box():
    with pytest.raises(ValueError, match="outside image bounds"):
        yolo_label((-1, 0, 2, 2), 10, 10)


def test_load_cutout_uses_cpu_matting_model_and_preserves_soft_alpha(tmp_path, monkeypatch):
    source = tmp_path / "opaque.png"
    Image.new("RGB", (32, 32), (120, 80, 60)).save(source)
    calls = {}

    def new_session(model, providers):
        calls["session"] = (model, providers)
        return object()

    def remove(image, **kwargs):
        calls["remove"] = kwargs
        result = image.convert("RGBA")
        result.putalpha(Image.linear_gradient("L").resize(image.size))
        return result

    monkeypatch.setitem(sys.modules, "rembg", types.SimpleNamespace(new_session=new_session, remove=remove))
    cutout, _ = load_cutout(source, matting={"model": "birefnet-general-lite", "alpha_matting": False,
                                            "cache_dir": str(tmp_path / "matting")})

    assert calls["session"] == ("birefnet-general-lite", ["CPUExecutionProvider"])
    assert calls["remove"]["alpha_matting"] is False
    assert calls["remove"]["post_process_mask"] is False
    assert calls["remove"]["decontaminate"] is True
    assert cutout.getchannel("A").getextrema()[0] < cutout.getchannel("A").getextrema()[1]


def test_generation_accepts_sixty_five_percent_max_occlusion(tmp_path):
    config, _ = fixture_inputs(tmp_path)
    data = yaml.safe_load(config.read_text())
    data["synthesis"]["max_occlusion"] = 0.65
    config.write_text(yaml.safe_dump(data))
    assert len(generate(config, 17, 4, tmp_path / "valid")) == 4
    data["synthesis"]["max_occlusion"] = 0.651
    config.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="65% occlusion"):
        generate(config, 17, 4, tmp_path / "invalid")
