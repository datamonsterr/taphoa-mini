#!/usr/bin/env python3
"""Propose modal product boxes and write per-scene identity and visibility QA."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import postproc_sweep as postproc
from ml.autoresearch.annotate_scenes import (
    BACKGROUND_LABELS,
    DETECTION_MODEL,
    DETECTION_REVISION,
    RETRIEVAL_MODEL,
    RETRIEVAL_REVISION,
)
from ml.autoresearch.generate_hard_round import ROUNDS, round_directory, scene_ids
from ml.autoresearch.generate_lite_100 import REFERENCES, ROOT, read_json, write_json

ANNOTATION_VERSION = 1
MIN_SIDE = 0.020
MIN_VISIBLE = 0.25
FLORENCE_SIDE = 768


@dataclass(frozen=True)
class Candidate:
    bbox: list[float]
    confidence: float
    source: str


def clipped_box(box, size):
    width, height = size
    coords = np.asarray(box, dtype=float)
    if coords.shape != (4,) or not np.isfinite(coords).all():
        return None
    coords = np.clip(coords, 0, [width, height, width, height])
    sides = (coords[2:] - coords[:2]) / [width, height]
    return (
        coords.tolist() if np.min(sides) >= MIN_SIDE and sides.prod() <= 0.86 else None
    )


def florence_candidates(florence, image):
    task = "<CAPTION_TO_PHRASE_GROUNDING>"
    boxes, labels = florence.detect(image, "<OD>", "<OD>")
    grounds, _ = florence.detect(
        image,
        task + "a bottle, a can, a box, a carton, a package, a bag of snacks, a packet",
        task,
    )
    # Florence-2 returns geometry with no detection confidence.
    candidates = [
        (bbox, 0.60)
        for bbox, label in zip(boxes, labels, strict=True)
        if label.lower() not in BACKGROUND_LABELS
    ]
    candidates.extend((bbox, 0.45) for bbox in grounds)
    return [
        Candidate(coords, weight, "florence")
        for box, weight in candidates
        if (coords := clipped_box(box, image.size)) is not None
    ]


def fuse_candidates(candidates, iou_threshold=0.55):
    """Fuse cross-model boxes with confidence-weighted coordinates."""
    clusters = []
    for candidate in sorted(candidates, key=lambda entry: -entry.confidence):
        box = np.asarray(candidate.bbox, dtype=float)
        ious = eh._iou_matrix(
            box[None],
            np.asarray([cluster["bbox"] for cluster in clusters], dtype=float),
        )[0]
        best = int(ious.argmax()) if len(ious) else None
        if best is None or ious[best] < iou_threshold:
            clusters.append(
                {"bbox": box, "weights": {candidate.source: candidate.confidence}}
            )
            continue
        cluster = clusters[best]
        weights = cluster["weights"]
        if candidate.source not in weights:
            total = sum(weights.values())
            cluster["bbox"] = (cluster["bbox"] * total + box * candidate.confidence) / (
                total + candidate.confidence
            )
            weights[candidate.source] = candidate.confidence
        elif ious[best] < 0.75:
            # Similar adjacent boxes from one model can be distinct products.
            clusters.append(
                {"bbox": box, "weights": {candidate.source: candidate.confidence}}
            )
    return [
        {
            "bbox": cluster["bbox"].tolist(),
            "sources": sorted(cluster["weights"]),
            "source_confidences": cluster["weights"],
        }
        for cluster in clusters
    ]


def assign_items(boxes, scores, skus, planned, min_similarity, reviewed=None):
    """Assign supported identities and leave uncertain proposals for QA."""
    slots = {}
    flags = []
    candidates = []
    planned = set(planned)
    for box, similarity in zip(boxes, scores, strict=True):
        order = np.argsort(-similarity, kind="stable")
        best = order[0]
        sku, score = skus[best], float(similarity[best])
        bbox = [round(value, 2) for value in box["bbox"]]
        evidence = {
            **box,
            "bbox": bbox,
            "top5": [
                {"sku_id": skus[i], "score": float(similarity[i])} for i in order[:5]
            ],
        }
        evidence["planned_top5"] = [
            entry["sku_id"] for entry in evidence["top5"] if entry["sku_id"] in planned
        ]
        candidates.append(evidence)
        flag = {"bbox": bbox, "sku_id": sku}
        fraction = (
            reviewed.get(sku, box.get("visible_fraction"))
            if reviewed is not None
            else box.get("visible_fraction")
        )
        evidence["visible_fraction"] = fraction
        if fraction is not None and not 0 <= fraction <= 1:
            raise ValueError(f"Invalid visible fraction for {sku}: {fraction}")

        if score < min_similarity:
            flags.append(flag | {"reason": "low_identity_score"})
        elif sku not in planned:
            flags.append(flag | {"reason": "unexpected_extra"})
        elif fraction is not None and fraction < MIN_VISIBLE:
            flags.append(
                flag
                | {"reason": "below_visibility_threshold", "visible_fraction": fraction}
            )
        elif len(order) > 1 and score - float(similarity[order[1]]) < 0.025:
            flags.append(flag | {"reason": "ambiguous_identity"})
        else:
            item = {"bbox": bbox, "sku_id": sku, "visible_fraction": fraction}
            quality = (len(box["sources"]), score)
            if sku in slots:
                previous_quality, previous_item = slots[sku]
                duplicate = previous_item if quality > previous_quality else item
                flags.append(
                    {
                        "reason": "duplicate_planned_sku",
                        "bbox": duplicate["bbox"],
                        "sku_id": sku,
                    }
                )
                if quality <= previous_quality:
                    continue
            slots[sku] = (quality, item)
    items = [item for _, item in slots.values()]
    for sku in sorted(planned - slots.keys()):
        fraction = reviewed.get(sku) if reviewed is not None else None
        hidden = fraction is not None and fraction < MIN_VISIBLE
        reason = "below_visibility_threshold" if hidden else "missing_planned_sku"
        if not any(
            flag["sku_id"] == sku and flag["reason"] == reason for flag in flags
        ):
            flag = {"reason": reason, "sku_id": sku}
            if hidden:
                flag["visible_fraction"] = fraction
            flags.append(flag)
    for item in items:
        if item["visible_fraction"] is None:
            flags.append(
                {
                    "reason": "visibility_unverified",
                    "sku_id": item["sku_id"],
                    "bbox": item["bbox"],
                }
            )
    return {"items": items, "candidates": candidates, "qa_flags": flags}


class FlorenceDetector:
    def __init__(self, threads):
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        torch.set_num_threads(threads)
        self.torch = torch
        self.model = (
            AutoModelForMultimodalLM.from_pretrained(
                DETECTION_MODEL,
                revision=DETECTION_REVISION,
                use_safetensors=True,
            )
            .to("cpu")
            .eval()
        )
        self.processor = AutoProcessor.from_pretrained(
            DETECTION_MODEL, revision=DETECTION_REVISION
        )

    def detect(self, image, prompt, task):
        with self.torch.inference_mode():
            inputs = self.processor(text=prompt, images=image, return_tensors="pt")
            tokens = self.model.generate(**inputs, max_new_tokens=270, num_beams=1)
        parsed = self.processor.post_process_generation(
            self.processor.batch_decode(tokens, skip_special_tokens=False)[0],
            task=task,
            image_size=image.size,
        )[task]
        return parsed.get("bboxes", []), parsed.get("labels", [])


def clip_ranker(skus, references):
    import torch
    from transformers import CLIPModel, CLIPProcessor

    model = (
        CLIPModel.from_pretrained(RETRIEVAL_MODEL, revision=RETRIEVAL_REVISION)
        .to("cpu")
        .eval()
    )
    processor = CLIPProcessor.from_pretrained(
        RETRIEVAL_MODEL, revision=RETRIEVAL_REVISION
    )

    def encode(images):
        chunks = []
        with torch.inference_mode():
            for start in range(0, len(images), 16):
                group = [
                    ImageOps.pad(
                        image,
                        (224, 224),
                        method=Image.Resampling.BICUBIC,
                        color=(240, 240, 240),
                    )
                    for image in images[start : start + 16]
                ]
                features = model.get_image_features(
                    **processor(images=group, return_tensors="pt")
                )
                vectors = (
                    features if torch.is_tensor(features) else features.pooler_output
                )
                chunks.append(vectors.float().numpy())
        return eh._normalize(np.concatenate(chunks))

    index = read_json(references / "references_index.json")["references"]
    by_sku = {sku: [] for sku in skus}
    for ref in sorted(index, key=lambda ref: ref["source"] == "procedural_fallback"):
        sku = ref["sku_id"]
        if sku not in by_sku or len(by_sku[sku]) >= 4:
            continue
        path = eh._relative_path(references, ref["cutout_path"])
        if not path.is_file():
            path = eh._relative_path(references, ref["raw_path"])
        with Image.open(path) as image:
            bg = Image.new("RGBA", image.size, (240, 240, 240, 255))
            bg.alpha_composite(image.convert("RGBA"))
            by_sku[sku].append(bg.convert("RGB"))
    missing = [sku for sku, images in by_sku.items() if not images]
    if missing:
        raise ValueError(f"Missing CLIP references for {missing}")
    vectors = encode([image for images in by_sku.values() for image in images])
    refs = np.split(
        vectors, np.cumsum([len(images) for images in by_sku.values()])[:-1]
    )
    centroids = eh.Gallery(dict(zip(skus, refs, strict=True))).centroids
    return lambda image, boxes: (
        encode([eh._crop(image, box, 0) for box in boxes]) @ centroids.T
    )


def image_views(image):
    width, height = image.size
    yield image, (0, 0, width, height)
    if max(width, height) <= FLORENCE_SIDE:
        return
    # Overlapping native-pixel tiles complement the resized global pass.
    for x1, x2 in ((0, round(width * 0.65)), (round(width * 0.35), width)):
        for y1, y2 in ((0, round(height * 0.65)), (round(height * 0.35), height)):
            region = x1, y1, x2, y2
            yield image.crop(region), region


def scene_candidates(florence, detector, image, cfg):
    gathered = []
    for view, (x1, y1, x2, y2) in image_views(image):
        boxes, scores, _ = postproc.detect_all(detector, view, cfg)
        onnx = [
            Candidate(boxes[i].tolist(), float(scores[i]), "onnx")
            for i in postproc.select(boxes, scores, cfg)
        ]
        for candidate in [*onnx, *florence_candidates(florence, view)]:
            x, y, right, bottom = candidate.bbox
            if (
                (x1 and x <= 2)
                or (y1 and y <= 2)
                or (x2 < image.width and right >= view.width - 2)
                or (y2 < image.height and bottom >= view.height - 2)
            ):
                continue
            box = clipped_box([x + x1, y + y1, right + x1, bottom + y1], image.size)
            if box is not None:
                gathered.append(Candidate(box, candidate.confidence, candidate.source))
    return fuse_candidates(gathered)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--round", type=int, choices=ROUNDS, required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--manifest", type=Path, default=eh.MANIFEST)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--detector", type=Path, required=True)
    parser.add_argument("--embedder", type=Path)
    parser.add_argument("--identity", choices=("onnx", "clip"), default="onnx")
    parser.add_argument(
        "--config",
        type=Path,
        help="Champion preprocessing config for eval_harness.load_config",
    )
    parser.add_argument("--min-similarity", type=float)
    parser.add_argument(
        "--visibility-review",
        type=Path,
        help='JSON mapping scene IDs to {"image_sha256": ..., "fractions": {sku_id: fraction}}',
    )
    args = parser.parse_args(argv)
    if args.identity == "onnx" and args.embedder is None:
        parser.error("--embedder is required for --identity onnx")
    threshold = (
        args.min_similarity
        if args.min_similarity is not None
        else 0.5
        if args.identity == "onnx"
        else 0.55
    )
    if not -1 <= threshold <= 1:
        parser.error("--min-similarity must be in [-1, 1]")
    directory = round_directory(args.root, args.round)
    plan = read_json(directory / "scene_plan.json")
    scenes = plan["scenes"]
    if plan["benchmark_round"] != args.round or [
        row["scene_id"] for row in scenes
    ] != scene_ids(args.round):
        parser.error("Scene plan IDs do not match the selected round")
    manifest = read_json(args.manifest)
    skus = sorted(manifest["seen_skus"] + manifest["unseen_skus"])
    reviews = read_json(args.visibility_review) if args.visibility_review else {}
    if set(reviews) - set(scene_ids(args.round)):
        parser.error("Visibility review contains scene IDs outside the selected round")

    import onnxruntime as ort

    cfg = eh.load_config(args.config)
    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    detector = ort.InferenceSession(
        str(args.detector), options, providers=["CPUExecutionProvider"]
    )
    florence = FlorenceDetector(cfg["cpu_threads"])
    if args.identity == "onnx":
        embedder = ort.InferenceSession(
            str(args.embedder), options, providers=["CPUExecutionProvider"]
        )
        refs, gallery_hash = eh._enroll(embedder, args.references, skus, cfg)
        gallery = eh.Gallery(refs)

        def ranker(image, boxes):
            vectors, _ = eh._embed_boxes(embedder, image, boxes, cfg)
            return vectors @ gallery.centroids.T
    else:
        ranker = clip_ranker(skus, args.references)
        gallery_hash = None

    detect_cfg = cfg | {
        "detector_conf": 0.10,
        "detector_nms_iou": 0.65,
        "min_box_side": 1,
    }
    provenance = {
        "detector_sha256": eh.sha256_file(args.detector),
        "florence_model": DETECTION_MODEL,
        "identity": args.identity,
        "embedder_sha256": eh.sha256_file(args.embedder)
        if args.identity == "onnx"
        else None,
        "gallery_sha256": gallery_hash,
        "identity_threshold": threshold,
    }
    needs_review = 0
    for scene in scenes:
        key = scene["scene_id"]
        path = directory / f"{key}.jpg"
        digest = eh.sha256_file(path)
        review = reviews.get(key)
        fractions = None
        if review is not None:
            fractions = review["fractions"]
            if (
                review["image_sha256"] != digest
                or set(fractions) - set(scene["skus"])
                or any(
                    type(value) not in (int, float) or not 0 <= value <= 1
                    for value in fractions.values()
                )
            ):
                raise ValueError(f"Invalid or stale visibility review for {key}")
        with Image.open(path) as photo:
            image = photo.convert("RGB")
        boxes = scene_candidates(florence, detector, image, detect_cfg)
        scores = (
            ranker(image, [row["bbox"] for row in boxes])
            if boxes
            else np.empty((0, len(skus)))
        )
        output = assign_items(boxes, scores, skus, scene["skus"], threshold, fractions)
        needs_review += bool(output["qa_flags"])
        write_json(
            directory / "annotations" / f"{key}.json",
            output
            | {
                "scene_id": key,
                "annotation_version": ANNOTATION_VERSION,
                "image_sha256": digest,
                "image_size": list(image.size),
                "models": provenance,
            },
        )
    print(f"Annotated {len(scenes)} scenes. {needs_review} have QA flags.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
