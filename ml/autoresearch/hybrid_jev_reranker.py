#!/usr/bin/env python3
"""Benchmark Jev against fixed iter_013 visual detections and enrolled SKU galleries."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import random
import shlex
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import numpy as np
from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh

STORAGE = Path("/media/storage/cache/taphoa-ml")
OUTPUT = STORAGE / "hybrid_vision_jev"
HOME_CACHE = Path.home() / ".cache/taphoa-ml"
CATALOG = Path(__file__).resolve().parents[1] / "data/catalog_100_vn_skus.json"
AUDIT = CATALOG.parents[1] / "reports/gallery_audit/gallery_audit_v2.json"
JEV_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-latest"
EXPECTED_MODEL = "jev-1.14.0"
ABSTAIN = "insufficient_evidence"
AMBIGUOUS = (0.08, 0.65)
GATES = ((0.03, 0.55), (0.05, 0.60), AMBIGUOUS, (0.12, 0.75))
TEMPERATURES = (0.03, 0.08, 0.15)
WEIGHTS = (0.25, 0.50, 0.75, 1.00)
SIGLIP_MODEL = "google/siglip2-base-patch16-224"
SIGLIP_REVISION = "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"
SIGLIP_SNAPSHOT = (
    STORAGE
    / "hf_cache/hub/models--google--siglip2-base-patch16-224/snapshots"
    / SIGLIP_REVISION
)
CACHE_FORMAT = 1


def read_json(path):
    return json.loads(path.read_bytes())


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")


def file_put(path, write):
    """Publish only complete cache entries. An interrupted writer leaves no hit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            write(handle)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, value):
    file_put(path, lambda handle: handle.write(json_bytes(value)))


def letterbox_jpeg(image: Image.Image) -> bytes:
    backdrop = Image.new("RGBA", image.size, (240, 240, 240, 255))
    backdrop.alpha_composite(image.convert("RGBA"))
    canvas, _, _ = eh._resize_canvas(
        backdrop.convert("RGB"), 384, 384, (240, 240, 240), Image.Resampling.LANCZOS
    )
    output = io.BytesIO()
    canvas.save(output, format="JPEG", quality=92)
    return output.getvalue()


def shuffled_candidates(candidates):
    # Canonicalizing before shuffling prevents a fixed permutation from encoding vision rank.
    order = sorted(set(candidates))
    random.Random(42).shuffle(order)
    return order


@dataclass(frozen=True)
class ChoiceRequest:
    request: Request = field(repr=False)
    options: dict[str, dict[str, str]]
    digest: str


def typesafe_key(path):
    value = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if not value and path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, _, raw = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "TYPESAFE_API_KEY":
                try:
                    (value,) = shlex.split(raw, comments=True)
                except ValueError:
                    raise ValueError("Invalid TYPESAFE_API_KEY setting") from None
    if not value:
        raise ValueError(
            "Set TYPESAFE_API_KEY or add it to ~/.config/typesafe/typesafe.env"
        )
    if any(char < "!" or char > "~" for char in value):
        raise ValueError("Invalid TYPESAFE_API_KEY setting")
    return value


def build_choice_request(key, crops, names, *, packshots=None, abstain=False):
    """Build one multipart call using already letterboxed JPEG paths."""
    if not crops:
        raise ValueError("A choice request needs at least one crop")
    packshots = packshots or {}
    payload = {"model": JEV_MODEL, "state": {}, "assets": {}, "questions": {}}
    images = []
    options = {}

    def asset(part, path):
        with Image.open(path) as image:
            if (image.format, image.mode, image.size) != ("JPEG", "RGB", (384, 384)):
                raise ValueError("TypeSafe image parts must be 384×384 RGB JPEGs")
        payload["assets"][part] = {"type": "image", "part": part}
        images.append((part, path))
        return part

    crop_assets = [asset(f"crop_{i}", path) for i, (path, _) in enumerate(crops)]
    refs = {}
    for i, ((_, candidates), part) in enumerate(zip(crops, crop_assets, strict=True)):
        question = f"item_{i}"
        payload["state"][question] = part
        options[question] = dict(zip("abcdefgh", shuffled_candidates(candidates)))
        if not candidates or len(options[question]) != len(candidates):
            raise ValueError(
                "A choice request requires one to eight distinct candidates"
            )
        criteria = {}
        for option, sku in options[question].items():
            name = names[sku]
            if sku in packshots:
                if sku not in refs:
                    ref = asset(f"ref_{len(refs)}", packshots[sku])
                    payload["state"][ref] = ref
                    refs[sku] = ref
                name += f". Reference packshot: `{refs[sku]}`."
            criteria[option] = name
        if abstain:
            criteria[ABSTAIN] = (
                "The crop does not contain enough evidence to identify one candidate."
            )
        payload["questions"][question] = {
            "type": "choice",
            "instructions": (
                f"Identify the foreground retail product in `{part}` for `{question}`. "
                "Match visible brand, packaging and variant to one candidate."
            ),
            "criteria": criteria,
        }

    raw = json_bytes(payload)
    digest = hashlib.sha256(raw)
    boundary = uuid4().hex
    body = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="request"\r\n'
        "Content-Type: application/json\r\n\r\n".encode(),
        raw,
        b"\r\n",
    ]
    for part, path in images:
        jpeg = path.read_bytes()
        digest.update(hashlib.sha256(jpeg).digest())
        body.extend(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{part}"; '
                f'filename="{part}.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'.encode(),
                jpeg,
                b"\r\n",
            )
        )
    body.append(f"--{boundary}--\r\n".encode())
    request = Request(
        JEV_URL,
        data=b"".join(body),
        headers={
            "Authorization": f"Bearer {key}",
            "TypeSafe-Danger-Zone-Images": "true",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    return ChoiceRequest(request, options, digest.hexdigest())


def request_jev(request):
    """Measure the complete HTTP exchange and retry only throttling/transient failures."""
    start = time.perf_counter()
    for attempt in range(4):
        try:
            with urlopen(request, timeout=90) as response:
                raw = json.load(response)
            return raw, (time.perf_counter() - start) * 1000
        except HTTPError as exc:
            code = exc.code
            if code not in (429, 500, 502, 503, 504) or attempt == 3:
                # Do not include request headers or an unsanitized provider error body.
                raise RuntimeError(f"System-1 HTTP {code}") from None
            retry_after = exc.headers.get("Retry-After", "")
            delay = float(retry_after) if retry_after.isdecimal() else (2**attempt)
        except (URLError, TimeoutError):
            if attempt == 3:
                raise RuntimeError(
                    "System-1 network failure after four attempts"
                ) from None
            delay = 2**attempt
        time.sleep(delay)


def decode_answers(raw, options):
    if not isinstance(raw, dict) or raw.get("model") != EXPECTED_MODEL:
        raise ValueError("System-1 returned an unexpected model version")
    answers = raw.get("answers")
    if not isinstance(answers, dict) or options.keys() - answers.keys():
        raise ValueError("System-1 omitted choice answers")
    decoded = []
    for qid, mapping in options.items():
        answer = answers[qid]
        if not isinstance(answer, dict):
            raise TypeError("System-1 returned a malformed choice answer")
        key = answer.get("choice")
        choice = None
        if isinstance(key, str):
            choice = ABSTAIN if key == ABSTAIN else mapping.get(key)
        probabilities = answer.get("probabilities")
        if not isinstance(probabilities, dict):
            probabilities = {}
        decoded.append(
            {
                "choice": choice,
                "probabilities": {
                    mapping[option]: prob
                    for option, prob in probabilities.items()
                    if option in mapping
                    and type(prob) in (int, float)
                    and 0 <= prob <= 1
                },
            }
        )
    return decoded


class ResponseCache:
    def __init__(self, root, transport=request_jev, *, offline=False):
        self.root = root
        self.transport = transport
        self.offline = offline

    def call(self, slot, built):
        path = self.root / f"{slot}-{built.digest}.json"
        if path.exists():
            stored = read_json(path)
            return decode_answers(stored["response"], built.options), stored[
                "elapsed_ms"
            ]
        if self.offline:
            raise FileNotFoundError(f"No cached Jev response for {slot}")
        raw, elapsed = self.transport(built.request)
        decoded = decode_answers(raw, built.options)
        write_json(
            path, {"response": raw, "elapsed_ms": elapsed, "options": built.options}
        )
        return decoded, elapsed


def should_call(gap, top1_sim, tau_gap, tau_conf):
    return gap < tau_gap or top1_sim < tau_conf


def fused_choice(prediction, jev, lam, temperature):
    candidates = prediction["ranked_skus"]
    if not (0 <= lam <= 1 and math.isfinite(temperature) and temperature > 0):
        raise ValueError(
            "Fusion requires a weight in [0, 1] and positive finite temperature"
        )
    probabilities = jev["probabilities"]
    if jev["choice"] not in candidates or any(
        type(probabilities.get(sku)) not in (int, float)
        or not 0 <= probabilities[sku] <= 1
        for sku in candidates
    ):
        return candidates[0]
    p_jev = np.array([probabilities[sku] for sku in candidates])
    if not p_jev.sum():
        return candidates[0]
    scores = np.asarray(prediction["scores"])
    p_vis = np.exp((scores - scores.max()) / temperature)
    fused = (1 - lam) * p_vis / p_vis.sum() + lam * p_jev / p_jev.sum()
    return candidates[int(fused.argmax())]


def expand_shortlist(visual, text_ranked):
    return list(islice(dict.fromkeys([*visual, *text_ranked]), len(visual) + 3))


def visual_predictions(boxes, embeddings, gallery, cfg):
    ranks = gallery.rank(embeddings, cfg)
    threshold = cfg["background_threshold"]
    lookup = {sku: i for i, sku in enumerate(gallery.skus)}
    output = []
    for box, vector, (ranking, best) in zip(boxes, embeddings, ranks, strict=True):
        if threshold is not None and best < threshold:
            continue
        head = ranking[:5]
        scores = []
        for i, sku in enumerate(head):
            cosine = float(vector @ gallery.centroids[lookup[sku]])
            weight = cfg["rerank_weight"]
            if i < cfg["rerank_top_k"] and cfg["rerank_top_k"] > 1 and weight > 0:
                cosine = (1 - weight) * cosine + weight * float(
                    (gallery.refs[sku] @ vector).max()
                )
            scores.append(cosine)
        output.append(
            {
                "bbox": list(box),
                "ranked_skus": head,
                "scores": scores,
                "top1_sim": best,
                "gap": scores[0] - scores[1] if len(scores) > 1 else 2.0,
            }
        )
    return output


def observe(scene, mode, names, key, cache, *, packshots=None, gate=AMBIGUOUS):
    """Collect one mode's per-crop answers, associating each timed call with its crops."""
    if mode not in (
        "names_top5",
        "names_top5_gated",
        "scene_batch",
        "packshot_top5_gated",
        "names_top8_text",
    ):
        raise ValueError(f"No standalone Jev request for {mode}")
    packshots = packshots or {}
    predictions = scene["predictions"]
    calls = []
    answers = [None] * len(predictions)

    def call(indices, refs=None):
        crops = [
            (
                Path(predictions[i]["crop"]),
                predictions[i]["top8" if mode == "names_top8_text" else "ranked_skus"],
            )
            for i in indices
        ]
        built = build_choice_request(
            key, crops, names, packshots=refs, abstain=refs is not None
        )
        decoded, elapsed = cache.call(f"{scene['scene_id']}/{mode}/{indices[0]}", built)
        for i, answer in zip(indices, decoded, strict=True):
            answers[i] = answer
        calls.append({"indices": indices, "elapsed_ms": elapsed})

    if mode == "scene_batch":
        if predictions:
            call(list(range(len(predictions))))
    else:
        for i, prediction in enumerate(predictions):
            refs = None
            if mode in ("names_top5_gated", "packshot_top5_gated") and not should_call(
                prediction["gap"],
                prediction["top1_sim"],
                *gate,
            ):
                continue
            if mode == "packshot_top5_gated":
                refs = {
                    sku: packshots[sku]
                    for sku in prediction["ranked_skus"]
                    if sku in packshots
                }
                if not refs:
                    continue
            call([i], refs)
    return {"answers": answers, "calls": calls}


def score(
    scenes,
    mode,
    observations=None,
    *,
    gate=AMBIGUOUS,
    fusion=(0.5, 0.08),
    focus_skus=None,
    names_observations=None,
):
    """Compute locked micro metrics and hypothetical sequential serving latency."""
    counts = Counter()
    comparison = Counter()
    latencies, logs = [], []
    for scene_number, scene in enumerate(scenes):
        predictions = scene["predictions"]
        items = scene["items"]
        observed = (
            observations[scene_number]
            if observations is not None
            else {
                "answers": [None] * len(predictions),
                "calls": [],
            }
        )
        selected = set(range(len(predictions)))
        if mode in ("names_top5_gated", "packshot_top5_gated"):
            selected = {
                i
                for i, p in enumerate(predictions)
                if should_call(p["gap"], p["top1_sim"], *gate)
            }
        calls = [c for c in observed["calls"] if selected.intersection(c["indices"])]
        answers = list(observed["answers"])
        if mode == "packshot_top5_gated":
            names = names_observations[scene_number]
            fallback = selected - {i for c in calls for i in c["indices"]}
            calls.extend(
                c for c in names["calls"] if fallback.intersection(c["indices"])
            )
            for i in fallback:
                answers[i] = names["answers"][i]
        elapsed = sum(call["elapsed_ms"] for call in calls)
        if mode == "names_top8_text":
            elapsed += scene["text_retrieval_ms"]
        latencies.append(elapsed)
        comparison["calls"] += len(calls)
        if mode == "packshot_top5_gated":
            comparison["packshot_calls"] += len(selected) - len(fallback)
        ious = eh._iou_matrix(
            np.array([p["bbox"] for p in predictions], dtype=float),
            np.array([item["bbox"] for item in items], dtype=float),
        )
        localized = dict(eh._match(ious, ious >= eh.MATCH_IOU))
        outputs = []
        for i, prediction in enumerate(predictions):
            visual = prediction["ranked_skus"]
            candidates = prediction["top8"] if mode == "names_top8_text" else visual
            jev = answers[i] if i in selected else None
            sku = visual[0]
            if jev is not None:
                if mode == "prob_fusion":
                    sku = fused_choice(prediction, jev, *fusion)
                elif jev["choice"] in candidates:
                    sku = jev["choice"]
            outputs.append(
                {
                    "bbox": prediction["bbox"],
                    "ranked_skus": [
                        sku,
                        *(candidate for candidate in candidates if candidate != sku),
                    ],
                }
            )
            truth = items[localized[i]]["sku_id"] if i in localized else None
            if truth is not None and (focus_skus is None or truth in focus_skus):
                comparison["shortlist_hits"] += truth in candidates
                comparison["fixed"] += sku == truth and visual[0] != truth
                comparison["broken"] += sku != truth and visual[0] == truth
                if mode == "packshot_top5_gated" and i in selected:
                    name_sku = names["answers"][i]["choice"]
                    name_sku = name_sku if name_sku in candidates else visual[0]
                    comparison["ambiguous_matched"] += 1
                    comparison["ambiguous_names_top1"] += name_sku == truth
                    comparison["ambiguous_packshot_top1"] += sku == truth
                    if i not in fallback:
                        comparison["covered_matched"] += 1
                        comparison["covered_names_top1"] += name_sku == truth
                        comparison["covered_packshot_top1"] += sku == truth
            logs.append(
                {
                    "scene_id": scene["scene_id"],
                    "crop_index": i,
                    "bbox": prediction["bbox"],
                    "visual_top1": visual[0],
                    "visual_scores": prediction["scores"],
                    "shortlist": candidates,
                    "ground_truth": truth,
                    "selected_sku": sku,
                    "jev": jev,
                    "top1_sim": prediction["top1_sim"],
                    "gap": prediction["gap"],
                    "request_ms": next(
                        (c["elapsed_ms"] for c in calls if i in c["indices"]), None
                    ),
                    "used_packshots": mode == "packshot_top5_gated"
                    and i in selected - fallback,
                }
            )
        counts.update(eh._scene_counts(items, outputs, focus_skus=focus_skus))
    summary = eh._summarize(counts)
    p50, p95 = np.percentile(latencies, [50, 95]).tolist()
    summary.update(
        fixed=comparison["fixed"],
        broken=comparison["broken"],
        shortlist_k=8 if mode == "names_top8_text" else 5,
        shortlist_recall=eh._ratio(
            comparison["shortlist_hits"], counts["localized_focus"]
        ),
        calls=comparison["calls"],
        calls_per_basket=eh._ratio(comparison["calls"], len(scenes)),
        added_scene_p50_ms=p50,
        added_scene_p95_ms=p95,
        added_scene_ms=latencies,
    )
    if mode == "packshot_top5_gated":
        summary["packshot_calls"] = comparison["packshot_calls"]
        for cohort in ("ambiguous", "covered"):
            matched = comparison[f"{cohort}_matched"]
            summary[f"{cohort}_comparison"] = {
                "matched": matched,
                "names_top1": eh._ratio(comparison[f"{cohort}_names_top1"], matched),
                "packshots_top1": eh._ratio(
                    comparison[f"{cohort}_packshot_top1"], matched
                ),
            }
    return summary, logs


def cached_arrays(path, calculate):
    if not path.exists():
        values = calculate()
        file_put(path, lambda handle: np.savez(handle, **values))
        return values
    with np.load(path) as stored:
        return dict(stored)


def gallery_fingerprint(root, references):
    digest = hashlib.sha256((root / "references_index.json").read_bytes())
    for row in references:
        for column in ("cutout_path", "raw_path"):
            path = eh._relative_path(root, row[column])
            digest.update(row[column].encode())
            if path.is_file():
                digest.update(bytes.fromhex(eh.sha256_file(path)))
    return digest.hexdigest()


def enrolled_inputs(root, references, skus):
    """Identify the four assets per SKU that the locked enroller actually uses."""
    refs = defaultdict(list)
    for row in references:
        refs[row["sku_id"]].append(row)
    selected = {}
    for sku in sorted(skus):
        hashes = []
        for row in sorted(
            refs[sku], key=lambda row: row["source"] == "procedural_fallback"
        ):
            cutout = eh._relative_path(root, row["cutout_path"])
            path = (
                cutout if cutout.is_file() else eh._relative_path(root, row["raw_path"])
            )
            if path.is_file():
                hashes.append(eh.sha256_file(path))
            if len(hashes) == 4:
                break
        selected[sku] = hashes
    return selected


def enrollment_digest(inputs):
    digest = hashlib.sha256()
    for sku, hashes in inputs.items():
        for asset in hashes:
            digest.update(f"{sku}\0{asset}\n".encode())
    return digest.hexdigest()


class VisualCache:
    def __init__(self, args, manifest):
        self.args = args
        self.cfg = eh.load_config(args.config)
        self.identity = {
            "format": CACHE_FORMAT,
            "harness": eh.sha256_file(Path(eh.__file__)),
            "manifest": eh.sha256_file(eh.MANIFEST),
            "detector": eh.sha256_file(args.detector),
            "embedder": eh.sha256_file(args.embedder),
            "config": self.cfg,
        }
        key = hashlib.sha256(json_bytes(self.identity)).hexdigest()
        self.root = args.output / "visual" / key
        self.manifest = manifest
        self.detector = self.embedder = None

    def sessions(self):
        if self.detector is None:
            import onnxruntime as ort

            options = ort.SessionOptions()
            options.intra_op_num_threads = self.cfg["cpu_threads"]
            options.inter_op_num_threads = 1
            settings = {"sess_options": options, "providers": ["CPUExecutionProvider"]}
            self.detector = ort.InferenceSession(str(self.args.detector), **settings)
            self.embedder = ort.InferenceSession(str(self.args.embedder), **settings)
            warmup = Image.new("RGB", (640, 480), (128, 128, 128))
            eh._detect(self.detector, warmup, self.cfg)
            eh._embed(self.embedder, [warmup], self.cfg)
        return self.detector, self.embedder

    def enroll(self, gallery_root, cache_root, cohort):
        def calculate():
            skus = self.manifest[f"{cohort}_skus"]
            reused = {}
            pending = skus
            v2 = self.args.v2_gallery
            if gallery_root != v2 and (v2 / "references_index.json").is_file():
                v2_refs = read_json(v2 / "references_index.json")["references"]
                v2_cache = (
                    self.root
                    / "galleries"
                    / "v2"
                    / gallery_fingerprint(v2, v2_refs)
                    / f"enrollment-{cohort}.npz"
                )
                if v2_cache.is_file():
                    current_refs = read_json(gallery_root / "references_index.json")[
                        "references"
                    ]
                    current_inputs = enrolled_inputs(gallery_root, current_refs, skus)
                    v2_inputs = enrolled_inputs(v2, v2_refs, skus)
                    with np.load(v2_cache) as cached:
                        if str(cached["fingerprint"]) == enrollment_digest(v2_inputs):
                            reused = {
                                sku: cached[sku]
                                for sku in skus
                                if current_inputs[sku] == v2_inputs[sku]
                            }
                    pending = [sku for sku in skus if sku not in reused]
            refs = {}
            if pending:
                _, embedder = self.sessions()
                refs, fingerprint = eh._enroll(
                    embedder, gallery_root, pending, self.cfg
                )
            if reused:
                refs = {
                    sku: (reused[sku] if sku in reused else refs[sku])
                    for sku in sorted(skus)
                }
                fingerprint = enrollment_digest(current_inputs)
            return refs | {"fingerprint": np.asarray(fingerprint)}

        refs = cached_arrays(cache_root / f"enrollment-{cohort}.npz", calculate)
        return refs, str(refs.pop("fingerprint"))

    def scene_embeddings(self, split, row):
        def calculate():
            detector, embedder = self.sessions()
            scene = eh.read_scene(self.args.benchmark_root, row)
            boxes, detector_ms = eh._detect(detector, scene, self.cfg)
            vectors, embedder_ms = (
                eh._embed_boxes(embedder, scene, boxes, self.cfg)
                if len(boxes)
                else (np.empty((0, 0)), 0.0)
            )
            for box, path in zip(boxes, crop_paths(len(boxes)), strict=True):
                jpeg = letterbox_jpeg(eh._crop(scene, box, self.cfg["crop_pads"][0]))
                file_put(path, lambda handle, jpeg=jpeg: handle.write(jpeg))
            return {
                "boxes": boxes,
                "vectors": vectors,
                "vision_ms": detector_ms + embedder_ms,
            }

        stem = self.root / split / row["scene_id"]

        def crop_paths(count):
            return [stem / f"crop-{i}.jpg" for i in range(count)]

        data = cached_arrays(stem / "embeddings.npz", calculate)
        return data, crop_paths(len(data["boxes"]))

    def split(self, name, gallery_root, fingerprint, split):
        gallery_cache = self.root / "galleries" / name / fingerprint
        path = gallery_cache / f"{split}.json"
        if path.exists():
            return read_json(path)
        rows = eh.load_split(self.args.benchmark_root, self.manifest, split)
        seen, seen_sha = self.enroll(gallery_root, gallery_cache, "seen")
        fingerprints = {"seen_gallery_sha256": seen_sha}
        if split == "unseen_index_test":
            unseen, unseen_sha = self.enroll(gallery_root, gallery_cache, "unseen")
            seen.update(unseen)
            fingerprints["unseen_gallery_sha256"] = unseen_sha
        gallery = eh.Gallery(seen)
        scenes = []
        for row in rows:
            data, jpeg_paths = self.scene_embeddings(split, row)
            boxes, vectors = data["boxes"], data["vectors"]
            predictions = (
                visual_predictions(boxes, vectors, gallery, self.cfg)
                if len(boxes)
                else []
            )
            # Predictions preserve detector order and may omit rejected boxes.
            paths = {
                tuple(box): str(path)
                for box, path in zip(boxes, jpeg_paths, strict=True)
            }
            for pred in predictions:
                pred["crop"] = paths[tuple(pred["bbox"])]
            scenes.append(
                {
                    "scene_id": row["scene_id"],
                    "items": row["items"],
                    "predictions": predictions,
                    "visual_ms": float(data["vision_ms"]),
                }
            )
        visual = {"scenes": scenes, **fingerprints}
        write_json(path, visual)
        return visual


def verified_packshots(gallery_root, references, audit_path, cache_root):
    """Select manually cleared v2 cutouts or v3's documented real front packshots."""
    audit = {
        (r["sku_id"], r["path"], r["source"])
        for r in read_json(audit_path)
        if r["verdict"] == "correct"
    }
    provenance = gallery_root / "PROVENANCE.json"
    fixed = read_json(provenance)["fixed"] if provenance.is_file() else {}
    approved = {
        (sku, ref["raw_path"])
        for sku, refs in fixed.items()
        for ref in refs
        if ref["origin"] == "real_web" and ref["view"] == "front"
    }
    selected = {}
    for ref in references:
        sku, cutout = ref["sku_id"], ref["cutout_path"]
        is_verified = (
            (sku, ref["raw_path"]) in approved
            if sku in fixed
            else (sku, cutout, ref["source"]) in audit
        )
        if sku in selected or not is_verified:
            continue
        source = eh._relative_path(gallery_root, cutout)
        if not source.is_file():
            source = eh._relative_path(gallery_root, ref["raw_path"])
        if not source.is_file():
            continue
        path = cache_root / f"{eh.sha256_file(source)}.jpg"
        if not path.is_file():
            with Image.open(source) as image:
                jpeg = letterbox_jpeg(image)
            file_put(path, lambda handle, jpeg=jpeg: handle.write(jpeg))
        selected[sku] = path
    return selected


class TextRetriever:
    def __init__(self, snapshot, device, threads):
        import torch
        from transformers import AutoModel, AutoProcessor

        torch.set_num_threads(threads)
        model_source = snapshot or SIGLIP_MODEL
        self.torch = torch
        self.device = device
        model_args = (
            {"revision": SIGLIP_REVISION}
            if snapshot is None
            else {"local_files_only": True}
        )
        self.processor = AutoProcessor.from_pretrained(model_source, **model_args)
        self.model = (
            AutoModel.from_pretrained(model_source, **model_args).to(device).eval()
        )
        self.text = {}

    def features(self, kind, **inputs):
        inputs = self.processor(return_tensors="pt", **inputs).to(self.device)
        encode = (
            self.model.get_text_features
            if kind == "text"
            else self.model.get_image_features
        )
        with self.torch.inference_mode():
            result = encode(**inputs)
        tensor = result if self.torch.is_tensor(result) else result.pooler_output
        return eh._normalize(tensor.float().cpu().numpy())

    def rank(self, crops, names):
        skus = tuple(sorted(names))
        if skus not in self.text:
            self.text[skus] = self.features(
                "text",
                text=[names[sku] for sku in skus],
                padding="max_length",
                max_length=64,
                truncation=True,
            )
        start = time.perf_counter()
        vectors = self.features("image", images=crops)
        similarities = vectors @ self.text[skus].T
        ranks = [
            [skus[i] for i in row]
            for row in np.argsort(-similarities, axis=1, kind="stable")
        ]
        return ranks, (time.perf_counter() - start) * 1000


def expand_scenes(args, scenes, names, group_root, get_retriever):
    snapshot = args.siglip_snapshot
    snapshot_id = (
        {p.name: eh.sha256_file(p) for p in sorted(snapshot.iterdir()) if p.is_file()}
        if snapshot
        else SIGLIP_REVISION
    )
    identity = hashlib.sha256(
        json_bytes([CACHE_FORMAT, names, snapshot_id, args.text_device])
    ).hexdigest()
    for scene in scenes:
        digest = hashlib.sha256(
            json_bytes(
                [
                    scene["scene_id"],
                    [(p["crop"], p["ranked_skus"]) for p in scene["predictions"]],
                ]
            )
        ).hexdigest()
        path = group_root / "text" / identity / f"{digest}.json"
        if path.exists():
            entry = read_json(path)
        else:
            crops = []
            for prediction in scene["predictions"]:
                with Image.open(prediction["crop"]) as image:
                    crops.append(image.convert("RGB"))
            ranked, milliseconds = (
                get_retriever().rank(crops, names) if crops else ([], 0.0)
            )
            entry = {"ranked": ranked, "elapsed_ms": milliseconds}
            write_json(path, entry)
        scene["text_retrieval_ms"] = entry["elapsed_ms"]
        for p, ranked in zip(scene["predictions"], entry["ranked"], strict=True):
            p["top8"] = expand_shortlist(p["ranked_skus"], ranked)


def pareto(rows):
    """Use both latency quantiles and calls along with accuracy to identify non-dominated gates."""
    axes = ("calls_per_basket", "added_scene_p50_ms", "added_scene_p95_ms")
    reported = []
    for label, row in rows:
        cost = (-row["end_to_end_f1"], *(row[key] for key in axes))
        if not any(
            other_cost != cost
            and all(x <= y for x, y in zip(other_cost, cost, strict=True))
            for _, other in rows
            for other_cost in [(-other["end_to_end_f1"], *(other[key] for key in axes))]
        ):
            reported.append(label)
    return reported


def evaluate_group(
    args, scenes, names, group_root, packshots, focus_skus, get_retriever
):
    scores, logs = {}, {}

    def record(label, mode, observations=None, **params):
        scores[label], logs[label] = score(
            scenes,
            mode,
            observations,
            focus_skus=focus_skus,
            **params,
        )

    def collect(mode):
        print(
            f"Collecting {mode} for {len(scenes)} baskets", file=sys.stderr, flush=True
        )
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            return list(
                pool.map(
                    lambda scene: observe(
                        scene, mode, names, key, cache, packshots=packshots
                    ),
                    scenes,
                )
            )

    record("visual", "visual")
    if args.stage == "vision":
        return scores, logs
    key = (
        ""
        if args.offline
        else typesafe_key(Path.home() / ".config/typesafe/typesafe.env")
    )
    cache = ResponseCache(group_root / "responses", offline=args.offline)
    names_obs = collect("names_top5")
    record("names_top5", "names_top5", names_obs)
    for gate in GATES:
        label = f"names_top5_gated/gap={gate[0]:.2f},conf={gate[1]:.2f}"
        record(label, "names_top5_gated", names_obs, gate=gate)
        scores[label]["gate"] = {"tau_gap": gate[0], "tau_conf": gate[1]}
    for temperature in TEMPERATURES:
        for weight in WEIGHTS:
            label = f"prob_fusion/temperature={temperature:.2f},lambda={weight:.2f}"
            record(label, "prob_fusion", names_obs, fusion=(weight, temperature))
            scores[label]["fusion"] = {"temperature": temperature, "lambda": weight}
    record("scene_batch", "scene_batch", collect("scene_batch"))
    record(
        "packshot_top5_gated",
        "packshot_top5_gated",
        collect("packshot_top5_gated"),
        names_observations=names_obs,
    )
    expand_scenes(args, scenes, names, group_root, get_retriever)
    record("names_top8_text", "names_top8_text", collect("names_top8_text"))
    return scores, logs


def render_table(groups):
    lines = [
        "| Gallery / split | Mode | End-to-end F1 | Matched top-1 | Shortlist recall | Fixed / broken | Calls/basket | Added p50 / p95 (ms) |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for group, data in groups.items():
        for label, m in data["scores"].items():
            lines.append(
                f"| {group} | {label} | {m['end_to_end_f1']:.2%} | {m['top1']:.2%} | "
                f"@{m['shortlist_k']} {m['shortlist_recall']:.2%} | +{m['fixed']} / -{m['broken']} | "
                f"{m['calls_per_basket']:.2f} | "
                f"{m['added_scene_p50_ms']:.0f} / {m['added_scene_p95_ms']:.0f} |"
            )
    return "\n".join(lines)


def main(argv=None):
    cfg_dir = STORAGE / "iter_013_3way_fused"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    parser.add_argument(
        "--detector",
        type=Path,
        default=STORAGE / "fused_detectors/det_2way_yolo11m_dfine.onnx",
    )
    parser.add_argument("--embedder", type=Path, default=cfg_dir / "embedder.onnx")
    parser.add_argument(
        "--config", type=Path, default=cfg_dir / "best_inference_config.json"
    )
    parser.add_argument("--catalog", type=Path, default=CATALOG)
    parser.add_argument("--audit", type=Path, default=AUDIT)
    parser.add_argument(
        "--v2-gallery", type=Path, default=eh.BENCHMARK_ROOT / "references"
    )
    parser.add_argument(
        "--v3-gallery", type=Path, default=HOME_CACHE / "references_100_v3"
    )
    parser.add_argument("--gallery", choices=("v2", "v3", "both"), default="both")
    parser.add_argument("--split", choices=("val_dev", "unseen_index_test"))
    parser.add_argument("--stage", choices=("vision", "full"), default="full")
    parser.add_argument(
        "--offline", action="store_true", help="Use cached Jev responses exclusively"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent baskets; per-crop calls are sequential",
    )
    parser.add_argument(
        "--siglip-snapshot",
        type=Path,
        default=SIGLIP_SNAPSHOT if SIGLIP_SNAPSHOT.is_dir() else None,
        help="Local snapshot of the pinned SigLIP2 model",
    )
    parser.add_argument("--text-device", default="cpu")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.gallery == "v2" and args.split == "unseen_index_test":
        parser.error("The v2 benchmark is scoped to val_dev")
    if not args.output.resolve().is_relative_to(OUTPUT.resolve()):
        parser.error(f"benchmark outputs must be under {OUTPUT}")

    manifest = eh.verify_integrity(benchmark_root=args.benchmark_root)
    vision = VisualCache(args, manifest)
    catalog = {
        r["id"]: f"{r['name_vi']} / {r['name_en']}"
        for r in read_json(args.catalog)["skus"]
    }
    retriever = None

    def get_retriever():
        nonlocal retriever
        if retriever is None:
            retriever = TextRetriever(
                args.siglip_snapshot, args.text_device, vision.cfg["cpu_threads"]
            )
        return retriever

    galleries = {
        "v2": (args.v2_gallery, ("val_dev",)),
        "v3": (args.v3_gallery, ("val_dev", "unseen_index_test")),
    }
    groups, all_logs = {}, {}
    for name, (gallery_root, splits) in galleries.items():
        if args.gallery not in (name, "both"):
            continue
        references = read_json(gallery_root / "references_index.json")["references"]
        fingerprint = gallery_fingerprint(gallery_root, references)
        for split in splits:
            if args.split is not None and split != args.split:
                continue
            group = f"{name}/{split}"
            print(f"Running {group} ({args.stage})", file=sys.stderr, flush=True)
            visual = vision.split(name, gallery_root, fingerprint, split)
            scenes = visual["scenes"]
            focus = (
                set(manifest["unseen_skus"]) if split == "unseen_index_test" else None
            )
            enrolled = set(manifest["seen_skus"]) | (focus or set())
            eligible_names = {sku: catalog[sku] for sku in sorted(enrolled)}
            group_root = args.output / "runs" / name / fingerprint / split
            packshots = (
                verified_packshots(
                    gallery_root, references, args.audit, group_root / "packshots"
                )
                if args.stage == "full"
                else {}
            )
            metrics, logs = evaluate_group(
                args,
                scenes,
                eligible_names,
                group_root,
                packshots,
                focus,
                get_retriever,
            )
            if gallery_fingerprint(gallery_root, references) != fingerprint:
                raise RuntimeError(
                    f"Gallery changed during {group}; re-run against the new snapshot"
                )
            groups[group] = {
                "gallery": str(gallery_root),
                "gallery_assets_sha256": fingerprint,
                **{key: value for key, value in visual.items() if key != "scenes"},
                "identity_focus": "unseen_skus" if focus else "all_items",
                "verified_packshot_skus": sorted(packshots.keys() & enrolled),
                "scores": metrics,
                "gating_pareto": pareto(
                    [
                        (label, row)
                        for label, row in metrics.items()
                        if label in ("visual", "names_top5")
                        or label.startswith("names_top5_gated/")
                    ]
                ),
            }
            all_logs[group] = logs
            write_json(group_root / f"{args.stage}_results.json", groups[group])
            write_json(group_root / f"{args.stage}_crops.json", logs)
            print(f"Finished {group} ({args.stage})", file=sys.stderr, flush=True)
    report = {
        "vision": vision.identity,
        "jev_model": EXPECTED_MODEL if args.stage == "full" else None,
        "catalog_sha256": eh.sha256_file(args.catalog),
        "packshot_audit_sha256": eh.sha256_file(args.audit)
        if args.stage == "full"
        else None,
        "siglip_model": SIGLIP_MODEL,
        "siglip_revision": SIGLIP_REVISION,
        "text_device": args.text_device,
        "method": {
            "top1_sim": "Maximum centroid cosine used by the locked background threshold",
            "gap": "First minus second score in the incumbent's final visual shortlist",
            "shortlist_recall": "GT identity in the shortlist among IoU-matched detections",
            "fixed_broken": "Visual baseline correctness transitions on identical IoU matches",
            "latency": "Measured request-response time summed over sequential calls per basket, "
            "including zero-call baskets; top-8 also includes online text retrieval",
            "packshots": "Only visually audited v2 references or real v3 front packshots; "
            "ambiguous crops without verified references use the matched names-only response",
        },
        "groups": groups,
    }
    stem = f"{args.stage}_{args.gallery}" + (f"_{args.split}" if args.split else "")
    write_json(args.output / f"{stem}_results.json", report)
    write_json(args.output / f"{stem}_crops.json", all_logs)
    table = render_table(groups)
    file_put(
        args.output / f"{stem}_comparison.md",
        lambda handle: handle.write((table + "\n").encode()),
    )
    print(table)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, FileNotFoundError, TypeError) as error:
        sys.exit(str(error))
