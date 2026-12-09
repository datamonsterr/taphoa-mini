"""Card-driven CPU quality gate. Run from the repo root with python -m ml.gate.edge_gate."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from itertools import islice
from pathlib import Path

import numpy as np
import onnx
import yaml
from huggingface_hub import hf_hub_download
from jsonschema import Draft202012Validator
from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as harness
from ml.gate.contract import create_ort_session, load_registry, sha256_file
from ml.gate.evaluate_gate import (
    DEFAULT_CACHE_DIR,
    _eval_detector_split,
    _list_images,
    _load_a1_metadata,
    _load_cropped_item,
    _load_yolo_gt_boxes,
    _sample_deterministic,
    resolve_dataset_dir,
)

EDGE = Path(__file__).resolve().parents[1] / "edge"
THRESHOLDS = EDGE / "thresholds.yaml"
HF_MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
CPU_THREADS = 4
CI_SCENE_LIMIT = 48
CI_SEED = 42
LATENCY_SAMPLES = 20
LATENCY_WARMUPS = 3
CROP_PAD = 0.08


def _read_json(path):
    def reject_constant(value):
        raise ValueError(f"Invalid JSON number: {value}")

    return json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)


def load_card(path):
    card = _read_json(path)
    schema = _read_json(EDGE / "models.schema.json")
    Draft202012Validator.check_schema(schema)
    error = next(Draft202012Validator(schema).iter_errors(card), None)
    if error is not None:
        field = ".".join(map(str, error.absolute_path))
        raise ValueError(f"Invalid edge model card {field}: {error.message}")

    det, emb = card["detector"], card["embedder"]
    if det["id"] == emb["id"]:
        raise ValueError("Detector and embedder id must be distinct")
    if det["path"] == emb["path"] or "models.json" in (det["path"], emb["path"]):
        raise ValueError("Detector and embedder path must be distinct model files")
    extra = card.get("extra", {})
    if not isinstance(extra, dict):
        raise ValueError("Invalid edge model card extra")
    remote_paths = extra.get("hf_paths", {})
    if not isinstance(remote_paths, dict):
        raise ValueError("Invalid edge model card extra.hf_paths")
    path_validator = Draft202012Validator(schema["$defs"]["path"])
    for role, remote_path in remote_paths.items():
        if not path_validator.is_valid(remote_path):
            raise ValueError(f"Invalid edge model card extra.hf_paths.{role}")
    crop_pad = extra.get("crop_pad", CROP_PAD)
    if type(crop_pad) not in (int, float) or not 0 <= crop_pad <= 0.5:
        raise ValueError("Invalid edge model card extra.crop_pad")
    min_box_side = extra.get("min_box_side", 0)
    if type(min_box_side) is not int or min_box_side < 0:
        raise ValueError("Invalid edge model card extra.min_box_side")
    background_threshold = extra.get("match", {}).get("background_threshold")
    if background_threshold is not None and (
        type(background_threshold) not in (int, float) or not -1 <= background_threshold <= 1
    ):
        raise ValueError("Invalid edge model card extra.match.background_threshold")
    for field, spec in schema["properties"]["detector"]["properties"].items():
        if "default" in spec:
            det.setdefault(field, spec["default"])
    return card


def _verify_digest(path, expected, role):
    if sha256_file(path) != expected.lower():
        raise ValueError(f"{role} SHA-256 mismatch: {path}")


def prepare_models(card, model_dir, cache_dir, *, download):
    revision = card.get("hf_revision")
    if download and revision is None:
        raise ValueError("Downloads require hf_revision to pin the Hugging Face commit")
    extra = card.get("extra", {})
    remote_paths = extra.get("hf_paths", {})
    paths = {}
    for role in ("detector", "embedder"):
        model = card[role]
        path = model_dir / model["path"]
        if download and not path.is_file():
            cached = Path(hf_hub_download(
                repo_id=extra.get("hf_repo", HF_MODEL_REPO),
                filename=model.get("hf_path", remote_paths.get(role, model["path"])),
                revision=revision,
                token=os.environ.get("HF_TOKEN") or False,
                cache_dir=str(cache_dir),
            ))
            _verify_digest(cached, model["sha256"], role)
            path.parent.mkdir(parents=True, exist_ok=True)
            # Publish a complete link atomically for concurrent readers and retries.
            with tempfile.TemporaryDirectory(dir=path.parent) as temp:
                link = Path(temp) / "model"
                link.symlink_to(cached.resolve())
                link.replace(path)
        else:
            _verify_digest(path, model["sha256"], role)
        paths[role] = path
    return paths


def _session(path):
    graph = onnx.load(str(path), load_external_data=False).graph
    if any(tensor.data_location == onnx.TensorProto.EXTERNAL for tensor in graph.initializer):
        raise ValueError(f"Edge models must be self-contained: {path.name}")
    return create_ort_session(path, threads=CPU_THREADS, spinning=False)


class EdgeModel:
    def __init__(self, path, spec, *, detector, min_box_side=0):
        self.session = _session(path)
        info, = self.session.get_inputs()
        self.output = self.session.get_outputs()[0].name
        self.side = spec["input_side"]
        batch, channels, height, width = info.shape
        if (
            info.type != "tensor(float)"
            or channels != 3
            or any(isinstance(side, int) and side != self.side for side in (height, width))
            or (isinstance(batch, int) and (not detector or batch != 1))
        ):
            raise ValueError(f"Invalid edge input for {spec['id']}: {info.shape} {info.type}")
        self.input = info.name
        self.spec = spec
        self.min_box_side = min_box_side
        self.resize = Image.Resampling.BILINEAR if detector else Image.Resampling.BICUBIC
        self.mean = np.asarray(spec["mean"], dtype=np.float32)
        self.std = np.asarray(spec["std"], dtype=np.float32)
        fill = spec["letterbox_fill"]
        self.fill = tuple(
            int(x) for x in (np.floor(self.mean * 255 + 0.5) if fill == "mean" else fill)
        )

    def preprocess(self, image):
        canvas, scale, offset = harness._resize_canvas(
            image, self.side, self.side, self.fill, self.resize,
        )
        pixels = np.asarray(canvas, dtype=np.float32) / 255.0
        return ((pixels - self.mean) / self.std).transpose(2, 0, 1), scale, offset

    def infer(self, tensors):
        batch = np.ascontiguousarray(np.stack(tensors))
        return self.session.run([self.output], {self.input: batch})[0]

    def detect(self, image):
        return self.predict(image)[0]

    def predict(self, image):
        tensor, scale, offset = self.preprocess(image)
        output = self.infer([tensor])
        columns = 6 if self.spec["output_layout"] == "xyxy_score_cls" else 5
        if (
            output.dtype != np.float32 or output.ndim != 3
            or output.shape[0] != 1 or output.shape[2] != columns
        ):
            raise ValueError(f"Invalid edge detector output: {output.shape} {output.dtype}")
        rows = output[0]
        scores = rows[:, 4]
        if not ((0 <= scores) & (scores <= 1)).all():
            raise ValueError("Edge detector score must be in [0, 1]")
        rows = rows[(scores >= self.spec["conf"]) & np.isfinite(rows).all(axis=1)]
        boxes = (rows[:, :4].astype(np.float64) - np.asarray(offset * 2)) / scale
        boxes = boxes.clip(0, image.size * 2)
        order = np.argsort(-rows[:, 4], kind="stable")
        sides = boxes[:, 2:] - boxes[:, :2]
        order = order[((sides > 0) & (sides >= self.min_box_side)).all(axis=1)[order]]
        kept = []
        while len(order) and len(kept) < self.spec["max_detections"]:
            first, order = order[0], order[1:]
            kept.append(first)
            overlaps = harness._iou_matrix(boxes[[first]], boxes[order])[0]
            order = order[overlaps <= self.spec["nms_iou"]]
        return boxes[kept], rows[kept, 4]

    def embed(self, crops):
        output = self.infer([self.preprocess(crop)[0] for crop in crops])
        if (
            output.dtype != np.float32
            or output.shape != (len(crops), self.spec["output_dim"])
            or not np.isfinite(output).all()
        ):
            raise ValueError(f"Invalid edge embedder output: {output.shape} {output.dtype}")
        norms = np.linalg.norm(output.astype(np.float64), axis=1, keepdims=True)
        if not np.all(norms > 0):
            raise ValueError("Edge embedder returned a zero vector")
        return (output / norms).astype(np.float32)


def _ci_gallery(root, crop_pad=CROP_PAD):
    seen = root / "embedder/a1_seen"
    refs = _load_a1_metadata(seen, ("metadata.json", "manifest.json"))["references"]
    for ref in refs:
        yield ref["product_id"], _load_cropped_item(seen, ref, pad=crop_pad)


def _ci_scenes(root):
    detector = root / "detector"
    classes = yaml.safe_load((detector / "data_multiclass.yaml").read_text(encoding="utf-8"))["names"]
    if isinstance(classes, list):
        classes = dict(enumerate(classes))
    classes = {int(key): str(value) for key, value in classes.items()}
    paths = _sample_deterministic(
        _list_images(detector / "multiclass/images/test"), CI_SCENE_LIMIT, CI_SEED,
    )
    for path in paths:
        label_path = detector / "multiclass/labels/test" / f"{path.stem}.txt"
        with Image.open(path) as image:
            rgb = image.convert("RGB")
        boxes, ids = _load_yolo_gt_boxes(label_path, *rgb.size)
        yield rgb, [{"bbox": box, "sku_id": classes[sku]} for box, sku in zip(boxes, ids, strict=True)]


def _internal_gallery(root, seen_skus):
    index = _read_json(root / "references_index.json")["references"]
    by_sku = defaultdict(list)
    for row in index:
        by_sku[row["sku_id"]].append(row)
    for sku in sorted(seen_skus):
        count = 0
        for row in sorted(by_sku[sku], key=lambda r: r["source"] == "procedural_fallback"):
            path = harness._relative_path(root, row["cutout_path"])
            if not path.is_file():
                path = harness._relative_path(root, row["raw_path"])
            if not path.is_file():
                continue
            with Image.open(path) as image:
                background = Image.new("RGBA", image.size, (240, 240, 240, 255))
                background.alpha_composite(image.convert("RGBA"))
            yield sku, background.convert("RGB")
            count += 1
            if count == 4:
                break
        if count == 0:
            raise ValueError(f"Missing gallery reference for {sku}")


def evaluate_accuracy(
    detector, embedder, gallery, scenes, *, crop_pad=CROP_PAD, background_threshold=None,
):
    refs = defaultdict(list)
    while batch := list(islice(gallery, 16)):
        for (sku, _), vec in zip(batch, embedder.embed([im for _, im in batch]), strict=True):
            refs[sku].append(vec)
    if not refs:
        raise ValueError("Empty reference gallery")
    skus = sorted(refs)
    centroids = harness._normalize(np.stack([np.mean(refs[sku], axis=0) for sku in skus]))
    total = Counter()
    examples, parity_scenes = [], []
    for scene, items in scenes:
        boxes = detector.detect(scene)
        predictions = []
        if len(boxes):
            vectors = embedder.embed([harness._crop(scene, box, crop_pad) for box in boxes])
            scores = vectors @ centroids.T
            rankings = np.argsort(-scores, axis=1, kind="stable")[:, :5]
            predictions = [
                {"bbox": box, "ranked_skus": [skus[i] for i in ranking]}
                for box, ranking, similarities in zip(boxes, rankings, scores, strict=True)
                if background_threshold is None or similarities[ranking[0]] >= background_threshold
            ]
        if items and (
            len(parity_scenes) < 3 or (len(boxes) and not any(len(b) for _, b, _ in parity_scenes))
        ):
            parity_scenes.append((scene, boxes, items))
        total.update(harness._scene_counts(items, predictions, focus_skus=None))
        if items and len(examples) < LATENCY_SAMPLES:
            examples.append((scene, [item["bbox"] for item in items]))
    if not total["ground_truth"]:
        raise ValueError("No annotated checkout items in evaluation split")
    return harness._summarize(total), examples, parity_scenes


def basket_p95(detector, embedder, examples, crop_pad=CROP_PAD):
    samples = []
    for index in range(LATENCY_WARMUPS + LATENCY_SAMPLES):
        scene, boxes = examples[index % len(examples)]
        start = time.perf_counter()
        detector.detect(scene)
        embedder.embed([harness._crop(scene, boxes[i % len(boxes)], crop_pad) for i in range(5)])
        if index >= LATENCY_WARMUPS:
            samples.append((time.perf_counter() - start) * 1000)
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def write_parity(path, card_sha256, embedder, scenes, crop_pad):
    path.parent.mkdir(parents=True, exist_ok=True)
    crops, scene_records = [], []
    for index, (scene, boxes, items) in enumerate(scenes):
        name = f"parity-scene-{index}.png"
        scene.save(path.parent / name)
        xywh = boxes.copy()
        xywh[:, 2:] -= xywh[:, :2]
        scene_records.append({"image": name, "boxes": xywh.tolist()})
        crops.extend(harness._crop(scene, item["bbox"], crop_pad) for item in items[:3])
    if not crops or not any(len(boxes) for _, boxes, _ in scenes):
        raise ValueError("Parity needs at least one scene with both detections and annotated crops")
    crop_records = []
    for index, (crop, vector) in enumerate(zip(crops, embedder.embed(crops), strict=True)):
        name = f"parity-crop-{index}.png"
        crop.save(path.parent / name)
        crop_records.append({"image": name, "embedding": vector.tolist()})
    path.write_text(json.dumps({
        "card_sha256": card_sha256, "scenes": scene_records, "crops": crop_records,
    }, separators=(",", ":")) + "\n", encoding="utf-8")


def _checks(path, profile, metrics):
    limits = yaml.safe_load(path.read_text(encoding="utf-8"))
    if limits["schema_version"] != 1:
        raise ValueError("Unsupported edge thresholds schema")
    checks = []
    accuracy = {"end_to_end_f1": "min", "top1": "min", "top5": "min"}
    if profile == "ci":
        accuracy["openset_precision"] = "min"
    for group, required in (
        (profile, accuracy),
        ("common", {"basket_p95_ms": "max", "model_bytes": "max"}),
    ):
        for metric, op in required.items():
            value, limit = metrics[metric], limits[group][metric][op]
            if not isinstance(limit, (int, float)) or not math.isfinite(limit) or limit <= 0:
                raise ValueError(f"Invalid {group}.{metric}.{op} threshold")
            passed = value >= limit if op == "min" else value <= limit
            checks.append({"metric": metric, "value": value, op: limit, "pass": passed})
    return checks


def run_gate(args):
    import onnxruntime as ort

    card = load_card(args.card)
    card_sha256 = sha256_file(args.card)
    paths = prepare_models(
        card, args.model_dir, args.cache_dir / "edge-models-hf", download=not args.local_models
    )
    extra = card.get("extra", {})
    crop_pad = extra.get("crop_pad", CROP_PAD)
    background_threshold = None
    model_bytes = sum(path.stat().st_size for path in paths.values())
    detector = EdgeModel(
        paths["detector"], card["detector"], detector=True, min_box_side=extra.get("min_box_side", 0),
    )
    embedder = EdgeModel(paths["embedder"], card["embedder"], detector=False)
    if args.profile == "internal":
        # R1 validation uses the edge-v1 match configuration.
        background_threshold = extra.get("match", {}).get("background_threshold")
        if args.gallery_dir is None or args.benchmark_dir is None:
            raise ValueError("Internal profile requires --gallery-dir and --benchmark-dir")
        manifest = harness.verify_integrity(harness.MANIFEST, args.benchmark_dir)
        rows = harness.load_split(args.benchmark_dir, manifest, "val_dev")
        gallery = _internal_gallery(args.gallery_dir, manifest["seen_skus"])
        scenes = ((harness.read_scene(args.benchmark_dir, row), row["items"]) for row in rows)
    else:
        root = args.dataset_dir or resolve_dataset_dir(
            "v2", args.cache_dir, load_registry(), need_detector=True, need_embedder=True,
        )
        gallery = _ci_gallery(root, crop_pad)
        scenes = _ci_scenes(root)

    metrics, examples, parity_scenes = evaluate_accuracy(
        detector, embedder, gallery, scenes, crop_pad=crop_pad, background_threshold=background_threshold,
    )
    if args.profile == "ci":
        openset = _eval_detector_split(
            detector, root / "detector/images/openset_test", root / "detector/labels/openset_test",
            CI_SCENE_LIMIT, CI_SEED + 1,
        )
        if not openset["total_gt"]:
            raise ValueError("No annotated items in the Gallery v2 open-set split")
        metrics.update(openset_precision=openset["precision"], openset_scenes=openset["num_scenes"])
    metrics.update(model_bytes=model_bytes, basket_p95_ms=basket_p95(detector, embedder, examples, crop_pad))
    checks = _checks(args.thresholds, args.profile, metrics)
    if args.parity_output and any(len(boxes) for _, boxes, _ in parity_scenes):
        write_parity(args.parity_output, card_sha256, embedder, parity_scenes, crop_pad)
    elif args.parity_output and all(check["pass"] for check in checks):
        raise ValueError("Accuracy passed without any detector parity examples")
    passed = all(check["pass"] for check in checks)
    return {
        "schema_version": 1,
        "status": "PASS" if passed else "FAIL",
        "exit_code": 0 if passed else 1,
        "profile": args.profile,
        "card_sha256": card_sha256,
        "hf_revision": card.get("hf_revision"),
        "runtime": {"provider": "CPUExecutionProvider", "threads": CPU_THREADS, "ort": ort.__version__},
        "latency_workload": {"detector_passes": 1, "crops": 5, "samples": LATENCY_SAMPLES},
        "model_bytes": model_bytes,
        "metrics": metrics,
        "checks": checks,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--card", type=Path, default=EDGE / "models.json")
    parser.add_argument("--model-dir", type=Path, required=True, help="Card-relative ONNX storage")
    parser.add_argument("--local-models", action="store_true", help="Verify local models without downloading")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--profile", choices=("ci", "internal"), default="ci")
    parser.add_argument("--dataset-dir", type=Path, help="Extracted Gallery v2 archives for offline CI evaluation")
    parser.add_argument("--benchmark-dir", type=Path, help="R1 benchmark for the internal profile")
    parser.add_argument("--gallery-dir", type=Path, help="Gallery v3 for the internal profile")
    parser.add_argument("--thresholds", type=Path, default=THRESHOLDS)
    parser.add_argument("--output-json", type=Path, required=True)
    parser.add_argument("--parity-output", type=Path, help="Write Python parity references and source PNGs")
    args = parser.parse_args(argv)
    try:
        report = run_gate(args)
    except Exception as exc:
        report = {
            "schema_version": 1, "status": "ERROR", "exit_code": 2,
            "profile": args.profile, "error": f"{type(exc).__name__}: {exc}",
        }
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    if report["status"] == "ERROR":
        print(report["error"])
    print(f"Edge gate {report['status']} ({args.profile}): {args.output_json}")
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
