"""Prepare the committed edge-v1 references for Rust without storing Gallery images in Git."""

import argparse
import json
from pathlib import Path

from PIL import Image

from ml.autoresearch.eval_harness import _crop
from ml.edge.make_fixture import synthetic
from ml.gate.contract import load_registry, sha256_file
from ml.gate.evaluate_gate import resolve_dataset_dir

FIXTURES = Path(__file__).resolve().parent


def load_rgb(root, case):
    path = root / case["path"]
    if sha256_file(path) != case["sha256"]:
        raise ValueError(f"Gallery v2 image SHA-256 mismatch: {case['path']}")
    with Image.open(path) as image:
        return image.convert("RGB")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--dataset-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dataset = args.dataset_dir or resolve_dataset_dir(
        "v2", args.cache_dir, load_registry(), need_detector=True, need_embedder=True
    )
    embedder = json.loads((FIXTURES / "edge-v1-reference.json").read_text())
    detector = json.loads((FIXTURES / "edge-v1-detector-reference.json").read_text())
    parity = {"card_sha256": detector["card_sha256"], "crops": [], "scenes": []}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for case in embedder["cases"]:
        if case["source"] == "synthetic":
            rgb = synthetic(case["synthetic"])
        else:
            rgb = load_rgb(dataset / "embedder", case)
            if "crop_box" in case:
                rgb = _crop(rgb, case["crop_box"], 0.0)
        name = f"{case['id']}.png"
        rgb.save(args.output.parent / name)
        parity["crops"].append({"image": name, "embedding": case["embedding"]})
    for scene in detector["scenes"]:
        rgb = load_rgb(dataset / "detector", scene)
        name = Path(scene["path"]).with_suffix(".png").name
        rgb.save(args.output.parent / name)
        parity["scenes"].append({"image": name, "boxes": scene["boxes"]})
    args.output.write_text(json.dumps(parity) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
