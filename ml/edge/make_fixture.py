"""Write the Rust/Python embedder parity fixture ``ml/edge/fixtures/<version>-reference.json`` (issue #502).

Cases (no image bytes are committed, see ADR 0014):
- ``synthetic``: images the Rust test can rebuild from parameters (solid colour, gradient).
- ``gallery_v2``: Gallery v2 enrollment images from the CI dataset archive
  ``datamonsterr/taphoa-vn-100sku-dataset`` ``v2/embedder_v2.tar.gz`` (path inside the archive
  + SHA-256), optionally cropped by ``crop_box`` (pixel xyxy; floor/ceil like ``eval_harness._crop``).

Expected vectors use the exact ``eval_harness`` preprocessing (PIL bicubic letterbox) and ORT CPU.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/make_fixture.py --model-dir <dir with the ONNX files> \
        --dataset-revision c2948fbfa2b50a47bb132186d9fc8ad60d710bbd
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))
from ml.autoresearch import eval_harness as eh

V2_EMBEDDER = Path.home() / ".cache" / "taphoa-ml" / "final_dataset_v2" / "embedder"
CASES = [
    ("coca-cola-can-320ml", "00.jpg", None),
    ("bia-333-can-330ml", "00.jpg", None),
    ("chinsu-tuong-ot-250g", "00.jpg", None),
    ("bot-giat-aba-400g", "00.jpg", None),
    ("c2-tra-xanh-chanh-pet-360ml", "00.jpg", [0.1, 0.05, 0.9, 0.8]),
    ("cung-dinh-suon-ham-ngu-qua-80g", "00.jpg", [0.2, 0.2, 0.8, 0.9]),
]


def synthetic(spec: dict) -> Image.Image:
    width, height = spec["width"], spec["height"]
    if spec["kind"] == "solid":
        return Image.new("RGB", (width, height), tuple(spec["rgb"]))
    # Horizontal gradient: R = x * 255 // (w - 1), G = y * 255 // (h - 1), B = constant.
    x = np.arange(width)[None, :] * 255 // (width - 1)
    y = np.arange(height)[:, None] * 255 // (height - 1)
    pixels = np.stack(np.broadcast_arrays(x, y, np.full((height, width), spec["b"])), axis=-1)
    return Image.fromarray(pixels.astype(np.uint8))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models-json", type=Path, default=ROOT / "ml" / "edge" / "models.json")
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--dataset-revision", required=True, help="pinned revision of taphoa-vn-100sku-dataset")
    parser.add_argument("--output", type=Path, help="default: ml/edge/fixtures/<card version>-reference.json")
    args = parser.parse_args()

    import onnxruntime as ort

    card = json.loads(args.models_json.read_text())
    spec = card["embedder"]
    args.output = args.output or ROOT / "ml" / "edge" / "fixtures" / f"{card['version']}-reference.json"
    path = args.model_dir / spec["path"]
    if eh.sha256_file(path) != spec["sha256"]:
        raise SystemExit(f"{path} does not match models.json sha256")
    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    fill = spec["letterbox_fill"]
    cfg = dict(eh.DEFAULT_CONFIG, embedder_size=spec["input_side"], embedder_mean=spec["mean"],
               embedder_std=spec["std"], embedder_letterbox=True, embedder_batch=1)
    if fill != [round(v * 255) for v in spec["mean"]]:
        raise SystemExit("eval_harness letterbox fill is round(mean * 255); models.json disagrees")

    cases: list[dict] = []
    images: list[Image.Image] = []
    for kind_spec in (
        {"kind": "solid", "width": 300, "height": 500, "rgb": [155, 85, 130]},
        {"kind": "gradient", "width": 320, "height": 200, "b": 64},
    ):
        cases.append({"id": f"synthetic_{kind_spec['kind']}", "source": "synthetic", "synthetic": kind_spec})
        images.append(synthetic(kind_spec))
    for sku, name, rel_box in CASES:
        rel = f"a1_seen/enroll/{sku}/{name}"
        file = V2_EMBEDDER / rel
        with Image.open(file) as image:
            image = image.convert("RGB")
        case = {"id": f"gallery_v2_{sku}", "source": "gallery_v2", "path": rel, "sha256": eh.sha256_file(file),
                "width": image.width, "height": image.height}
        if rel_box:
            box = [rel_box[0] * image.width, rel_box[1] * image.height, rel_box[2] * image.width, rel_box[3] * image.height]
            case["crop_box"] = [round(v, 2) for v in box]
            image = eh._crop(image, case["crop_box"], 0.0)
        cases.append(case)
        images.append(image)

    vectors, _ = eh._embed(session, images, cfg)
    for case, vector in zip(cases, vectors, strict=True):
        case["embedding"] = [round(float(v), 6) for v in vector]
    fixture = {
        "schema_version": 1,
        "embedder": {key: spec[key] for key in ("id", "path", "sha256", "input_side", "letterbox_fill", "mean", "std", "output_dim")},
        "preprocessing": "RGB; crop floor(x1),floor(y1),ceil(x2),ceil(y2) clamped; letterbox to side x side "
                         "(scale = min(side/w, side/h), size = round(w*scale), round(h*scale), offset = (side-size)//2) "
                         "with PIL BICUBIC (antialiased) resize; fill = letterbox_fill; (px/255 - mean)/std; NCHW float32; "
                         "output L2-normalized",
        "dataset": {"repo_id": "datamonsterr/taphoa-vn-100sku-dataset", "revision": args.dataset_revision,
                    "archive": "v2/embedder_v2.tar.gz", "paths_relative_to": "embedder/ inside the extracted archive (same layout as ml/gate/evaluate_gate.py)"},
        "min_cosine": 0.999,
        "cases": cases,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(fixture, indent=1) + "\n")
    print(f"wrote {args.output} ({len(cases)} cases)")


if __name__ == "__main__":
    main()
