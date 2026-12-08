#!/usr/bin/env python3
"""Propose modal product boxes and write per-scene identity and visibility QA."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
import socket
import io
import urllib.error
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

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
JEV_MODEL = "jev-latest"
JEV_URL = "https://api.typesafe.ai/v1/systemone"
SAM_MODEL = "sam-3.1"
META_URL = "https://api.meta.ai/v1"
JEV_MIN_PRESENCE = 0.45
SAM_MATCH_IOU = 0.45
SAM_MIN_CONF = 0.30
SAM_MAX_AREA = 0.75
SAM_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
SAM_BOX = re.compile(
    r"<\|box;"
    + ";".join(
        rf"{field}=({SAM_NUMBER})" for field in ("x1", "y1", "x2", "y2", "w", "h", "c")
    )
    + r"\|>"
)
CHOICE_NONE = "none_background"


@dataclass(frozen=True)
class Candidate:
    bbox: list[float]
    confidence: float
    source: str


@dataclass(frozen=True)
class JevItem:
    sku_id: str
    present_prob: float
    box_conf: float
    bbox: list[float] | None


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


def api_key(name, file):
    value = os.environ.get(name)
    if value is None and file.is_file():
        for line in file.read_text(encoding="utf-8").splitlines():
            key, _, raw = line.strip().removeprefix("export ").partition("=")
            if key.strip() == name:
                try:
                    (value,) = shlex.split(raw, comments=True)
                except ValueError:
                    raise ValueError(f"Invalid {name} in {file}") from None
    value = (value or "").strip()
    if not value:
        raise ValueError(f"Set {name} or add it to {file}")
    if not re.fullmatch(r"[!-~]+", value):
        raise ValueError(f"Invalid {name}")
    return value


def multipart_request(url, headers, fields, images):
    boundary = uuid4().hex
    body = []
    for name, content_type, data in fields:
        body.extend(
            [
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                data,
                b"\r\n",
            ]
        )
    for entry in images:
        name, path = entry[:2]
        data_override = entry[2] if len(entry) > 2 else None
        extension = ".jpg" if data_override is not None else path.suffix.lower()
        content_type = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }.get(extension, "application/octet-stream")
        body.extend(
            [
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{name}{extension if content_type.startswith("image/") else ""}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                data_override if data_override is not None else path.read_bytes(),
                b"\r\n",
            ]
        )
    body.append(f"--{boundary}--\r\n".encode())
    return Request(
        url,
        method="POST",
        headers=headers | {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        data=b"".join(body),
    )


def http_request(request, *, timeout):
    for attempt in range(3):
        try:
            return urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            if attempt == 2:
                raise
        time.sleep(0.2 * (2**attempt))


def jpeg_bytes(image):
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=92)
    return output.getvalue()


def jev_image_parts(photo, references):
    with Image.open(photo) as source:
        scene = source.convert("RGB")
    if min(scene.size) < 256:
        scale = 256 / min(scene.size)
        scene = scene.resize(
            (round(scene.width * scale), round(scene.height * scale)),
            Image.Resampling.LANCZOS,
        )
        scene_data = jpeg_bytes(scene)
    else:
        scene_data = None
    ref_data = {}
    for sku, path in references.items():
        with Image.open(path) as source:
            normalize = (
                min(source.size) < 256
                or source.format != "JPEG"
                or source.mode != "RGB"
            )
            image = source.convert("RGB")
        if normalize:
            side = max(384, image.width, image.height)
            canvas = Image.new("RGB", (side, side), (240, 240, 240))
            canvas.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
            image = canvas
        ref_data[sku] = jpeg_bytes(image)
    return scene_data, ref_data


def jev_detect(photo, size, references, key):
    scene_data, normalized_refs = jev_image_parts(photo, references)
    state = {"checkout_photo": "scene_img", "reference_products": {}}
    assets = {"scene_img": {"type": "image", "part": "scene_file"}}
    images = [("scene_file", photo, scene_data)]
    questions = {}
    for i, (sku, ref) in enumerate(references.items()):
        ref_key, part = f"ref_img_{i}", f"ref_file_{i}"
        state["reference_products"][sku] = ref_key
        assets[ref_key] = {"type": "image", "part": part}
        images.append((part, ref, normalized_refs[sku]))
        product = f"product on the counter in `checkout_photo` matching `reference_products[{sku}]`"
        questions[f"present_{i}"] = {
            "type": "noul",
            "instructions": f"Is the foreground {product} visible?",
        }
        questions[f"box_{i}"] = {
            "type": "box",
            "instructions": f"The visible extent of the foreground {product}",
        }
    payload = {
        "model": JEV_MODEL,
        "state": state,
        "assets": assets,
        "questions": questions,
    }
    request = multipart_request(
        JEV_URL,
        {"Authorization": f"Bearer {key}", "TypeSafe-Danger-Zone-Images": "true"},
        [("request", "application/json", json.dumps(payload).encode())],
        images,
    )
    with http_request(request, timeout=180) as response:
        answers = json.load(response)["answers"]
    width, height = size
    detections = []
    for i, sku in enumerate(references):
        present_prob = answers[f"present_{i}"]["noul"]
        if type(present_prob) not in (int, float) or not 0 <= present_prob <= 1:
            raise ValueError(f"Invalid Jev presence probability for {sku}")
        answer = answers.get(f"box_{i}") or {}
        conf = answer.get("confidence", 0.0)
        if type(conf) not in (int, float) or not 0 <= conf <= 1:
            raise ValueError(f"Invalid Jev box confidence for {sku}")
        box = answer.get("box")
        bbox = None
        if isinstance(box, dict):
            coords = [box.get(edge) for edge in ("left", "top", "right", "bottom")]
            if all(type(value) in (int, float) for value in coords):
                bbox = clipped_box(
                    [
                        value * scale
                        for value, scale in zip(coords, (width, height) * 2)
                    ],
                    size,
                )
        detections.append(JevItem(sku, present_prob, conf, bbox))
    return detections


def catalog_descriptions():
    catalog = read_json(
        Path(__file__).resolve().parents[1] / "data/catalog_100_vn_skus.json"
    )
    result = {}
    for row in catalog["skus"]:
        sku = row["id"]
        display = row.get("display_name") or row.get("name_vi") or row.get("name_en")
        parts = [row.get("brand"), display]
        if row.get("name_en") and row["name_en"] != display:
            parts.append(row["name_en"])
        parts.extend(str(row[key]) for key in ("size", "variant") if row.get(key))
        result[sku] = " ".join(
            dict.fromkeys(part.strip() for part in parts if part and part.strip())
        )
    return result


def choice_crop(image, bbox):
    crop = image.crop(tuple(map(round, bbox)))
    scale = min(384 / crop.width, 384 / crop.height)
    resized = crop.resize(
        (round(crop.width * scale), round(crop.height * scale)),
        Image.Resampling.LANCZOS,
    )
    canvas = Image.new("RGB", (384, 384), (240, 240, 240))
    canvas.paste(resized, ((384 - resized.width) // 2, (384 - resized.height) // 2))
    return jpeg_bytes(canvas)


def jev_choose_crops(image, boxes, planned, key, descriptions):
    candidates = sorted(
        (
            box
            for box in boxes
            if (box.bbox[2] - box.bbox[0]) * (box.bbox[3] - box.bbox[1])
            <= SAM_MAX_AREA * image.width * image.height
        ),
        key=lambda box: -box.confidence,
    )[: max(len(planned) + 6, 12)]
    if not candidates:
        return []
    criteria = {sku: descriptions.get(sku, sku) for sku in planned}
    criteria[CHOICE_NONE] = (
        "Not one of the listed products (background object, glass reflection, receipt, banknote, plastic bag, hand, or counter)"
    )
    images = [
        (f"crop_{i}", None, choice_crop(image, box.bbox))
        for i, box in enumerate(candidates)
    ]
    assets = {
        f"crop_{i}": {"type": "image", "part": f"crop_{i}"}
        for i in range(len(candidates))
    }
    state = {
        "items": {
            f"item_{i}": {"crop_image": f"crop_{i}"} for i in range(len(candidates))
        }
    }
    questions = {
        f"sku_{i}": {
            "type": "choice",
            "criteria": criteria,
            "instructions": f"Identify the product visible in `items.item_{i}.crop_image`. Match brand, packaging and variant.",
        }
        for i in range(len(candidates))
    }
    payload = {
        "model": JEV_MODEL,
        "state": state,
        "assets": assets,
        "questions": questions,
    }
    request = multipart_request(
        JEV_URL,
        {"Authorization": f"Bearer {key}", "TypeSafe-Danger-Zone-Images": "true"},
        [("request", "application/json", json.dumps(payload).encode())],
        images,
    )
    with http_request(request, timeout=180) as response:
        answers = json.load(response)["answers"]
    rows = []
    for i in range(len(candidates)):
        answer = answers[f"sku_{i}"]
        choice = answer.get("choice")
        distribution = answer.get("probabilities", answer.get("scores", {}))
        if not isinstance(distribution, dict):
            distribution = {}
        scores = {}
        for sku in [*planned, CHOICE_NONE]:
            score = distribution.get(sku, 0.0)
            if type(score) not in (int, float) or not 0 <= score <= 1:
                raise ValueError(f"Invalid Jev choice probability for crop {i}")
            scores[sku] = float(score)
        prob = answer.get("prob", scores.get(choice))
        if (
            choice not in criteria
            or type(prob) not in (int, float)
            or not 0 <= prob <= 1
        ):
            raise ValueError(f"Invalid Jev choice answer for crop {i}")
        scores[choice] = float(prob)
        rows.append((candidates[i], choice, prob, scores))
    return rows


def assign_choice_boxes(rows, planned, reviewed=None):
    # Exact DP over planned SKU subsets; crop count is capped at planned + 6.
    states = {0: (0.0, [])}
    for box, choice, prob, scores in rows:
        next_states = dict(states)
        for mask, (total, picked) in states.items():
            for sku in planned:
                bit = 1 << planned.index(sku)
                score = scores.get(sku, 0.0)
                if mask & bit or not (
                    (score >= JEV_MIN_PRESENCE and score > scores.get(CHOICE_NONE, 0.0))
                    or (choice == sku and score >= 0.35)
                ):
                    continue
                candidate = (total + score, picked + [(box, sku, score)])
                if (
                    bit | mask not in next_states
                    or candidate[0] > next_states[bit | mask][0]
                ):
                    next_states[bit | mask] = candidate
        states = next_states
    _, chosen = max(states.values(), key=lambda value: value[0])
    by_sku = {sku: (box, score) for box, sku, score in chosen}
    items, flags = [], []
    for sku in planned:
        fraction = (reviewed or {}).get(sku)
        pair = by_sku.get(sku)
        if pair is None:
            flags.append(
                {
                    "sku_id": sku,
                    "reason": "below_visibility_threshold",
                    "visible_fraction": fraction,
                }
                if fraction is not None and fraction < MIN_VISIBLE
                else {"sku_id": sku, "reason": "missing_planned_sku"}
            )
            continue
        box, score = pair
        if fraction is not None and fraction < MIN_VISIBLE:
            flags.append(
                {
                    "sku_id": sku,
                    "bbox": box.bbox,
                    "reason": "below_visibility_threshold",
                    "visible_fraction": fraction,
                }
            )
            continue
        items.append(
            {
                "sku_id": sku,
                "bbox": box.bbox,
                "present_prob": score,
                "box_conf": box.confidence,
                "sam_conf": box.confidence,
                "sam_iou": 1.0,
                "source": "sam+jev_choice",
                "visible_fraction": fraction,
            }
        )
        if fraction is None:
            flags.append(
                {"sku_id": sku, "reason": "visibility_unverified", "bbox": box.bbox}
            )
    return {"items": items, "candidates": [], "qa_flags": flags}


def parse_sam_stream(stream, size):
    boxes = []
    finished = False
    event_type = None
    data = []
    for raw in chain(stream, (b"\n",)):
        line = raw.decode("utf-8").rstrip("\r\n")
        if line:
            field, _, value = line.partition(":")
            if field == "data":
                data.append(value.removeprefix(" "))
            elif field == "event":
                event_type = value.strip()
            continue
        if not data:
            event_type = None
            continue
        payload = "\n".join(data)
        data.clear()
        if payload == "[DONE]":
            break
        event = json.loads(payload)
        kind = event.get("type", event_type)
        event_type = None
        if kind in {"error", "response.failed", "response.incomplete"}:
            raise ValueError("SAM segmentation failed")
        if kind == "response.completed":
            finished = True
        if kind != "response.output_text.done":
            continue
        finished = True
        for match in SAM_BOX.finditer(event["text"]):
            x1, y1, x2, y2, width, height, confidence = map(float, match.groups())
            if not (
                SAM_MIN_CONF <= confidence <= 1
                and 0 < width < float("inf")
                and 0 < height < float("inf")
            ):
                continue
            sx, sy = size[0] / width, size[1] / height
            box = clipped_box([x1 * sx, y1 * sy, x2 * sx, y2 * sy], size)
            if box is not None:
                boxes.append(Candidate(box, confidence, "sam"))
    if not finished:
        raise ValueError("SAM segmentation stream is incomplete")
    return boxes


def sam_detect(photo, size, key):
    headers = {"Authorization": f"Bearer {key}"}
    upload = multipart_request(
        f"{META_URL}/files",
        headers,
        [("purpose", "text/plain", b"user_data")],
        [("file", photo)],
    )
    with http_request(upload, timeout=180) as response:
        file_id = json.load(response)["id"]
    payload = {
        "model": SAM_MODEL,
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "product"},
                    {"type": "input_image", "file_id": file_id},
                ],
            }
        ],
        "stream": True,
        "metadata": {"mask_encoding": "lossless", "include_confidence": "true"},
    }
    request = Request(
        f"{META_URL}/responses",
        method="POST",
        headers=headers
        | {"Content-Type": "application/json", "Accept": "text/event-stream"},
        data=json.dumps(payload).encode(),
    )
    with http_request(request, timeout=180) as response:
        return parse_sam_stream(response, size)


def fuse_jev_sam(detections, sam_boxes, size, reviewed=None):
    max_area = SAM_MAX_AREA * size[0] * size[1]
    available = [
        box
        for box in sam_boxes
        if (box.bbox[2] - box.bbox[0]) * (box.bbox[3] - box.bbox[1]) <= max_area
    ]
    items, candidates, flags = [], [], []
    for jev in sorted(detections, key=lambda row: -(row.present_prob * row.box_conf)):
        sku = jev.sku_id
        fraction = (reviewed or {}).get(sku)
        identity = {
            "sku_id": sku,
            "present_prob": jev.present_prob,
            "box_conf": jev.box_conf,
        }
        missing = jev.present_prob < JEV_MIN_PRESENCE or jev.bbox is None
        if missing:
            flags.append(identity | {"reason": "missing_planned_sku"})
        if fraction is not None and fraction < MIN_VISIBLE:
            flags.append(
                identity
                | {"reason": "below_visibility_threshold", "visible_fraction": fraction}
            )
            continue
        if missing:
            continue
        ious = eh._iou_matrix(
            np.asarray([jev.bbox], dtype=float),
            np.asarray([box.bbox for box in available], dtype=float),
        )[0]
        best = int(ious.argmax()) if len(ious) else None
        best_iou = float(ious[best]) if best is not None else 0.0
        evidence = identity | {"sam_iou": best_iou, "bbox": jev.bbox, "source": "jev"}
        if best is not None and best_iou >= SAM_MATCH_IOU:
            sam = available.pop(best)
            evidence.update(bbox=sam.bbox, source="jev+sam", sam_conf=sam.confidence)
        else:
            flags.append(
                evidence
                | {
                    "reason": "low_jev_sam_confidence",
                    "low_presence": jev.present_prob < 0.65,
                    "low_box_confidence": jev.box_conf < 0.50,
                }
            )
        if fraction is None:
            flags.append(
                {
                    "sku_id": sku,
                    "reason": "visibility_unverified",
                    "bbox": evidence["bbox"],
                }
            )
        items.append(evidence | {"visible_fraction": fraction})
        candidates.append(evidence | {"jev_bbox": jev.bbox})
    return {"items": items, "candidates": candidates, "qa_flags": flags}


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


def florence_onnx_backend(args, parser):
    if args.detector is None:
        parser.error("--detector is required for --backend florence-onnx")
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
    manifest = read_json(args.manifest)
    skus = sorted(manifest["seen_skus"] + manifest["unseen_skus"])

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

    def annotate(_path, image, scene, fractions):
        boxes = scene_candidates(florence, detector, image, detect_cfg)
        scores = (
            ranker(image, [row["bbox"] for row in boxes])
            if boxes
            else np.empty((0, len(skus)))
        )
        return assign_items(boxes, scores, skus, scene["skus"], threshold, fractions)

    return annotate, provenance


def jev_sam_backend(references, scenes):
    config = Path.home() / ".config"
    jev_key = api_key("TYPESAFE_API_KEY", config / "typesafe/typesafe.env")
    sam_key = api_key("META_AI_API_KEY", config / "taphoa-ml/secrets.env")
    planned = {sku for scene in scenes for sku in scene["skus"]}
    paths = {}
    index = read_json(references / "references_index.json")["references"]
    for ref in sorted(index, key=lambda row: row["source"] == "procedural_fallback"):
        sku = ref["sku_id"]
        if sku not in planned or sku in paths:
            continue
        for field in ("raw_path", "cutout_path"):
            if ref.get(field):
                path = eh._relative_path(references, ref[field])
                if path.is_file():
                    paths[sku] = path
                    break
    if missing := planned - paths.keys():
        raise ValueError(f"Missing Jev references for {', '.join(sorted(missing))}")

    def annotate(path, image, scene, fractions):
        detections = jev_detect(
            path, image.size, {sku: paths[sku] for sku in scene["skus"]}, jev_key
        )
        sam_boxes = sam_detect(path, image.size, sam_key)
        return fuse_jev_sam(detections, sam_boxes, image.size, fractions)

    return annotate, {
        "backend": "jev-sam",
        "jev_model": JEV_MODEL,
        "sam_model": SAM_MODEL,
    }


def sam_jev_choice_backend(references, scenes):
    config = Path.home() / ".config"
    jev_key = api_key("TYPESAFE_API_KEY", config / "typesafe/typesafe.env")
    sam_key = api_key("META_AI_API_KEY", config / "taphoa-ml/secrets.env")
    descriptions = catalog_descriptions()

    def annotate(path, image, scene, fractions):
        boxes = sam_detect(path, image.size, sam_key)
        rows = jev_choose_crops(
            image, boxes, list(scene["skus"]), jev_key, descriptions
        )
        return assign_choice_boxes(rows, list(scene["skus"]), fractions)

    return annotate, {
        "backend": "sam-jev-choice",
        "jev_model": JEV_MODEL,
        "sam_model": SAM_MODEL,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--round", type=int, choices=ROUNDS, required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--backend",
        choices=("jev-sam", "sam-jev-choice", "florence-onnx"),
        default="jev-sam",
    )
    parser.add_argument("--manifest", type=Path, default=eh.MANIFEST)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--detector", type=Path, help="Detector ONNX for florence-onnx")
    parser.add_argument("--embedder", type=Path)
    parser.add_argument("--identity", choices=("onnx", "clip"), default="onnx")
    parser.add_argument(
        "--config",
        type=Path,
        help="Champion preprocessing config for eval_harness.load_config",
    )
    parser.add_argument("--min-similarity", type=float)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--scene-ids", help="Comma-separated scene IDs to annotate")
    parser.add_argument(
        "--visibility-review",
        type=Path,
        help='JSON mapping scene IDs to {"image_sha256": ..., "fractions": {sku_id: fraction}}',
    )
    args = parser.parse_args(argv)
    directory = round_directory(args.root, args.round)
    plan = read_json(directory / "scene_plan.json")
    scenes = plan["scenes"]
    if plan["benchmark_round"] != args.round or [
        row["scene_id"] for row in scenes
    ] != scene_ids(args.round):
        parser.error("Scene plan IDs do not match the selected round")
    if args.scene_ids:
        selected = {
            value.strip() for value in args.scene_ids.split(",") if value.strip()
        }
        if not selected or selected - set(scene_ids(args.round)):
            parser.error("--scene-ids must contain IDs from the selected round")
        scenes = [scene for scene in scenes if scene["scene_id"] in selected]
    reviews = read_json(args.visibility_review) if args.visibility_review else {}
    if set(reviews) - set(scene_ids(args.round)):
        parser.error("Visibility review contains scene IDs outside the selected round")
    if args.backend == "florence-onnx":
        annotate, provenance = florence_onnx_backend(args, parser)
    elif args.backend == "sam-jev-choice":
        annotate, provenance = sam_jev_choice_backend(args.references, scenes)
    else:
        annotate, provenance = jev_sam_backend(args.references, scenes)

    needs_review = 0
    completed = 0
    for scene in scenes:
        key = scene["scene_id"]
        path = directory / f"{key}.jpg"
        digest = eh.sha256_file(path)
        output_path = directory / "annotations" / f"{key}.json"
        if args.resume and output_path.is_file():
            existing = read_json(output_path)
            if (
                existing.get("image_sha256") == digest
                and existing.get("annotation_version") == ANNOTATION_VERSION
            ):
                completed += 1
                needs_review += bool(existing.get("qa_flags"))
                continue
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
        output = annotate(path, image, scene, fractions)
        needs_review += bool(output["qa_flags"])
        write_json(
            output_path,
            output
            | {
                "scene_id": key,
                "annotation_version": ANNOTATION_VERSION,
                "image_sha256": digest,
                "image_size": list(image.size),
                "models": provenance,
            },
        )
        completed += 1
    print(f"Annotated {completed} scenes. {needs_review} have QA flags.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
