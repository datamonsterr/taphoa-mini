import json
import sys
import types
from pathlib import Path

import numpy as np
import yaml
from PIL import Image, ImageDraw
import pytest

from ml.autoresearch.synth_scene_generator import (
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
    cutout, _ = load_cutout(source, matting={"model": "birefnet-general-lite", "alpha_matting": False})

    assert calls["session"] == ("birefnet-general-lite", ["CPUExecutionProvider"])
    assert calls["remove"]["alpha_matting"] is False
    assert calls["remove"]["post_process_mask"] is False
    assert calls["remove"]["decontaminate"] is True
    assert cutout.getchannel("A").getextrema()[0] < cutout.getchannel("A").getextrema()[1]
