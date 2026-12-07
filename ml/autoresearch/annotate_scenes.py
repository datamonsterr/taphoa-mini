"""Make benchmark labels offline with a pretrained detector and CLIP reference matching."""
from __future__ import annotations

from collections import defaultdict
import os

import numpy as np
from PIL import Image, ImageOps
from scipy.optimize import linear_sum_assignment

DETECTION_MODEL = "florence-community/Florence-2-base-ft"
RETRIEVAL_MODEL = "openai/clip-vit-base-patch32"
DETECTION_REVISION = "main"
RETRIEVAL_REVISION = "3d74acf9a28c67741b2f4f2ea7635f0aaf6f0268"
ANNOTATOR = f"{DETECTION_MODEL} + {RETRIEVAL_MODEL}"
ANNOTATION_VERSION = 2
BACKGROUND_LABELS = frozenset({
    "table", "dining table", "cabinetry", "person", "man", "woman",
    "shelf", "bookcase", "desk", "countertop", "furniture", "wall",
    "floor", "kitchenware", "couch", "chair",
})


def overlap(box, boxes):
    low = np.maximum(box[:2], boxes[:, :2])
    high = np.minimum(box[2:], boxes[:, 2:])
    intersection = np.maximum(0, high - low).prod(axis=1)
    area = (boxes[:, 2:] - boxes[:, :2]).prod(axis=1)
    return intersection / np.maximum((box[2:] - box[:2]).prod() + area - intersection, 1)


def candidate_boxes(boxes, width, height):
    bounds = np.array([width, height, width, height])
    found = []
    for coordinates in boxes:
        box = np.clip(coordinates, 0, bounds)
        size = (box[2:] - box[:2]) / bounds[:2]
        if min(size) < 0.036 or not 0.003 <= size.prod() <= 0.86:
            continue
        if found and (overlap(box, np.asarray(found)) > 0.72).any():
            continue
        found.append(box)
    return np.asarray(found, dtype=np.float32).reshape(-1, 4)


class LocalAnnotator:
    def __init__(self, catalog, references, threads):
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor, CLIPModel, CLIPProcessor

        torch.set_num_threads(threads)
        self.torch = torch
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.detector = AutoModelForMultimodalLM.from_pretrained(
            DETECTION_MODEL, revision=DETECTION_REVISION, use_safetensors=True,
        ).to(self.device).eval()
        self.detection_processor = AutoProcessor.from_pretrained(DETECTION_MODEL, revision=DETECTION_REVISION)
        self.clip = CLIPModel.from_pretrained(
            CLIP_MODEL := RETRIEVAL_MODEL, revision=RETRIEVAL_REVISION,
        ).to(self.device).eval()
        self.clip_processor = CLIPProcessor.from_pretrained(CLIP_MODEL, revision=RETRIEVAL_REVISION)

        import json
        index = json.loads((references / "references_index.json").read_text())
        by_sku = defaultdict(list)
        for ref in index["references"]:
            if ref["source"] != "procedural_fallback":
                by_sku[ref["sku_id"]].append(ref)
        self.skus = sorted(catalog)
        titles = [f"a photo of {catalog[sku]['name_en']}, a Vietnamese retail product" for sku in self.skus]
        with torch.inference_mode():
            tokens = self.clip_processor(text=titles, return_tensors="pt", padding=True, truncation=True).to(self.device)
            self.text_vectors = self.vector_rows(self.clip.get_text_features(**tokens))
        images = []
        positions = []
        for pos, sku in enumerate(self.skus):
            for ref in by_sku[sku][:4]:
                path = references / ref["cutout_path"]
                if not path.is_file():
                    path = references / ref["raw_path"]
                with Image.open(path) as image:
                    rgba = image.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (235, 235, 235, 255))
                    bg.alpha_composite(rgba)
                    images.append(bg.convert("RGB"))
                positions.append(pos)
        vectors = self.image_vectors(images)
        self.visual_vectors = np.zeros_like(self.text_vectors)
        np.add.at(self.visual_vectors, positions, vectors)
        self.visual_vectors /= np.maximum(np.linalg.norm(self.visual_vectors, axis=1, keepdims=True), 1e-8)

    def vector_rows(self, output):
        features = output if self.torch.is_tensor(output) else output.pooler_output
        return self.torch.nn.functional.normalize(features, dim=-1).float().cpu().numpy()

    def image_vectors(self, images):
        vectors = []
        with self.torch.inference_mode():
            for start in range(0, len(images), 24):
                group = [ImageOps.pad(image, (224, 224), color=(235, 235, 235),
                                      method=Image.Resampling.BICUBIC) for image in images[start:start + 24]]
                pixels = self.clip_processor(images=group, return_tensors="pt")["pixel_values"].to(self.device)
                vectors.append(self.vector_rows(self.clip.get_image_features(pixel_values=pixels)))
        return np.concatenate(vectors)

    def detect(self, image, prompt, task):
        small = image.copy()
        small.thumbnail((768, 768), Image.Resampling.LANCZOS)
        with self.torch.inference_mode():
            inputs = self.detection_processor(text=prompt, images=small, return_tensors="pt").to(self.device)
            predicted = self.detector.generate(**inputs, max_new_tokens=270, num_beams=1)
        parsed = self.detection_processor.post_process_generation(
            self.detection_processor.batch_decode(predicted, skip_special_tokens=False)[0],
            task=task, image_size=image.size,
        )[task]
        return parsed.get("bboxes", []), parsed.get("labels", [])

    def label(self, image, planned, unseen):
        width, height = image.size
        od_boxes, od_labels = self.detect(image, "<OD>", "<OD>")
        filtered_od = [box for box, lbl in zip(od_boxes, od_labels) if lbl.lower() not in BACKGROUND_LABELS]
        task = "<CAPTION_TO_PHRASE_GROUNDING>"
        grounded, _ = self.detect(
            image, task + "a bottle, a can, a box, a carton, a package, a bag of snacks, a packet", task,
        )
        candidates = candidate_boxes([*filtered_od, *grounded], width, height)
        if not len(candidates):
            return []
        crops = [image.crop((int(x), int(y), int(np.ceil(X)), int(np.ceil(Y)))) for x, y, X, Y in candidates]
        features = self.image_vectors(crops)
        text = features @ self.text_vectors.T
        visual = features @ self.visual_vectors.T
        has_visual = np.linalg.norm(self.visual_vectors, axis=1) > 0
        # Map CLIP text similarities to the visual similarity scale for ref-less SKUs.
        scaled_text = 2 * text
        similarity = np.where(has_visual, 0.72 * visual + 0.28 * scaled_text, scaled_text)
        sku_indices = [self.skus.index(sku) for sku in planned]
        chosen, identities = linear_sum_assignment(similarity[:, sku_indices], maximize=True)
        result = [{"sku_id": planned[identity], "bbox": candidates[box].round(2).tolist()}
                  for box, identity in zip(chosen, identities, strict=True)]
        # A strong match to an exact unseen reference can identify a foreground
        # extra independently of the scene plan. Weaker matches stay unlabeled.
        for box in sorted(set(range(len(candidates))) - set(chosen)):
            best = int(np.argmax(similarity[box]))
            sku = self.skus[best]
            if (sku in unseen and sku not in planned and visual[box, best] >= 0.80
                    and similarity[box, best] - np.sort(similarity[box])[-2] >= 0.035):
                result.append({"sku_id": sku, "bbox": candidates[box].round(2).tolist()})
        return result
