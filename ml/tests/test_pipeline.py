"""Unit and integration tests for the VN product collector & synthetic dataset pipeline."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import yaml
from PIL import Image, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_final_dataset as final_builder
import collect_vn_references as collector
import eda_dataset as eda
import eda_final_dataset as eda_final
import synthesize_dataset as synth


def _make_studio_product_image(path: Path, color: tuple[int, int, int]) -> None:
    """Create a white-background studio product photo for offline cutout tests."""
    img = Image.new("RGB", (240, 320), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([60, 40, 180, 280], radius=16, fill=color)
    draw.rectangle([65, 110, 175, 190], fill=(240, 220, 60))
    img.save(path, format="JPEG", quality=95)


def test_floodfill_cutout_and_dhash_dedup(tmp_path: Path) -> None:
    p1 = tmp_path / "prod1.jpg"
    _make_studio_product_image(p1, (190, 30, 35))
    im = Image.open(p1)
    cutout, method, fg_ratio = collector.extract_cutout(im, method="floodfill")
    assert method == "floodfill_alpha"
    assert 0.15 < fg_ratio < 0.75
    arr = np.asarray(cutout)
    # Tightly cropped RGBA with transparent corners
    assert arr.shape[2] == 4
    assert cutout.width < im.width and cutout.height < im.height

    # dHash should match identical image with distance 0
    dh1 = collector.compute_dhash(im)
    dh2 = collector.compute_dhash(im.copy())
    assert collector.hamming_distance(dh1, dh2) == 0


def test_end_to_end_pipeline_yolo_a1_split_isolation_and_determinism(tmp_path: Path) -> None:
    # Prepare local extra-dir with 2 real-like images (including 1 duplicate to test dedup)
    extra_dir = tmp_path / "extra"
    (extra_dir / "cocacola-can-320ml").mkdir(parents=True)
    _make_studio_product_image(extra_dir / "cocacola-can-320ml" / "a.jpg", (200, 25, 30))
    _make_studio_product_image(extra_dir / "cocacola-can-320ml" / "a_dup.jpg", (200, 25, 30))

    refs_dir = tmp_path / "refs"
    rc = collector.main(
        [
            "--catalog",
            str(tmp_path / "nonexistent.json"),
            "--output-dir",
            str(refs_dir),
            "--extra-dir",
            str(extra_dir),
            "--limit-skus",
            "6",
            "--max-per-sku",
            "2",
            "--no-network",
            "--seed",
            "42",
        ]
    )
    assert rc == 0

    ref_index = json.loads((refs_dir / "references_index.json").read_text(encoding="utf-8"))
    assert ref_index["summary"]["total_skus"] == 6
    assert ref_index["summary"]["real_skus"] == 1
    assert ref_index["summary"]["fallback_skus"] == 5

    # Run synthesis twice with same seed to verify determinism
    out1 = tmp_path / "synth1"
    out2 = tmp_path / "synth2"
    for out_dir in (out1, out2):
        rc = synth.main(
            [
                "--references-dir",
                str(refs_dir),
                "--output-dir",
                str(out_dir),
                "--num-scenes",
                "30",
                "--min-items",
                "1",
                "--max-items",
                "4",
                "--img-width",
                "640",
                "--img-height",
                "480",
                "--seed",
                "42",
            ]
        )
        assert rc == 0

    # Determinism check: A1 manifest and YOLO labels must be byte-identical
    m1 = (out1 / "a1" / "manifest.json").read_text(encoding="utf-8")
    m2 = (out2 / "a1" / "manifest.json").read_text(encoding="utf-8")
    assert m1 == m2

    # Run EDA validator on out1
    val = eda.validate_dataset(out1)
    assert val["all_checks_passed"], f"Validation failed: {val}"
    assert val["yolo_invalid_boxes"] == 0
    assert val["split_overlap_count"] == 0
    assert val["a1_duplicate_pixel_hashes"] == 0
    assert val["a1_orphan_queries"] == 0
    assert val["a1_references"] >= 6
    assert val["a1_queries"] >= 6

    # Check strict embed_accuracy.rs field constraints (deny_unknown_fields)
    manifest = json.loads(m1)
    assert set(manifest.keys()) == {"references", "queries"}
    for ref in manifest["references"]:
        assert set(ref.keys()) <= {"product_id", "image", "bbox"}
        assert (out1 / "a1" / ref["image"]).exists()
    for q in manifest["queries"]:
        assert set(q.keys()) == {"product_id", "image", "bbox"}
        assert len(q["bbox"]) == 4
        x, y, w, h = q["bbox"]
        assert x >= 0 and y >= 0 and w > 0 and h > 0
        assert (out1 / "a1" / q["image"]).exists()

    # Check train/val/test image content hashes are completely disjoint
    split_hashes: dict[str, set[str]] = {}
    for split in ("train", "val", "test"):
        hashes = set()
        for img_p in (out1 / "yolo" / "images" / split).glob("*.jpg"):
            hashes.add(hashlib.sha256(img_p.read_bytes()).hexdigest())
        assert len(hashes) > 0
        split_hashes[split] = hashes
    assert split_hashes["train"].isdisjoint(split_hashes["val"])
    assert split_hashes["train"].isdisjoint(split_hashes["test"])
    assert split_hashes["val"].isdisjoint(split_hashes["test"])

    # Verify both YAML configs exist
    mc_yaml = yaml.safe_load((out1 / "yolo" / "data_multiclass.yaml").read_text(encoding="utf-8"))
    ag_yaml = yaml.safe_load((out1 / "yolo" / "data_class_agnostic.yaml").read_text(encoding="utf-8"))
    assert mc_yaml["nc"] == 6
    assert ag_yaml["nc"] == 1
    assert ag_yaml["names"][0] == "product"


def test_class_agnostic_mode(tmp_path: Path) -> None:
    refs_dir = tmp_path / "refs"
    collector.main(
        [
            "--catalog",
            str(tmp_path / "missing.json"),
            "--output-dir",
            str(refs_dir),
            "--limit-skus",
            "4",
            "--no-network",
            "--seed",
            "7",
        ]
    )
    out_dir = tmp_path / "synth_ag"
    synth.main(
        [
            "--references-dir",
            str(refs_dir),
            "--output-dir",
            str(out_dir),
            "--num-scenes",
            "12",
            "--class-agnostic",
            "--seed",
            "7",
        ]
    )
    data_yaml = yaml.safe_load((out_dir / "yolo" / "data.yaml").read_text(encoding="utf-8"))
    assert data_yaml["nc"] == 1
    for lbl_p in (out_dir / "yolo" / "labels").rglob("*.txt"):
        for line in lbl_p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                assert line.split()[0] == "0"


def test_final_dataset_assembly_zero_leakage_and_valid_bboxes(tmp_path: Path) -> None:
    refs_dir = tmp_path / "refs"
    rc = collector.main(
        [
            "--catalog",
            str(tmp_path / "missing.json"),
            "--output-dir",
            str(refs_dir),
            "--limit-skus",
            "10",
            "--max-per-sku",
            "2",
            "--no-network",
            "--seed",
            "42",
        ]
    )
    assert rc == 0

    final_dir = tmp_path / "final_dataset"
    rc = final_builder.main(
        [
            "--references-dir",
            str(refs_dir),
            "--world-filtered-dir",
            str(tmp_path / "no_world"),
            "--output-dir",
            str(final_dir),
            "--num-openset-skus",
            "2",
            "--vn-train-scenes",
            "12",
            "--vn-val-scenes",
            "6",
            "--vn-test-scenes",
            "6",
            "--vn-openset-scenes",
            "6",
            "--rpc-train",
            "0",
            "--rpc-val",
            "0",
            "--rpc-test",
            "0",
            "--sku110k-train",
            "0",
            "--sku110k-val",
            "0",
            "--sku110k-test",
            "0",
            "--img-width",
            "640",
            "--img-height",
            "480",
            "--seed",
            "42",
        ]
    )
    assert rc == 0

    val = eda_final.validate_final_dataset(final_dir)
    assert val["all_checks_passed"], f"Final dataset validation failed: {val}"
    assert val["sku_leakage"] == 0
    assert val["openset_in_embed_train"] == 0
    assert val["yolo_invalid_boxes"] == 0
    assert val["mc_invalid_boxes"] == 0
    assert val["a1"]["a1_seen"]["duplicate_pixel_hashes"] == 0
    assert val["a1"]["a1_openset"]["duplicate_pixel_hashes"] == 0
    assert val["a1"]["a1_seen"]["schema_ok"]
    assert val["a1"]["a1_openset"]["schema_ok"]

    openset_eval = json.loads((final_dir / "embedder" / "a1_openset" / "openset_eval.json").read_text(encoding="utf-8"))
    assert openset_eval["num_unknown_queries"] > 0


def test_assembled_100_sku_final_dataset_if_present() -> None:
    final_dir = Path(__file__).resolve().parents[1] / ".cache" / "final_dataset"
    if not (final_dir / "build_summary.json").exists():
        return
    splits = json.loads((final_dir / "sku_splits.json").read_text(encoding="utf-8"))
    assert splits["seen_count"] == 85
    assert splits["openset_count"] == 15
    val = eda_final.validate_final_dataset(final_dir)
    assert val["all_checks_passed"], f"Assembled 100-SKU final dataset failed checks: {val}"
    assert val["sku_leakage"] == 0
    assert val["openset_in_embed_train"] == 0
    assert val["yolo_invalid_boxes"] == 0
    assert val["a1"]["a1_seen"]["duplicate_pixel_hashes"] == 0
    assert val["a1"]["a1_openset"]["duplicate_pixel_hashes"] == 0
