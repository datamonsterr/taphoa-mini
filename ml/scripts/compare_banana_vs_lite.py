#!/usr/bin/env python3
"""Head-to-Head Comparison: Nano Banana 2 (gemini-3.1-flash-image) vs Nano Banana 2 Lite (gemini-3.1-flash-lite-image) (#495).

Reuses the exact 6 matched scenes (1 per Vietnamese tạp hóa table background) from
`/home/dat/.cache/taphoa-ml/banana_gemini_v3/` — never regenerates Flash Image —
and generates matched outputs with `gemini-3.1-flash-lite-image` using the exact
same V3 prompt and composite reference collages.

Then runs the pure-ONNX V2 recognition pipeline (D2_v2 YOLO11s nc=1 + E7_v2 SigLIP2 DoRA)
with zero PyTorch, renders comparison charts, saves metrics JSON, and optionally
uploads the Lite comparison artifacts to HuggingFace under `v3_banana_lite/`.

SECURITY:
  Reads GEMINI_API_KEY strictly from environment (`source /tmp/taphoa_banana_api.env`).
  Never echoes, prints, logs, or persists the API key.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import os
import random
import re
import shutil
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import cv2
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import patches
from PIL import Image, ImageOps
from scipy.optimize import linear_sum_assignment

# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB

CATALOG_PATH = REPO_ROOT / "ml" / "data" / "catalog_100_vn_skus.json"

FLASH_CACHE_ROOT = Path("/home/dat/.cache/taphoa-ml/banana_gemini_v3")
LITE_CACHE_ROOT = Path("/home/dat/.cache/taphoa-ml/banana_lite_compare")
REF_ROOT = Path("/home/dat/.cache/taphoa-ml/references_100_v2")
TMP_MODEL_DIR = Path("/tmp/taphoa_lite_models")

CHARTS_DIR = REPO_ROOT / "ml" / "reports" / "charts" / "banana_lite"
METRICS_PATH = REPO_ROOT / "ml" / "reports" / "metrics" / "banana_vs_lite_comparison.json"

HF_DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
HF_MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"
HF_UPLOAD_SUBDIR = "v3_banana_lite"

FLASH_MODEL = "gemini-3.1-flash-image"
LITE_MODEL_CANDIDATES = [
    "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-lite-image-preview",
]

# Official rates from https://ai.google.dev/gemini-api/docs/pricing (USD per 1M tokens)
PRICING_USD_PER_1M: dict[str, dict[str, dict[str, float]]] = {
    "gemini-3.1-flash-image": {
        "standard": {"input": 0.50, "output_text_and_thinking": 3.00, "output_image": 60.00},
        "batch": {"input": 0.25, "output_text_and_thinking": 1.50, "output_image": 30.00},
    },
    "gemini-3.1-flash-lite-image": {
        "standard": {"input": 0.25, "output_text_and_thinking": 1.50, "output_image": 30.00},
        "batch": {"input": 0.125, "output_text_and_thinking": 0.75, "output_image": 15.00},
    },
}
PRICING_SOURCE_URL = "https://ai.google.dev/gemini-api/docs/pricing"
IMAGE_TOKENS_1K_ESTIMATE = 1120

TOKEN_MODALITIES = {"TEXT", "IMAGE", "AUDIO", "VIDEO", "DOCUMENT", "MODALITY_UNSPECIFIED"}
GEMINI_ERROR_STATUSES = {
    "ABORTED", "ALREADY_EXISTS", "CANCELLED", "DATA_LOSS", "DEADLINE_EXCEEDED",
    "FAILED_PRECONDITION", "INTERNAL", "INVALID_ARGUMENT", "NOT_FOUND",
    "OUT_OF_RANGE", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
    "UNAVAILABLE", "UNIMPLEMENTED", "UNKNOWN",
}

PACKAGING_SCALE_HINTS: dict[str, str] = {
    "can": "aluminum beverage can (~11.5cm tall, ~6cm wide)",
    "pet_bottle": "plastic bottle (~20-24cm tall, ~6.5cm wide)",
    "pouch": "crinkly pillow-pack pouch (~15cm x 12cm)",
    "box": "cardboard snack/carton box (~18-20cm x 13cm)",
    "pack": "small flat packet/multipack (~7-12cm)",
    "sachet": "small flat sachet (~10-14cm)",
    "tube": "squeeze tube (~16cm long)",
    "loose": "small handheld retail item (~8-12cm)",
}

TABLE_BACKGROUNDS: list[dict[str, str]] = [
    {
        "id": "stainless_inox",
        "label": "Stainless Steel Inox",
        "prompt": (
            "a well-used, lightly scratched brushed stainless steel checkout counter "
            "(bàn inox quán tạp hóa) with subtle watermarks and soft reflections"
        ),
    },
    {
        "id": "plastic_blue_red",
        "label": "Duy Tân Plastic Table",
        "prompt": (
            "a slightly faded blue Duy Tân molded plastic folding table (bàn nhựa tạp hóa) "
            "with subtle scuffs and matte textured surface"
        ),
    },
    {
        "id": "worn_wood",
        "label": "Worn Laminated Wood",
        "prompt": (
            "a worn brown wood-grain laminated wooden checkout counter (quầy gỗ cũ) "
            "with slight edge wear and minor scratches"
        ),
    },
    {
        "id": "ceramic_tile",
        "label": "VN Ceramic Tile",
        "prompt": (
            "a Vietnamese patterned cream-and-grey glazed ceramic tile counter surface "
            "(gạch men hoa văn tạp hóa) with faint grout lines"
        ),
    },
    {
        "id": "glass_showcase",
        "label": "Glass Showcase Top",
        "prompt": (
            "the clear glass top of a traditional Vietnamese convenience store display cabinet "
            "(tủ kính tạp hóa), with blurry out-of-focus snack packets and candy jars faintly visible beneath the glass"
        ),
    },
    {
        "id": "cardboard_woven",
        "label": "Cardboard / Woven Mat",
        "prompt": (
            "a flattened brown corrugated cardboard sheet laid over a striped woven plastic mat "
            "(thùng carton / chiếu nhựa) used as an impromptu shop counter"
        ),
    },
]

LIGHTING_STYLES: list[dict[str, str]] = [
    {
        "id": "cool_fluorescent",
        "prompt": "overhead cool-white 6000K fluorescent tube shop lighting with slight natural glare on glossy wrappers",
    },
    {
        "id": "warm_tungsten",
        "prompt": "warm yellowish indoor tungsten bulb lighting typical of a neighborhood Vietnamese grocery shop",
    },
    {
        "id": "mixed_daylight_doorway",
        "prompt": "mixed bright street daylight coming from the open shopfront doorway on one side and dim indoor fluorescent overhead",
    },
    {
        "id": "dim_evening_shop",
        "prompt": "slightly dim evening indoor shop lighting with gentle shadows and subtle smartphone high-ISO grain",
    },
]

OCCLUSION_STYLES: list[dict[str, str]] = [
    {
        "id": "light_overlap",
        "prompt": (
            "Natural casual checkout placement: items sit close together in a slightly messy cluster, "
            "with 1-2 items slightly overlapping the edge of a neighboring package (10-20% partial occlusion), "
            "while every item's main brand logo remains recognizable"
        ),
    },
    {
        "id": "crowded_basket_edge",
        "prompt": (
            "Natural casual checkout placement next to the rim of a red/blue plastic shopping basket or thin clear plastic bag "
            "at one corner of the frame, with 1-2 items slightly leaning against or partially overlapping another item (10-20% occlusion)"
        ),
    },
    {
        "id": "casual_clutter",
        "prompt": (
            "Natural everyday Vietnamese shop counter with a tiny hint of background clutter at the far edge "
            "(like a ballpoint pen, small notebook corner, or rubber bands), and items casually grouped with mild 10-20% edge overlap"
        ),
    },
]

BG_MAP = {b["id"]: b for b in TABLE_BACKGROUNDS}
LIGHT_MAP = {l["id"]: l for l in LIGHTING_STYLES}
OCCL_MAP = {o["id"]: o for o in OCCLUSION_STYLES}


# ---------------------------------------------------------------------------
# Catalog, Scene Plan & Exact V3 Prompt Reconstruction
# ---------------------------------------------------------------------------

def load_catalog() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    skus = data["skus"]
    return {s["id"]: s for s in skus}, skus


def load_ref_index() -> dict[str, list[dict[str, Any]]]:
    idx = json.loads((REF_ROOT / "references_index.json").read_text(encoding="utf-8"))
    by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in idx["references"]:
        by_sku[r["sku_id"]].append(r)
    return by_sku


def select_matched_scenes(plan_path: Path) -> list[dict[str, Any]]:
    """Pick 6 matched scenes from scene_plan.json — strictly 1 per table background."""
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    by_bg: dict[str, dict[str, Any]] = {}
    for sc in plan["scenes"]:
        bg = sc["background"]
        if bg not in by_bg:
            by_bg[bg] = sc
        if len(by_bg) == len(TABLE_BACKGROUNDS):
            break
    selected = [by_bg[bg["id"]] for bg in TABLE_BACKGROUNDS if bg["id"] in by_bg]
    if len(selected) != 6:
        raise RuntimeError(f"Expected 6 backgrounds in scene plan, found {len(selected)}")
    return selected


def build_v3_table_prompt(
    scene: dict[str, Any],
    catalog_map: dict[str, dict[str, Any]],
    ref_by_sku: dict[str, list[dict[str, Any]]],
) -> str:
    """Reconstruct the EXACT tuned V3 prompt used by gemini-3.1-flash-image."""
    orientations = [
        "standing upright, angled slightly toward the camera",
        "lying flat on its back/side, rotated ~25 degrees",
        "standing upright, turned 30 degrees to the side",
        "lying flat at a slight diagonal angle",
        "standing upright slightly behind another item",
        "lying flat near the front edge, angled casually",
    ]
    sku_ids: list[str] = scene["skus"]
    item_lines = []
    for idx, sid in enumerate(sku_ids):
        sku = catalog_map[sid]
        refs = ref_by_sku.get(sid, [])
        has_real_ref = any(r.get("source") != "procedural_fallback" for r in refs)
        scale_hint = PACKAGING_SCALE_HINTS.get(sku["packaging"], "standard retail size")
        orient = orientations[idx % len(orientations)]
        ref_note = (
            f"matching reference tile [{idx + 1}] faithfully"
            if has_real_ref
            else f"authentic real Vietnamese grocery store packaging for '{sku['name_vi']}' (ignore the text card in tile [{idx + 1}], render the genuine real-world Vietnamese product)"
        )
        item_lines.append(
            f"  {idx + 1}. {sku['name_en']} ({sku['name_vi']}) — {scale_hint}; {orient}; {ref_note}."
        )
    items_block = "\n".join(item_lines)
    bg = BG_MAP[scene["background"]]
    angle_deg = scene["angle_deg"]
    lighting = LIGHT_MAP[scene["lighting"]]
    occlusion = OCCL_MAP[scene["occlusion"]]

    return (
        f"Unedited candid photo snapped on a mid-range Android phone (like Samsung Galaxy A-series) by a Vietnamese "
        f"tạp hóa shopkeeper standing at a full-size checkout counter, camera pitched downward at {angle_deg} degrees onto {bg['prompt']}.\n\n"
        f"Place EXACTLY these {len(sku_ids)} distinct authentic Vietnamese domestic-market grocery products "
        f"(1 unit of each, NO duplicates, NO extra unlisted products) casually on the counter:\n"
        f"{items_block}\n\n"
        f"STRICT VISUAL REQUIREMENTS:\n"
        f"1. AUTHENTIC VIETNAMESE DOMESTIC PACKAGING: Use the attached numbered reference collage as a visual reference ONLY where it matches the exact product. "
        f"If any reference tile shows a wrong/foreign variant or text card, rely on genuine Vietnamese retail packaging "
        f"(accurate Vietnamese brand logos, colors, container shape, and clean readable Vietnamese text — NEVER draw grid lines, tile numbers, or white cutouts).\n"
        f"2. EXACT REAL-WORLD SCALE & CONTACT SHADOWS: Keep true physical size ratios between every item "
        f"(small gum/sachet << 250-330ml can < instant noodle pouch < biscuit box < 500ml+ bottle), with soft realistic contact shadows on the surface.\n"
        f"3. AUTHENTIC SMARTPHONE OPTICS: Everyday handheld snapshot look — natural slight depth-of-field, subtle high-ISO grain, "
        f"imperfect auto-exposure, realistic reflections and crinkles on foil/plastic wrappers, out-of-focus Vietnamese shop shelves/boxes in the far background (keep the counter surface itself free of extra unlisted grocery items). "
        f"Absolutely NO studio lighting, NO CGI/3D render sheen, NO metal cafeteria tray rim.\n"
        f"4. NATURAL ANGLES & MILD OCCLUSION: Mix standing upright and lying-flat items at casual angles. {occlusion['prompt']}. "
        f"Keep all {len(sku_ids)} items fully inside the frame with comfortable margins so every product is clearly detectable.\n"
        f"5. LIGHTING: {lighting['prompt']}."
    )


# ---------------------------------------------------------------------------
# Sanitized Gemini Client, Model Probe & Usage Extraction
# ---------------------------------------------------------------------------

def _silence_http_loggers() -> None:
    for namespace in ("google_genai", "google.genai", "httpx", "httpx2", "httpcore", "httpcore2", "urllib3"):
        logger = logging.getLogger(namespace)
        logger.propagate = False
        logger.handlers = [logging.NullHandler()]


def _field(obj: Any, name: str, json_name: str | None = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(json_name or name, obj.get(name))
    return getattr(obj, name, None)


def _safe_gemini_error(error: Any) -> str:
    parts = [type(error).__name__] if isinstance(error, Exception) else []
    code = _field(error, "code")
    if type(code) is int and (0 < code <= 16 or 100 <= code <= 599):
        parts.append(f"code={code}")
    status = error if isinstance(error, str) else _field(error, "status")
    if isinstance(status, str) and status in GEMINI_ERROR_STATUSES:
        parts.append(f"status={status}")
    return " ".join(parts) or "details unavailable"


def _token_count(value: Any) -> int:
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Gemini token count")
    return value


def extract_usage(resp: Any) -> dict[str, Any]:
    usage = _field(resp, "usage_metadata", "usageMetadata")
    if usage is None:
        return {}

    def modality_counts(name: str, json_name: str) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for detail in _field(usage, name, json_name) or []:
            modality = _field(detail, "modality")
            modality = getattr(modality, "value", modality)
            if not isinstance(modality, str) or modality not in TOKEN_MODALITIES:
                raise ValueError("Invalid Gemini token modality")
            counts[modality] += _token_count(_field(detail, "token_count", "tokenCount"))
        return dict(counts)

    return {
        "prompt_token_count": _token_count(_field(usage, "prompt_token_count", "promptTokenCount")),
        "candidates_token_count": _token_count(_field(usage, "candidates_token_count", "candidatesTokenCount")),
        "thoughts_token_count": _token_count(_field(usage, "thoughts_token_count", "thoughtsTokenCount")),
        "total_token_count": _token_count(_field(usage, "total_token_count", "totalTokenCount")),
        "prompt_tokens_details": modality_counts("prompt_tokens_details", "promptTokensDetails"),
        "candidates_tokens_details": modality_counts("candidates_tokens_details", "candidatesTokensDetails"),
    }


def _response_images(resp: Any) -> list[bytes | str]:
    images = []
    for candidate in _field(resp, "candidates") or []:
        for part in _field(_field(candidate, "content"), "parts") or []:
            inline = _field(part, "inline_data", "inlineData")
            mime = _field(inline, "mime_type", "mimeType")
            data = _field(inline, "data")
            if data and (not mime or mime.startswith("image/")):
                images.append(data)
    return images


def _decode_image(data: bytes | str) -> bytes:
    return base64.b64decode(data, validate=True) if isinstance(data, str) else bytes(data)


def probe_gemini_endpoints(requested_model: str) -> tuple[Any, str, dict[str, Any]]:
    """Probe vertexai=False and vertexai=True, verify exact Lite model ID via client.models.list()."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Run `source /tmp/taphoa_banana_api.env` first.")
    _silence_http_loggers()
    from google import genai

    probe: dict[str, Any] = {"endpoints": {}, "requested_model": requested_model}
    working_client = None
    listed_models: list[str] = []

    for vai in (False, True):
        key_label = f"vertexai={vai}"
        try:
            c = genai.Client(vertexai=vai, api_key=api_key)
            models = list(c.models.list())
            names = [m.name.removeprefix("models/") for m in models if getattr(m, "name", None)]
            probe["endpoints"][key_label] = {
                "ok": True,
                "total_models": len(names),
                "image_models": [n for n in names if "image" in n.lower() or "banana" in n.lower()],
            }
            if working_client is None:
                working_client = c
                listed_models = names
        except Exception as exc:  # noqa: BLE001 - Sanitized diagnostic only.
            probe["endpoints"][key_label] = {"ok": False, "error": _safe_gemini_error(exc)}

    if working_client is None:
        raise RuntimeError("Neither vertexai=False nor vertexai=True succeeded during model probe.")

    resolved = None
    if requested_model.removeprefix("models/") in listed_models:
        resolved = requested_model.removeprefix("models/")
    else:
        for cand in LITE_MODEL_CANDIDATES:
            if cand in listed_models:
                resolved = cand
                break
        if resolved is None:
            for n in listed_models:
                if "lite" in n.lower() and "image" in n.lower():
                    resolved = n
                    break
    if not resolved:
        raise RuntimeError(f"Could not resolve a Flash Lite Image model from {listed_models}")

    probe["resolved_model_id"] = resolved
    return working_client, resolved, probe


def generate_single_lite_scene(
    client: Any,
    model: str,
    collage_path: Path,
    prompt: str,
    out_img_path: Path,
    aspect_ratio: str = "4:3",
    image_size: str = "1K",
    max_retries: int = 4,
) -> dict[str, Any]:
    from google.genai import types

    collage_bytes = collage_path.read_bytes()
    t0 = time.perf_counter()
    last_err: str | None = None
    prior_responses: list[dict[str, Any]] = []
    response_meta: dict[str, Any] = {}

    for attempt in range(1, max_retries + 1):
        try:
            req_t0 = time.perf_counter()
            resp = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=collage_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    image_config=types.ImageConfig(
                        aspect_ratio=aspect_ratio,
                        image_size=image_size,
                    ),
                ),
            )
            req_elapsed = time.perf_counter() - req_t0
            images = _response_images(resp)
            response_meta = {
                "usage": extract_usage(resp),
                "images_returned": len(images),
                "model_version": _field(resp, "model_version", "modelVersion"),
            }
            if not images:
                raise RuntimeError("No image bytes returned in response")

            im = Image.open(io.BytesIO(_decode_image(images[0]))).convert("RGB")
            out_img_path.parent.mkdir(parents=True, exist_ok=True)
            im.save(out_img_path, format="JPEG", quality=92, optimize=True)
            return {
                "ok": True,
                "model": model,
                "width": im.width,
                "height": im.height,
                "elapsed_s": round(req_elapsed, 3),
                "total_wall_s": round(time.perf_counter() - t0, 3),
                "attempts": attempt,
                **response_meta,
                "prior_responses": prior_responses,
                "output_path": str(out_img_path),
            }
        except Exception as exc:  # noqa: BLE001
            last_err = "No image bytes returned in response" if response_meta and not images else _safe_gemini_error(exc)
            if attempt < max_retries:
                if response_meta:
                    prior_responses.append(response_meta)
                    response_meta = {}
                time.sleep(min(20.0, (2.0 ** attempt) + random.uniform(0.2, 0.8)))

    return {
        "ok": False,
        "model": model,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "attempts": max_retries,
        "error": last_err,
        "usage": {},
        **response_meta,
        "prior_responses": prior_responses,
    }


def generate_lite_scenes(
    scenes: list[dict[str, Any]],
    catalog_map: dict[str, dict[str, Any]],
    ref_by_sku: dict[str, list[dict[str, Any]]],
    requested_model: str,
    force: bool = False,
    skip_generate: bool = False,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    LITE_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    probe_path = LITE_CACHE_ROOT / "lite_probe.json"

    cached_ok = all(
        (LITE_CACHE_ROOT / f"{sc['scene_id']}.jpg").is_file()
        and (LITE_CACHE_ROOT / f"{sc['scene_id']}.json").is_file()
        and json.loads((LITE_CACHE_ROOT / f"{sc['scene_id']}.json").read_text(encoding="utf-8")).get("ok")
        for sc in scenes
    )

    if skip_generate and not cached_ok:
        raise RuntimeError("--skip-generate specified, but not all 6 Lite scenes are cached.")

    client = None
    probe_info: dict[str, Any] = {}
    resolved_model = requested_model

    if not skip_generate and (force or not cached_ok):
        client, resolved_model, probe_info = probe_gemini_endpoints(requested_model)
        probe_path.write_text(json.dumps(probe_info, indent=2), encoding="utf-8")
    elif probe_path.is_file():
        probe_info = json.loads(probe_path.read_text(encoding="utf-8"))
        resolved_model = probe_info.get("resolved_model_id", requested_model)

    lite_records: list[dict[str, Any]] = []
    for idx, sc in enumerate(scenes, 1):
        sid = sc["scene_id"]
        img_p = LITE_CACHE_ROOT / f"{sid}.jpg"
        meta_p = LITE_CACHE_ROOT / f"{sid}.json"

        if not force and img_p.is_file() and meta_p.is_file():
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            if meta.get("ok"):
                print(f"  [{idx}/6] {sid}: cached ({meta['model']}, {meta.get('elapsed_s')}s)", flush=True)
                lite_records.append(meta)
                continue

        collage_p = FLASH_CACHE_ROOT / "collages" / f"{sid}_collage.jpg"
        prompt = build_v3_table_prompt(sc, catalog_map, ref_by_sku)
        print(f"  [{idx}/6] {sid} ({sc['background']}, {sc['angle_deg']}deg): generating with {resolved_model}...", flush=True)
        res = generate_single_lite_scene(
            client=client,
            model=resolved_model,
            collage_path=collage_p,
            prompt=prompt,
            out_img_path=img_p,
        )
        meta = {
            **sc,
            "api_mode": "direct_sync",
            "collage_path": str(collage_p),
            **res,
        }
        meta_p.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        if not meta.get("ok"):
            raise RuntimeError(f"Lite generation failed on {sid}: {meta.get('error')}")
        u = meta.get("usage", {})
        print(
            f"           OK {meta['width']}x{meta['height']} in {meta['elapsed_s']}s | "
            f"prompt={u.get('prompt_token_count', 0)} cand={u.get('candidates_token_count', 0)} "
            f"thoughts={u.get('thoughts_token_count', 0)}",
            flush=True,
        )
        lite_records.append(meta)

    return resolved_model, probe_info, lite_records


# ---------------------------------------------------------------------------
# Cost & Latency Analysis
# ---------------------------------------------------------------------------

def _record_cost(record: dict[str, Any], model_key: str) -> dict[str, float]:
    rates_map = PRICING_USD_PER_1M[model_key]
    out: dict[str, float] = {}
    for tier in ("standard", "batch"):
        r = rates_map[tier]
        total_usd = 0.0
        for resp in [*record.get("prior_responses", []), record]:
            u = resp.get("usage") or {}
            prompt_tok = u.get("prompt_token_count", 0)
            cand_tok = u.get("candidates_token_count", 0)
            thoughts_tok = u.get("thoughts_token_count", 0)
            cand_det = u.get("candidates_tokens_details") or {}
            if "IMAGE" in cand_det:
                img_tok = cand_det["IMAGE"]
            elif resp.get("images_returned", 0) > 0:
                img_tok = IMAGE_TOKENS_1K_ESTIMATE * int(resp["images_returned"])
            else:
                img_tok = 0
            text_out_tok = max(0, cand_tok - img_tok) + thoughts_tok
            total_usd += (
                prompt_tok * r["input"]
                + text_out_tok * r["output_text_and_thinking"]
                + img_tok * r["output_image"]
            ) / 1_000_000.0
        out[tier] = total_usd
    return out


def summarize_generation_costs(
    flash_records: list[dict[str, Any]],
    lite_records: list[dict[str, Any]],
    lite_model_id: str,
) -> dict[str, Any]:
    pricing_lite_key = lite_model_id if lite_model_id in PRICING_USD_PER_1M else "gemini-3.1-flash-lite-image"

    def _agg(records: list[dict[str, Any]], model_key: str) -> dict[str, Any]:
        total_skus = sum(len(r["skus"]) for r in records)
        prompt_toks = sum((r.get("usage") or {}).get("prompt_token_count", 0) for r in records)
        prompt_text_toks = sum(((r.get("usage") or {}).get("prompt_tokens_details") or {}).get("TEXT", 0) for r in records)
        prompt_img_toks = sum(((r.get("usage") or {}).get("prompt_tokens_details") or {}).get("IMAGE", 0) for r in records)
        cand_toks = sum((r.get("usage") or {}).get("candidates_token_count", 0) for r in records)
        cand_img_toks = sum(((r.get("usage") or {}).get("candidates_tokens_details") or {}).get("IMAGE", 0) for r in records)
        thoughts_toks = sum((r.get("usage") or {}).get("thoughts_token_count", 0) for r in records)
        total_toks = sum((r.get("usage") or {}).get("total_token_count", 0) for r in records)
        images_returned = sum(r.get("images_returned", 1) for r in records)
        std_usd = sum(_record_cost(r, model_key)["standard"] for r in records)
        batch_usd = sum(_record_cost(r, model_key)["batch"] for r in records)
        n = len(records)
        latencies = [r["elapsed_s"] for r in records if isinstance(r.get("elapsed_s"), (int, float))]

        return {
            "scenes": n,
            "sku_instances": total_skus,
            "images_returned": images_returned,
            "tokens": {
                "prompt_total": prompt_toks,
                "prompt_text": prompt_text_toks,
                "prompt_image": prompt_img_toks,
                "candidates_total": cand_toks,
                "candidates_image": cand_img_toks,
                "candidates_residual_text": cand_toks - cand_img_toks,
                "thoughts": thoughts_toks,
                "total": total_toks,
                "mean_prompt_per_scene": round(prompt_toks / n, 1),
                "mean_candidates_per_scene": round(cand_toks / n, 1),
                "mean_total_per_scene": round(total_toks / n, 1),
            },
            "latency_sync_s": {
                "samples": len(latencies),
                "values": latencies,
                "mean_s": round(statistics.mean(latencies), 3) if latencies else None,
                "p50_s": round(statistics.median(latencies), 3) if latencies else None,
                "min_s": round(min(latencies), 3) if latencies else None,
                "max_s": round(max(latencies), 3) if latencies else None,
            },
            "cost_usd": {
                "matched_6_scenes_standard": round(std_usd, 6),
                "matched_6_scenes_batch_50pct": round(batch_usd, 6),
                "per_image_standard": round(std_usd / n, 6),
                "per_image_batch_50pct": round(batch_usd / n, 6),
                "per_sku_instance_standard": round(std_usd / total_skus, 6),
                "per_sku_instance_batch_50pct": round(batch_usd / total_skus, 6),
                "projected_100_images_standard": round((std_usd / n) * 100.0, 4),
                "projected_100_images_batch_50pct": round((batch_usd / n) * 100.0, 4),
                "projected_1000_images_standard": round((std_usd / n) * 1000.0, 2),
                "projected_1000_images_batch_50pct": round((batch_usd / n) * 1000.0, 2),
            },
        }

    flash_agg = _agg(flash_records, FLASH_MODEL)
    lite_agg = _agg(lite_records, pricing_lite_key)

    # Also load historical Flash synchronous pilot latencies (pilot_v1/v2/v3) for sync latency reference
    pilot_latencies: list[dict[str, Any]] = []
    for pv in ("v1", "v2", "v3"):
        pp = FLASH_CACHE_ROOT / "pilot" / f"pilot_{pv}.json"
        if pp.is_file():
            pm = json.loads(pp.read_text(encoding="utf-8"))
            if isinstance(pm.get("elapsed_s"), (int, float)):
                pilot_latencies.append({"pilot": pv, "elapsed_s": pm["elapsed_s"], "model": pm.get("model")})
    flash_agg["historical_sync_pilot_latency_s"] = {
        "note": "Matched scenes banana_001..006 used async Batch API (no per-image sync latency); these are the 3 recorded sync 6-SKU pilot calls on gemini-3.1-flash-image.",
        "runs": pilot_latencies,
        "mean_s": round(statistics.mean(r["elapsed_s"] for r in pilot_latencies), 3) if pilot_latencies else None,
        "v3_s": next((r["elapsed_s"] for r in pilot_latencies if r["pilot"] == "v3"), None),
    }

    # Note Flash scenes returning >1 image in Batch API vs 1-image-normalized cost
    flash_single_img_std = sum(
        (
            (r["usage"]["prompt_token_count"] * PRICING_USD_PER_1M[FLASH_MODEL]["standard"]["input"])
            + ((r["usage"]["candidates_token_count"] // max(1, r.get("images_returned", 1)) - IMAGE_TOKENS_1K_ESTIMATE)
               * PRICING_USD_PER_1M[FLASH_MODEL]["standard"]["output_text_and_thinking"])
            + (IMAGE_TOKENS_1K_ESTIMATE * PRICING_USD_PER_1M[FLASH_MODEL]["standard"]["output_image"])
        ) / 1_000_000.0
        for r in flash_records
    ) / len(flash_records)
    flash_agg["cost_usd"]["per_single_image_normalized_standard"] = round(flash_single_img_std, 6)
    flash_agg["cost_usd"]["per_single_image_normalized_batch_50pct"] = round(flash_single_img_std * 0.5, 6)

    return {
        "pricing_source": PRICING_SOURCE_URL,
        "rates_usd_per_1m_tokens": PRICING_USD_PER_1M,
        "flash": flash_agg,
        "lite": lite_agg,
    }


# ---------------------------------------------------------------------------
# Pure-ONNX Downstream V2 Benchmark (Zero PyTorch)
# ---------------------------------------------------------------------------

def _download_v2_models() -> tuple[Path, Path]:
    from huggingface_hub import hf_hub_download

    TMP_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    det_path = Path(
        hf_hub_download(
            repo_id=HF_MODEL_REPO,
            filename="experiments/D2_v2_yolo11s_nc1/D2_v2_yolo11s_nc1.onnx",
            local_dir=str(TMP_MODEL_DIR),
        )
    )
    emb_path = Path(
        hf_hub_download(
            repo_id=HF_MODEL_REPO,
            filename="experiments/E7_v2_siglip2_dora_balanced/E7_v2_siglip2_dora_balanced.onnx",
            local_dir=str(TMP_MODEL_DIR),
        )
    )
    return det_path, emb_path


def _letterbox(im: np.ndarray, new_shape: int = 640) -> tuple[np.ndarray, float, tuple[float, float]]:
    h, w = im.shape[:2]
    r = min(new_shape / h, new_shape / w)
    nw, nh = round(w * r), round(h * r)
    dw, dh = (new_shape - nw) / 2.0, (new_shape - nh) / 2.0
    resized = cv2.resize(im, (nw, nh), interpolation=cv2.INTER_LINEAR)
    top, bottom = round(dh - 0.1), round(dh + 0.1)
    left, right = round(dw - 0.1), round(dw + 0.1)
    out = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114))
    return out, r, (dw, dh)


def _nms_xyxy(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.45) -> list[int]:
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[order[1:]] - inter + 1e-9)
        order = order[1:][iou <= iou_thresh]
    return keep


def detect_yolo_onnx(
    sess: Any,
    img_rgb: np.ndarray,
    conf_thresh: float = 0.25,
    iou_thresh: float = 0.45,
) -> tuple[list[dict[str, Any]], float]:
    in_name = sess.get_inputs()[0].name
    in_shape = sess.get_inputs()[0].shape
    imgsz = int(in_shape[2]) if isinstance(in_shape[2], int) else 640

    lb, r, (dw, dh) = _letterbox(img_rgb, imgsz)
    inp = np.ascontiguousarray(np.transpose(lb.astype(np.float32) / 255.0, (2, 0, 1))[None, ...])

    t0 = time.perf_counter()
    out = sess.run(None, {in_name: inp})[0]
    onnx_ms = (time.perf_counter() - t0) * 1000.0

    preds = out[0].T if (out.ndim == 3 and out.shape[1] < out.shape[2]) else out[0]
    h, w = img_rgb.shape[:2]
    boxes, scores = [], []
    for row in preds:
        cx, cy, bw, bh, conf = row[:5]
        if conf < conf_thresh:
            continue
        x1 = float(np.clip(((cx - bw / 2.0) - dw) / r, 0, w))
        y1 = float(np.clip(((cy - bh / 2.0) - dh) / r, 0, h))
        x2 = float(np.clip(((cx + bw / 2.0) - dw) / r, 0, w))
        y2 = float(np.clip(((cy + bh / 2.0) - dh) / r, 0, h))
        if (x2 - x1) < 12 or (y2 - y1) < 12:
            continue
        boxes.append([x1, y1, x2, y2])
        scores.append(float(conf))

    if not boxes:
        return [], onnx_ms
    boxes_np = np.array(boxes, dtype=np.float32)
    scores_np = np.array(scores, dtype=np.float32)
    keep = _nms_xyxy(boxes_np, scores_np, iou_thresh=iou_thresh)
    return (
        [{"bbox": [round(float(v), 1) for v in boxes_np[i]], "conf": round(float(scores_np[i]), 4)} for i in keep],
        onnx_ms,
    )


def embed_siglip_onnx(sess: Any, crops_rgb: list[Image.Image]) -> tuple[np.ndarray, float]:
    if not crops_rgb:
        return np.zeros((0, 768), dtype=np.float32), 0.0
    in_name = sess.get_inputs()[0].name
    in_shape = sess.get_inputs()[0].shape
    sz = int(in_shape[2]) if isinstance(in_shape[2], int) else 224

    batch = []
    for im in crops_rgb:
        sq = ImageOps.pad(im.convert("RGB"), (sz, sz), color=LETTERBOX_FILL_RGB, method=Image.Resampling.BICUBIC)
        arr = (np.array(sq, dtype=np.float32) / 255.0 - 0.5) / 0.5
        batch.append(np.transpose(arr, (2, 0, 1)))
    inp = np.ascontiguousarray(np.stack(batch, axis=0), dtype=np.float32)

    outs = []
    onnx_ms = 0.0
    for i in range(0, len(inp), 16):
        t0 = time.perf_counter()
        o = sess.run(None, {in_name: inp[i : i + 16]})[0]
        onnx_ms += (time.perf_counter() - t0) * 1000.0
        outs.append(o)
    embs = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.linalg.norm(embs, axis=1, keepdims=True) + 1e-12
    return embs / norms, onnx_ms


def build_gallery_matrix(
    emb_sess: Any,
    skus: list[dict[str, Any]],
    ref_by_sku: dict[str, list[dict[str, Any]]],
) -> tuple[np.ndarray, list[str]]:
    sku_ids = [s["id"] for s in skus]
    vecs = []
    for sid in sku_ids:
        refs = ref_by_sku.get(sid, [])[:4]
        imgs = []
        for r in refs:
            p = REF_ROOT / r["cutout_path"]
            if not p.exists():
                p = REF_ROOT / r["raw_path"]
            if p.exists():
                with Image.open(p) as im_f:
                    im = im_f.convert("RGBA")
                bg = Image.new("RGBA", im.size, (*LETTERBOX_FILL_RGB, 255))
                bg.alpha_composite(im)
                imgs.append(bg.convert("RGB"))
        embs, _ = embed_siglip_onnx(emb_sess, imgs)
        proto = embs.mean(axis=0)
        proto /= np.linalg.norm(proto) + 1e-12
        vecs.append(proto)
    return np.stack(vecs, axis=0), sku_ids


def evaluate_model_cohort(
    label: str,
    img_dir: Path,
    scenes: list[dict[str, Any]],
    det_sess: Any,
    emb_sess: Any,
    gallery_mat: np.ndarray,
    sku_ids_ordered: list[str],
    conf_thresh: float,
    iou_thresh: float,
) -> dict[str, Any]:
    sku_to_idx = {sid: i for i, sid in enumerate(sku_ids_ordered)}

    total_prompted = 0
    total_raw_det = 0
    total_capped_det = 0
    total_assigned = 0
    exact_count_scenes = 0
    over_count_scenes = 0
    under_count_scenes = 0
    capped_count_recovered = 0

    unc_top1_in_scene_capped = 0
    unc_top3_in_scene_capped = 0
    unc_top5_in_scene_capped = 0
    unc_exact_vs_assigned = 0
    unc_top1_in_scene_raw = 0
    unique_prompt_hits_top1 = 0

    all_constrained_sims: list[float] = []
    all_top1_cosines_capped: list[float] = []
    all_margins_capped: list[float] = []
    all_top1_cosines_raw: list[float] = []
    all_margins_raw: list[float] = []
    det_ms_list: list[float] = []
    emb_ms_list: list[float] = []

    per_scene: list[dict[str, Any]] = []

    for sc in scenes:
        sid = sc["scene_id"]
        img_p = img_dir / f"{sid}.jpg"
        im_pil = Image.open(img_p).convert("RGB")
        im_np = np.array(im_pil)
        w, h = im_pil.size
        scene_skus: list[str] = sc["skus"]
        total_prompted += len(scene_skus)

        raw_dets, det_ms = detect_yolo_onnx(det_sess, im_np, conf_thresh=conf_thresh, iou_thresh=iou_thresh)
        raw_dets = sorted(raw_dets, key=lambda d: d["conf"], reverse=True)
        det_ms_list.append(det_ms)

        n_raw = len(raw_dets)
        n_prompt = len(scene_skus)
        total_raw_det += n_raw
        capped_count_recovered += min(n_raw, n_prompt)
        if n_raw == n_prompt:
            exact_count_scenes += 1
        elif n_raw > n_prompt:
            over_count_scenes += 1
        else:
            under_count_scenes += 1

        # Embed ALL raw detections (for uncapped + capped stats)
        raw_crops = []
        for d in raw_dets:
            x1, y1, x2, y2 = d["bbox"]
            pad_x, pad_y = (x2 - x1) * 0.04, (y2 - y1) * 0.04
            cx1, cy1 = max(0, int(x1 - pad_x)), max(0, int(y1 - pad_y))
            cx2, cy2 = min(w, int(x2 + pad_x)), min(h, int(y2 + pad_y))
            raw_crops.append(im_pil.crop((cx1, cy1, cx2, cy2)))

        raw_embs, emb_ms = embed_siglip_onnx(emb_sess, raw_crops)
        emb_ms_list.append(emb_ms)
        sims_all = raw_embs @ gallery_mat.T if len(raw_crops) > 0 else np.zeros((0, len(sku_ids_ordered)), dtype=np.float32)

        for i in range(n_raw):
            row_sim = sims_all[i]
            top_order = np.argsort(row_sim)[::-1]
            t1_sku = sku_ids_ordered[int(top_order[0])]
            t1_sim = float(row_sim[top_order[0]])
            t2_sim = float(row_sim[top_order[1]])
            all_top1_cosines_raw.append(t1_sim)
            all_margins_raw.append(t1_sim - t2_sim)
            if t1_sku in scene_skus:
                unc_top1_in_scene_raw += 1

        # Capped top (len(scene_skus) + 2) matching banana_synth_pipeline.py auto-label
        cap_k = len(scene_skus) + 2
        dets = raw_dets[:cap_k]
        sims_100 = sims_all[:cap_k]
        total_capped_det += len(dets)

        scene_sku_indices = [sku_to_idx[s] for s in scene_skus]
        assigned_map: dict[int, tuple[str, float]] = {}
        if len(dets) > 0:
            sub_sims = sims_100[:, scene_sku_indices]
            row_ind, col_ind = linear_sum_assignment(-sub_sims)
            for r_i, c_i in zip(row_ind, col_ind):
                sim_val = float(sub_sims[r_i, c_i])
                assigned_map[int(r_i)] = (scene_skus[int(c_i)], sim_val)
                all_constrained_sims.append(sim_val)
                total_assigned += 1

        det_rows = []
        scene_top1_hits = 0
        scene_unique_hit_skus: set[str] = set()
        scene_margins: list[float] = []
        scene_top1_cosines: list[float] = []

        for i, d in enumerate(dets):
            row_sim = sims_100[i]
            top_order = np.argsort(row_sim)[::-1]
            t1_sku = sku_ids_ordered[int(top_order[0])]
            t1_sim = float(row_sim[top_order[0]])
            t2_sim = float(row_sim[top_order[1]])
            margin = t1_sim - t2_sim
            top3_skus = [sku_ids_ordered[int(k)] for k in top_order[:3]]
            top5_skus = [sku_ids_ordered[int(k)] for k in top_order[:5]]

            in_scene_1 = t1_sku in scene_skus
            if in_scene_1:
                unc_top1_in_scene_capped += 1
                scene_top1_hits += 1
                scene_unique_hit_skus.add(t1_sku)
            if any(s in scene_skus for s in top3_skus):
                unc_top3_in_scene_capped += 1
            if any(s in scene_skus for s in top5_skus):
                unc_top5_in_scene_capped += 1

            assigned_sku, assigned_sim = assigned_map.get(i, (None, 0.0))
            if assigned_sku is not None and t1_sku == assigned_sku:
                unc_exact_vs_assigned += 1

            all_top1_cosines_capped.append(t1_sim)
            all_margins_capped.append(margin)
            scene_top1_cosines.append(t1_sim)
            scene_margins.append(margin)

            det_rows.append({
                "det_idx": i,
                "bbox": d["bbox"],
                "det_conf": d["conf"],
                "assigned_sku": assigned_sku,
                "assigned_sim": round(assigned_sim, 4),
                "unconstrained_top1": t1_sku,
                "unconstrained_top1_sim": round(t1_sim, 4),
                "unconstrained_margin": round(margin, 4),
                "unconstrained_in_scene": in_scene_1,
            })

        unique_prompt_hits_top1 += len(scene_unique_hit_skus)
        per_scene.append({
            "scene_id": sid,
            "background": sc["background"],
            "background_label": BG_MAP[sc["background"]]["label"],
            "angle_deg": sc["angle_deg"],
            "num_prompted": n_prompt,
            "num_raw_detected": n_raw,
            "num_capped_detected": len(dets),
            "num_assigned": len(assigned_map),
            "box_recovery_constrained": round(len(assigned_map) / n_prompt, 4),
            "unconstrained_top1_in_scene_count": scene_top1_hits,
            "unconstrained_top1_in_scene_rate": round(scene_top1_hits / max(1, len(dets)), 4),
            "unique_prompt_sku_recall_at_1": round(len(scene_unique_hit_skus) / n_prompt, 4),
            "mean_top1_cosine": round(float(np.mean(scene_top1_cosines)) if scene_top1_cosines else 0.0, 4),
            "mean_cosine_margin": round(float(np.mean(scene_margins)) if scene_margins else 0.0, 4),
            "det_onnx_ms": round(det_ms, 2),
            "emb_onnx_ms": round(emb_ms, 2),
            "detections": det_rows,
        })

    summary = {
        "cohort": label,
        "scenes_evaluated": len(scenes),
        "total_prompted_items": total_prompted,
        "total_raw_detected_boxes": total_raw_det,
        "total_capped_detected_boxes": total_capped_det,
        "total_assigned_crops": total_assigned,
        "exact_count_scenes_raw": exact_count_scenes,
        "over_count_scenes_raw": over_count_scenes,
        "under_count_scenes_raw": under_count_scenes,
        "capped_count_recovery_raw": round(capped_count_recovered / max(1, total_prompted), 4),
        "box_recovery_constrained_rate": round(total_assigned / max(1, total_prompted), 4),
        "unconstrained_top1_in_scene_rate": round(unc_top1_in_scene_capped / max(1, total_capped_det), 4),
        "unconstrained_top1_in_scene_raw_rate": round(unc_top1_in_scene_raw / max(1, total_raw_det), 4),
        "unconstrained_top3_in_scene_rate": round(unc_top3_in_scene_capped / max(1, total_capped_det), 4),
        "unconstrained_top5_in_scene_rate": round(unc_top5_in_scene_capped / max(1, total_capped_det), 4),
        "unique_prompt_sku_recall_at_1": round(unique_prompt_hits_top1 / max(1, total_prompted), 4),
        "unconstrained_exact_match_vs_constrained": round(unc_exact_vs_assigned / max(1, total_assigned), 4),
        "mean_constrained_cosine_sim": round(float(np.mean(all_constrained_sims)) if all_constrained_sims else 0.0, 4),
        "mean_top1_cosine_sim": round(float(np.mean(all_top1_cosines_capped)) if all_top1_cosines_capped else 0.0, 4),
        "mean_unconstrained_cosine_margin": round(float(np.mean(all_margins_capped)) if all_margins_capped else 0.0, 4),
        "mean_top1_cosine_sim_raw": round(float(np.mean(all_top1_cosines_raw)) if all_top1_cosines_raw else 0.0, 4),
        "mean_unconstrained_cosine_margin_raw": round(float(np.mean(all_margins_raw)) if all_margins_raw else 0.0, 4),
        "mean_det_onnx_ms_per_image": round(float(np.mean(det_ms_list)), 2),
        "mean_emb_onnx_ms_per_image": round(float(np.mean(emb_ms_list)), 2),
    }
    return {"summary": summary, "per_scene": per_scene}


def run_onnx_benchmark(
    scenes: list[dict[str, Any]],
    catalog_map: dict[str, dict[str, Any]],
    skus: list[dict[str, Any]],
    ref_by_sku: dict[str, list[dict[str, Any]]],
    conf_thresh: float,
    iou_thresh: float,
) -> dict[str, Any]:
    import onnxruntime as ort

    det_path, emb_path = _download_v2_models()
    so = ort.SessionOptions()
    so.intra_op_num_threads = 4
    so.inter_op_num_threads = 1
    det_sess = ort.InferenceSession(str(det_path), so, providers=["CPUExecutionProvider"])
    emb_sess = ort.InferenceSession(str(emb_path), so, providers=["CPUExecutionProvider"])

    # Warm-up ONNX sessions
    warm_im = Image.open(FLASH_CACHE_ROOT / "raw" / f"{scenes[0]['scene_id']}.jpg").convert("RGB")
    for _ in range(2):
        detect_yolo_onnx(det_sess, np.array(warm_im), conf_thresh=conf_thresh, iou_thresh=iou_thresh)
        embed_siglip_onnx(emb_sess, [warm_im.resize((224, 224))])

    gallery_mat, sku_ids_ordered = build_gallery_matrix(emb_sess, skus, ref_by_sku)
    print(f"ONNX benchmark ready: gallery={gallery_mat.shape}, conf={conf_thresh}, iou={iou_thresh}", flush=True)

    flash_res = evaluate_model_cohort(
        label=FLASH_MODEL,
        img_dir=FLASH_CACHE_ROOT / "raw",
        scenes=scenes,
        det_sess=det_sess,
        emb_sess=emb_sess,
        gallery_mat=gallery_mat,
        sku_ids_ordered=sku_ids_ordered,
        conf_thresh=conf_thresh,
        iou_thresh=iou_thresh,
    )
    lite_res = evaluate_model_cohort(
        label="gemini-3.1-flash-lite-image",
        img_dir=LITE_CACHE_ROOT,
        scenes=scenes,
        det_sess=det_sess,
        emb_sess=emb_sess,
        gallery_mat=gallery_mat,
        sku_ids_ordered=sku_ids_ordered,
        conf_thresh=conf_thresh,
        iou_thresh=iou_thresh,
    )
    return {
        "models": {
            "detector": "D2_v2_yolo11s_nc1.onnx",
            "embedder": "E7_v2_siglip2_dora_balanced.onnx",
            "source_repo": HF_MODEL_REPO,
            "runtime": f"onnxruntime {ort.__version__} (CPUExecutionProvider, zero PyTorch)",
            "conf_thresh": conf_thresh,
            "iou_thresh": iou_thresh,
        },
        "flash": flash_res,
        "lite": lite_res,
    }


# ---------------------------------------------------------------------------
# Charts (<= 3 MB compact DPI ~105)
# ---------------------------------------------------------------------------

def render_side_by_side_chart(
    scenes: list[dict[str, Any]],
    onnx_results: dict[str, Any],
    lite_records: list[dict[str, Any]],
    out_path: Path,
) -> None:
    flash_by_id = {r["scene_id"]: r for r in onnx_results["flash"]["per_scene"]}
    lite_by_id = {r["scene_id"]: r for r in onnx_results["lite"]["per_scene"]}
    lite_meta_by_id = {r["scene_id"]: r for r in lite_records}

    n_rows = len(scenes)
    fig, axes = plt.subplots(n_rows, 3, figsize=(14.2, 3.05 * n_rows), dpi=98)
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "Head-to-Head Visual & D2_v2 + E7_v2 Comparison: Nano Banana 2 (Flash) vs Nano Banana 2 Lite",
        color="white",
        fontsize=12.5,
        fontweight="bold",
        y=0.994,
    )

    def _draw_dets(ax: Any, img: Image.Image, row_res: dict[str, Any]) -> None:
        ax.imshow(img)
        for d in row_res["detections"]:
            x1, y1, x2, y2 = d["bbox"]
            in_scene = d["unconstrained_in_scene"]
            color = "#22c55e" if in_scene else "#f59e0b"
            rect = patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=1.8, edgecolor=color, facecolor="none")
            ax.add_patch(rect)
            lbl = d["unconstrained_top1"][:16] + f" ({d['unconstrained_top1_sim']:.2f})"
            ax.text(
                x1 + 2,
                max(13, y1 - 3),
                lbl,
                color="white",
                fontsize=6.3,
                fontweight="bold",
                bbox={"facecolor": color, "alpha": 0.85, "pad": 1.2, "edgecolor": "none"},
            )

    for row_idx, sc in enumerate(scenes):
        sid = sc["scene_id"]
        bg_label = BG_MAP[sc["background"]]["label"]
        collage_p = FLASH_CACHE_ROOT / "collages" / f"{sid}_collage.jpg"
        flash_p = FLASH_CACHE_ROOT / "raw" / f"{sid}.jpg"
        lite_p = LITE_CACHE_ROOT / f"{sid}.jpg"

        ax0, ax1, ax2 = axes[row_idx]
        for ax in (ax0, ax1, ax2):
            ax.set_facecolor("#1e293b")
            ax.set_xticks([])
            ax.set_yticks([])

        ax0.imshow(Image.open(collage_p).convert("RGB"))
        ax0.set_title(
            f"{sid} | {bg_label} ({sc['angle_deg']}°)\nInput Collage ({len(sc['skus'])} SKUs)",
            color="#f8fafc",
            fontsize=8.5,
            fontweight="bold",
            pad=4,
        )

        f_res = flash_by_id[sid]
        _draw_dets(ax1, Image.open(flash_p).convert("RGB"), f_res)
        ax1.set_title(
            f"Nano Banana 2 (Flash) | Raw dets={f_res['num_raw_detected']} | "
            f"Top-1={f_res['unconstrained_top1_in_scene_count']}/{f_res['num_capped_detected']} "
            f"({f_res['unconstrained_top1_in_scene_rate']*100:.0f}%)",
            color="#93c5fd",
            fontsize=8.3,
            fontweight="bold",
            pad=4,
        )

        l_res = lite_by_id[sid]
        l_meta = lite_meta_by_id[sid]
        _draw_dets(ax2, Image.open(lite_p).convert("RGB"), l_res)
        ax2.set_title(
            f"Nano Banana 2 Lite ({l_meta['elapsed_s']:.1f}s) | Raw dets={l_res['num_raw_detected']} | "
            f"Top-1={l_res['unconstrained_top1_in_scene_count']}/{l_res['num_capped_detected']} "
            f"({l_res['unconstrained_top1_in_scene_rate']*100:.0f}%)",
            color="#86efac",
            fontsize=8.3,
            fontweight="bold",
            pad=4,
        )

    plt.tight_layout(rect=[0, 0.005, 1, 0.985])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=98, facecolor=fig.get_facecolor(), pil_kwargs={"optimize": True, "compress_level": 9})
    plt.close(fig)


def render_cost_quality_chart(
    cost_summary: dict[str, Any],
    onnx_results: dict[str, Any],
    out_path: Path,
) -> None:
    fig, axes = plt.subplots(2, 3, figsize=(16.5, 9.6), dpi=130)
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "Nano Banana 2 (Flash) vs Nano Banana 2 Lite: Cost, Latency, Tokens & Downstream V2 ONNX Quality",
        color="white",
        fontsize=13.5,
        fontweight="bold",
        y=0.98,
    )

    f_cost = cost_summary["flash"]["cost_usd"]
    l_cost = cost_summary["lite"]["cost_usd"]
    f_tok = cost_summary["flash"]["tokens"]
    l_tok = cost_summary["lite"]["tokens"]
    f_qa = onnx_results["flash"]["summary"]
    l_qa = onnx_results["lite"]["summary"]

    def _style_ax(ax: Any, title: str, ylabel: str) -> None:
        ax.set_facecolor("#1e293b")
        ax.set_title(title, color="white", fontsize=10.5, fontweight="bold", pad=8)
        ax.set_ylabel(ylabel, color="#cbd5e1", fontsize=9)
        ax.tick_params(colors="#cbd5e1", labelsize=8.5)
        ax.grid(axis="y", alpha=0.2, color="#94a3b8")
        for sp in ax.spines.values():
            sp.set_edgecolor("#334155")

    # 1. Cost per Image (Standard & Batch-50%, in US cents)
    ax = axes[0, 0]
    _style_ax(ax, "Cost per Generated Image (US cents)", "USD cents / image")
    x = np.arange(2)
    w = 0.34
    b1 = ax.bar(
        x - w / 2,
        [f_cost["per_single_image_normalized_standard"] * 100, f_cost["per_single_image_normalized_batch_50pct"] * 100],
        width=w,
        label="Flash Image",
        color="#3b82f6",
    )
    b2 = ax.bar(
        x + w / 2,
        [l_cost["per_image_standard"] * 100, l_cost["per_image_batch_50pct"] * 100],
        width=w,
        label="Flash-Lite Image",
        color="#10b981",
    )
    ax.set_xticks(x)
    ax.set_xticklabels(["Standard API", "Batch API (-50%)"])
    for bars in (b1, b2):
        for b in bars:
            v = b.get_height()
            ax.text(b.get_x() + b.get_width() / 2, v + 0.15, f"{v:.2f}¢", ha="center", color="white", fontsize=8.5, fontweight="bold")
    ax.margins(y=0.18)
    ax.legend(facecolor="#0f172a", edgecolor="#334155", labelcolor="white", fontsize=8.5)

    # 2. Synchronous Latency (s/image)
    ax = axes[0, 1]
    _style_ax(ax, "Synchronous Generation Latency", "Seconds / image")
    f_sync = cost_summary["flash"]["historical_sync_pilot_latency_s"]
    l_sync = cost_summary["lite"]["latency_sync_s"]
    lat_labels = ["Flash Sync\n(V3 Pilot)", "Flash Sync\n(V1-V3 Mean)", "Flash-Lite\n(6-Scene Mean)", "Flash-Lite\n(6-Scene p50)"]
    lat_vals = [f_sync["v3_s"] or 0.0, f_sync["mean_s"] or 0.0, l_sync["mean_s"] or 0.0, l_sync["p50_s"] or 0.0]
    bars = ax.bar(lat_labels, lat_vals, color=["#60a5fa", "#3b82f6", "#10b981", "#34d399"], width=0.55)
    for b, v in zip(bars, lat_vals):
        ax.text(b.get_x() + b.get_width() / 2, v + 0.15, f"{v:.2f}s", ha="center", color="white", fontsize=8.5, fontweight="bold")
    ax.margins(y=0.18)

    # 3. Mean Tokens per Scene
    ax = axes[0, 2]
    _style_ax(ax, "Mean Token Consumption per Scene", "Tokens / scene")
    cats = ["Prompt\nTokens", "Candidate\nTokens", "Total\nTokens"]
    x = np.arange(len(cats))
    b1 = ax.bar(x - w / 2, [f_tok["mean_prompt_per_scene"], f_tok["mean_candidates_per_scene"], f_tok["mean_total_per_scene"]], width=w, label="Flash Image", color="#3b82f6")
    b2 = ax.bar(x + w / 2, [l_tok["mean_prompt_per_scene"], l_tok["mean_candidates_per_scene"], l_tok["mean_total_per_scene"]], width=w, label="Flash-Lite Image", color="#10b981")
    ax.set_xticks(x)
    ax.set_xticklabels(cats)
    for bars in (b1, b2):
        for b in bars:
            v = b.get_height()
            ax.text(b.get_x() + b.get_width() / 2, v + 40, f"{v:,.0f}", ha="center", color="white", fontsize=8, fontweight="bold")
    ax.margins(y=0.18)
    ax.legend(facecolor="#0f172a", edgecolor="#334155", labelcolor="white", fontsize=8.5)

    # 4. Box Recovery & Detection Counts
    ax = axes[1, 0]
    _style_ax(ax, "D2_v2 Detector Box Recovery (%)", "Rate (%)")
    rec_cats = ["Constrained\nBox Recovery", "Capped Raw\nCount Recovery", "Exact Count\nScenes (Raw)"]
    x = np.arange(len(rec_cats))
    f_rec = [
        f_qa["box_recovery_constrained_rate"] * 100,
        f_qa["capped_count_recovery_raw"] * 100,
        (f_qa["exact_count_scenes_raw"] / f_qa["scenes_evaluated"]) * 100,
    ]
    l_rec = [
        l_qa["box_recovery_constrained_rate"] * 100,
        l_qa["capped_count_recovery_raw"] * 100,
        (l_qa["exact_count_scenes_raw"] / l_qa["scenes_evaluated"]) * 100,
    ]
    b1 = ax.bar(x - w / 2, f_rec, width=w, label=f"Flash ({f_qa['total_raw_detected_boxes']} raw dets)", color="#3b82f6")
    b2 = ax.bar(x + w / 2, l_rec, width=w, label=f"Lite ({l_qa['total_raw_detected_boxes']} raw dets)", color="#10b981")
    ax.set_xticks(x)
    ax.set_xticklabels(rec_cats)
    ax.set_ylim(0, 118)
    for bars in (b1, b2):
        for b in bars:
            v = b.get_height()
            ax.text(b.get_x() + b.get_width() / 2, v + 1.5, f"{v:.1f}%", ha="center", color="white", fontsize=8, fontweight="bold")
    ax.legend(facecolor="#0f172a", edgecolor="#334155", labelcolor="white", fontsize=8)

    # 5. Unconstrained 100-SKU Retrieval (E7_v2)
    ax = axes[1, 1]
    _style_ax(ax, "E7_v2 Unconstrained 100-SKU Retrieval (%)", "Accuracy / Recall (%)")
    ret_cats = ["Top-1\nIn-Scene", "Top-3\nIn-Scene", "Unique SKU\nRecall@1", "Top-1 = Assigned\nAgreement"]
    x = np.arange(len(ret_cats))
    f_ret = [
        f_qa["unconstrained_top1_in_scene_rate"] * 100,
        f_qa["unconstrained_top3_in_scene_rate"] * 100,
        f_qa["unique_prompt_sku_recall_at_1"] * 100,
        f_qa["unconstrained_exact_match_vs_constrained"] * 100,
    ]
    l_ret = [
        l_qa["unconstrained_top1_in_scene_rate"] * 100,
        l_qa["unconstrained_top3_in_scene_rate"] * 100,
        l_qa["unique_prompt_sku_recall_at_1"] * 100,
        l_qa["unconstrained_exact_match_vs_constrained"] * 100,
    ]
    b1 = ax.bar(x - w / 2, f_ret, width=w, label="Flash Image", color="#3b82f6")
    b2 = ax.bar(x + w / 2, l_ret, width=w, label="Flash-Lite Image", color="#10b981")
    ax.set_xticks(x)
    ax.set_xticklabels(ret_cats, fontsize=8)
    ax.set_ylim(0, 115)
    for bars in (b1, b2):
        for b in bars:
            v = b.get_height()
            ax.text(b.get_x() + b.get_width() / 2, v + 1.5, f"{v:.1f}%", ha="center", color="white", fontsize=8, fontweight="bold")
    ax.legend(facecolor="#0f172a", edgecolor="#334155", labelcolor="white", fontsize=8.5)

    # 6. Cosine Similarity & Margin
    ax = axes[1, 2]
    _style_ax(ax, "E7_v2 Embedding Similarity & Margin", "Cosine Similarity")
    cos_cats = ["Mean Top-1\nCosine", "Mean Constrained\nCosine", "Mean Cosine Margin\n(Top1 - Top2)"]
    x = np.arange(len(cos_cats))
    f_cos = [f_qa["mean_top1_cosine_sim"], f_qa["mean_constrained_cosine_sim"], f_qa["mean_unconstrained_cosine_margin"]]
    l_cos = [l_qa["mean_top1_cosine_sim"], l_qa["mean_constrained_cosine_sim"], l_qa["mean_unconstrained_cosine_margin"]]
    b1 = ax.bar(x - w / 2, f_cos, width=w, label="Flash Image", color="#3b82f6")
    b2 = ax.bar(x + w / 2, l_cos, width=w, label="Flash-Lite Image", color="#10b981")
    ax.set_xticks(x)
    ax.set_xticklabels(cos_cats)
    ax.set_ylim(0, max(*f_cos, *l_cos) * 1.25)
    for bars in (b1, b2):
        for b in bars:
            v = b.get_height()
            ax.text(b.get_x() + b.get_width() / 2, v + 0.012, f"{v:.3f}", ha="center", color="white", fontsize=8, fontweight="bold")
    ax.legend(facecolor="#0f172a", edgecolor="#334155", labelcolor="white", fontsize=8.5)

    plt.tight_layout(rect=[0, 0.01, 1, 0.94])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=130, facecolor=fig.get_facecolor())
    plt.close(fig)


# ---------------------------------------------------------------------------
# HuggingFace Upload (6 Lite images + comparison JSON under v3_banana_lite/)
# ---------------------------------------------------------------------------

def upload_to_huggingface(scenes: list[dict[str, Any]], metrics_path: Path) -> dict[str, Any]:
    from huggingface_hub import HfApi

    api = HfApi()
    uploaded_files: list[str] = []

    for sc in scenes:
        sid = sc["scene_id"]
        for ext in (".jpg", ".json"):
            local_p = LITE_CACHE_ROOT / f"{sid}{ext}"
            remote_p = f"{HF_UPLOAD_SUBDIR}/{sid}{ext}"
            api.upload_file(
                path_or_fileobj=str(local_p),
                path_in_repo=remote_p,
                repo_id=HF_DATASET_REPO,
                repo_type="dataset",
                commit_message=f"Add {remote_p} for #495 Flash vs Flash-Lite comparison",
            )
            uploaded_files.append(remote_p)

    remote_metrics = f"{HF_UPLOAD_SUBDIR}/banana_vs_lite_comparison.json"
    api.upload_file(
        path_or_fileobj=str(metrics_path),
        path_in_repo=remote_metrics,
        repo_id=HF_DATASET_REPO,
        repo_type="dataset",
        commit_message="Add banana_vs_lite_comparison.json (#495)",
    )
    uploaded_files.append(remote_metrics)
    return {
        "repo_id": HF_DATASET_REPO,
        "subdir": HF_UPLOAD_SUBDIR,
        "files_uploaded": uploaded_files,
    }


# ---------------------------------------------------------------------------
# Main CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Head-to-head Nano Banana 2 vs Lite comparison (#495)")
    parser.add_argument("--model", default="gemini-3.1-flash-lite-image")
    parser.add_argument("--skip-generate", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-hf-upload", action="store_true")
    parser.add_argument("--keep-tmp-models", action="store_true")
    parser.add_argument("--conf-thresh", type=float, default=0.25)
    parser.add_argument("--iou-thresh", type=float, default=0.45)
    args = parser.parse_args()

    catalog_map, skus = load_catalog()
    ref_by_sku = load_ref_index()
    scenes = select_matched_scenes(FLASH_CACHE_ROOT / "scene_plan.json")
    print(f"Selected {len(scenes)} matched scenes: {[s['scene_id'] + ':' + s['background'] for s in scenes]}")

    flash_records = [
        json.loads((FLASH_CACHE_ROOT / "raw" / f"{sc['scene_id']}.json").read_text(encoding="utf-8"))
        for sc in scenes
    ]

    lite_model_id, probe_info, lite_records = generate_lite_scenes(
        scenes=scenes,
        catalog_map=catalog_map,
        ref_by_sku=ref_by_sku,
        requested_model=args.model,
        force=args.force,
        skip_generate=args.skip_generate,
    )

    cost_summary = summarize_generation_costs(flash_records, lite_records, lite_model_id)

    try:
        onnx_results = run_onnx_benchmark(
            scenes=scenes,
            catalog_map=catalog_map,
            skus=skus,
            ref_by_sku=ref_by_sku,
            conf_thresh=args.conf_thresh,
            iou_thresh=args.iou_thresh,
        )
    finally:
        if not args.keep_tmp_models and TMP_MODEL_DIR.exists():
            shutil.rmtree(TMP_MODEL_DIR, ignore_errors=True)
            print(f"Cleaned up temporary ONNX cache: {TMP_MODEL_DIR}")

    side_by_side_path = CHARTS_DIR / "banana2_vs_lite_side_by_side.png"
    metrics_chart_path = CHARTS_DIR / "banana2_vs_lite_cost_quality_metrics.png"
    render_side_by_side_chart(scenes, onnx_results, lite_records, side_by_side_path)
    render_cost_quality_chart(cost_summary, onnx_results, metrics_chart_path)

    payload: dict[str, Any] = {
        "schema_version": "1.0.0",
        "issue": 495,
        "flash_model": FLASH_MODEL,
        "lite_model": lite_model_id,
        "endpoint_probe": probe_info,
        "matched_scenes": [
            {
                "scene_id": sc["scene_id"],
                "background": sc["background"],
                "background_label": BG_MAP[sc["background"]]["label"],
                "angle_deg": sc["angle_deg"],
                "lighting": sc["lighting"],
                "occlusion": sc["occlusion"],
                "skus": sc["skus"],
                "flash_usage": fr.get("usage", {}),
                "flash_images_returned": fr.get("images_returned", 1),
                "flash_dimensions": f"{fr.get('width')}x{fr.get('height')}",
                "lite_usage": lr.get("usage", {}),
                "lite_images_returned": lr.get("images_returned", 1),
                "lite_dimensions": f"{lr.get('width')}x{lr.get('height')}",
                "lite_elapsed_s": lr.get("elapsed_s"),
                "lite_model_version": lr.get("model_version"),
            }
            for sc, fr, lr in zip(scenes, flash_records, lite_records)
        ],
        "cost_and_latency": cost_summary,
        "onnx_benchmark": onnx_results,
        "charts": {
            "side_by_side": str(side_by_side_path.relative_to(REPO_ROOT)),
            "side_by_side_bytes": side_by_side_path.stat().st_size,
            "cost_quality_metrics": str(metrics_chart_path.relative_to(REPO_ROOT)),
            "cost_quality_metrics_bytes": metrics_chart_path.stat().st_size,
        },
    }

    METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    METRICS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if not args.skip_hf_upload:
        hf_res = upload_to_huggingface(scenes, METRICS_PATH)
        payload["huggingface_upload"] = hf_res
        METRICS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print("\n=== SUMMARY ===")
    print(json.dumps({
        "lite_model": lite_model_id,
        "flash_onnx": onnx_results["flash"]["summary"],
        "lite_onnx": onnx_results["lite"]["summary"],
        "flash_cost": cost_summary["flash"]["cost_usd"],
        "lite_cost": cost_summary["lite"]["cost_usd"],
        "lite_latency": cost_summary["lite"]["latency_sync_s"],
        "charts": payload["charts"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
