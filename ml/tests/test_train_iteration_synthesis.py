import hashlib
import json

import pytest
from PIL import Image

from ml.autoresearch import train_iteration as trainer
from ml.autoresearch.hard_negative_curriculum import BACKGROUND_SKU


@pytest.fixture
def inputs(tmp_path):
    gallery = tmp_path / "gallery"
    references = []
    for sku, color in (("seen", "red"), ("unseen", "blue")):
        raw = gallery / f"raw/{sku}/ref.png"
        cutout = gallery / f"cutouts/{sku}/ref.png"
        raw.parent.mkdir(parents=True)
        cutout.parent.mkdir(parents=True)
        # An opaque raw image would require matting if the cutout is ignored.
        Image.new("RGB", (24, 36), "white").save(raw)
        image = Image.new("RGBA", (24, 36))
        image.paste(color, (3, 3, 21, 33))
        image.save(cutout)
        references.append({
            "sku_id": sku, "source": "photo", "raw_path": str(raw.relative_to(gallery)),
            "cutout_path": str(cutout.relative_to(gallery)),
        })
    (gallery / "references_index.json").write_text(json.dumps({
        "skus": [{"id": sku} for sku in ("seen", "unseen")], "references": references,
    }))
    manifest = {
        "seen_skus": ["seen"], "unseen_skus": ["unseen"],
        "splits": {name: {"family_ids": [name]} for name in trainer.HELD_OUT_SPLITS},
    }
    config = {
        "seed": 42, "detector": {},
        "synthesis": {
            "generator": "phase3", "training_scenes": 6, "synthetic_validation_scenes": 2,
            "photoreal_fraction": 0, "reference_crops": True, "crop_padding": 0,
            "min_items": 1, "max_items": 6, "img_width": 112, "img_height": 96,
            "background_cache_dir": str(tmp_path / "textures"),
            "references_dir": str(tmp_path / "wrong-gallery"),
            "split_manifest": str(tmp_path / "wrong-manifest.json"),
        },
    }
    return tmp_path, gallery, manifest, config


def prepare(inputs, name="run"):
    root, gallery, manifest, config = inputs
    work_dir = root / name
    work_dir.mkdir()
    return trainer.prepare_hybrid_dataset(root, gallery, manifest, config, work_dir)


def test_phase3_visible_boxes_and_crops_are_exact_and_seeded(inputs):
    root, _, _, _ = inputs
    dataset, rows = prepare(inputs)
    other, other_rows = prepare(inputs, "repeat")
    assert rows == other_rows
    assert {row["sku_id"] for row in rows} == {"seen"}
    assert len(list((dataset / "images/train").iterdir())) == 6
    assert len(list((dataset / "images/val").iterdir())) == 2
    scenes = json.loads((root / "run/synthetic/metadata.json").read_text())["scenes"]
    scenes += json.loads((root / "run/synthetic/validation/metadata.json").read_text())["scenes"]
    assert len(scenes) == 8
    for index, scene in enumerate(scenes):
        split = "train" if index < 6 else "val"
        image = dataset / f"images/{split}/cutpaste_{index:05d}.png"
        label = dataset / f"labels/{split}/cutpaste_{index:05d}.txt"
        assert image.read_bytes() == (other / image.relative_to(dataset)).read_bytes()
        assert label.read_bytes() == (other / label.relative_to(dataset)).read_bytes()
        with Image.open(image) as source:
            parsed_labels = label.read_text().splitlines()
            assert len(parsed_labels) == len(scene["items"])
            for item_number, (line, item) in enumerate(zip(parsed_labels, scene["items"])):
                cls, x, y, w, h = map(float, line.split())
                assert cls == 0
                assert ((x - w / 2) * source.width, (y - h / 2) * source.height,
                        (x + w / 2) * source.width, (y + h / 2) * source.height
                        ) == pytest.approx(item["bbox"], abs=1e-6)
                if split == "train":
                    path = f"crops/cutpaste_{index:05d}_{item_number:02d}.jpg"
                    assert path in {row["rel_path"] for row in rows}
                    assert (dataset / path).read_bytes() == (other / path).read_bytes()
                    with Image.open(dataset / path) as crop:
                        assert crop.size == source.crop(item["bbox"]).size
    ref, = [row for row in rows if row["source"] == "reference"]
    with Image.open(dataset / ref["rel_path"]) as crop:
        assert crop.getpixel((0, 0)) == (240, 240, 240)
        assert crop.getpixel((8, 8)) == (255, 0, 0)


def add_photo(inputs, family="train-photo", sku="seen", planned_sku="seen"):
    root, _, manifest, _ = inputs
    image = root / "photo.jpg"
    Image.new("RGB", (30, 40), "brown").save(image)
    row = {
        "family_id": family, "scene_id": "photo", "image_path": image.name,
        "image_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
        "items": [{"sku_id": sku, "bbox": [2, 4, 20, 30]}],
        "planned_skus": [planned_sku],
    }
    split_path = root / "photoreal_train.json"
    split_path.write_text(json.dumps([row]))
    manifest["splits"]["photoreal_train"] = {
        "path": split_path.name, "family_ids": [family], "item_count_histogram": {"1": 1},
        "sha256": hashlib.sha256(split_path.read_bytes()).hexdigest(),
    }


@pytest.mark.parametrize("family,sku,planned_sku,error", [
    ("val_dev", "seen", "seen", "Evaluation families"),
    ("locked_test", "seen", "seen", "Evaluation families"),
    ("unseen_index_test", "seen", "seen", "Evaluation families"),
    ("train-photo", "unseen", "seen", "Invalid SKU"),
    ("train-photo", "seen", "unseen", "Invalid SKU"),
])
def test_phase3_rejects_leakage(inputs, family, sku, planned_sku, error):
    inputs[3]["synthesis"]["photoreal_fraction"] = 0.125
    add_photo(inputs, family, sku, planned_sku)
    with pytest.raises((AssertionError, ValueError), match=error):
        prepare(inputs)


def test_phase3_hybrid_resamples_only_training_photos(inputs):
    inputs[3]["synthesis"].update(training_scenes=16, photoreal_fraction=0.125)
    add_photo(inputs)
    dataset, rows = prepare(inputs)
    mix = json.loads((dataset / "training_mix.json").read_text())
    assert mix["cutpaste_scenes"] == 14
    assert mix["photoreal_scenes"] == 2
    assert mix["unique_photoreal_scenes"] == 1
    assert mix["photoreal_scene_fraction"] == 0.125
    assert mix["photoreal_crop_fraction"] == pytest.approx(0.125, abs=0.015)
    assert {row["family_id"] for row in rows if row["source"] == "photoreal"} == {"train-photo"}
    assert len(list((dataset / "images/train").glob("photoreal_*"))) == 2


def test_phase3_curriculum_replaces_training_scenes_and_keeps_validation(inputs):
    config = inputs[3]
    config["synthesis"]["training_scenes"] = 8
    config["hard_negatives"] = {"scene_fraction": .5, "empty_fraction": .5,
                                "crop_weights": {"tight": 1, "partial": 0, "context": 0}}
    dataset, rows = prepare(inputs)
    mix = json.loads((dataset / "training_mix.json").read_text())
    assert mix["generator"] == "phase3"
    assert mix["cutpaste_scenes"] == 8
    assert mix["hard_scenes"] == 4
    assert mix["background_scenes"] == mix["background_crops"] == 2
    assert len(list((dataset / "images/train").glob("cutpaste_*"))) == 4
    assert len(list((dataset / "images/train").glob("hard_*"))) == 4
    assert len(list((dataset / "images/val").glob("cutpaste_*"))) == 2
    assert sorted(bool(path.read_text()) for path in (dataset / "labels/train").glob("hard_*")) == [
        False, False, True, True,
    ]
    assert sum(row["sku_id"] == BACKGROUND_SKU for row in rows) == 2


@pytest.mark.parametrize("generator", ["legacy", None])
def test_legacy_toggle_preserves_original_fraction_constraint(inputs, generator):
    synthesis = inputs[3]["synthesis"]
    synthesis.pop("generator")
    if generator is not None:
        synthesis["generator"] = generator
    with pytest.raises(ValueError, match="photoreal_fraction must be between 0.10 and 0.15"):
        prepare(inputs)


def test_unknown_generator_fails_before_looking_at_training_data(inputs):
    inputs[3]["synthesis"]["generator"] = "typo"
    with pytest.raises(ValueError, match="synthesis.generator"):
        prepare(inputs)


def test_phase3_refuses_eval_checkpoint_selection(inputs):
    inputs[3]["detector"]["select_on_val_dev"] = True
    with pytest.raises(ValueError, match="requires synthetic validation"):
        prepare(inputs)


def test_phase3_rejects_seen_reference_symlink_to_unseen_cutout(inputs):
    gallery = inputs[1]
    cutout = gallery / "cutouts/seen/ref.png"
    cutout.unlink()
    cutout.symlink_to(gallery / "cutouts/unseen/ref.png")
    with pytest.raises(ValueError, match="does not belong to seen"):
        prepare(inputs)


def test_phase3_rejects_benchmark_images_as_synthesis_backgrounds(inputs):
    root, _, _, config = inputs
    backgrounds = root / "images"
    backgrounds.mkdir()
    config["synthesis"]["background_dir"] = str(backgrounds)
    with pytest.raises(ValueError, match="Backgrounds must be outside the benchmark"):
        prepare(inputs)
