#!/usr/bin/env python3
"""Gemini 'Nano Banana' Photorealistic Multi-Item Vietnamese Tạp Hóa Table Synthesis Pipeline (#494).

Modes:
  --mode pilot          Generate a single pilot table image (v1 / v2 / v3) for visual QA & prompt tuning.
  --mode plan           Generate a balanced 100-SKU scene plan (45 scenes x 5-6 SKUs).
  --mode batch          Run cost-optimized batch generation (Gemini Batch API or resumable concurrent runner).
  --mode augment-phone  Create 2x mid-range Android phone-camera variants per scene at $0 extra API cost.
  --mode auto-label     Run V2 ONNX detector (D2_v2) + embedder (E7_v2) QA, constrained assignment & YOLO labels.
  --mode report         Render 4 visual charts + metrics JSON for ml/reports/.

SECURITY: Reads GEMINI_API_KEY strictly from environment (sourced from /tmp/taphoa_banana_api.env).
Never prints, logs, or persists the API key.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import fcntl
import io
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import cv2
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import yaml
from matplotlib import patches
from PIL import Image, ImageDraw, ImageFont, ImageOps
from scipy.optimize import linear_sum_assignment

# ---------------------------------------------------------------------------
# Constants & Paths
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from ml.autoresearch.synth_constants import LETTERBOX_FILL_RGB

CATALOG_PATH = REPO_ROOT / "ml" / "data" / "catalog_100_vn_skus.json"
REF_ROOT = Path("/home/dat/.cache/taphoa-ml/references_100_v2")
CACHE_ROOT = Path("/home/dat/.cache/taphoa-ml/banana_gemini_v3")
TMP_MODEL_DIR = Path("/tmp/taphoa_banana_models")

CHARTS_DIR = REPO_ROOT / "ml" / "reports" / "charts" / "banana_synth"
STATS_PATH = REPO_ROOT / "ml" / "reports" / "metrics" / "banana_synth_stats.json"

DEFAULT_MODEL = "gemini-3.1-flash-image"  # Nano Banana 2

STANDARD_PRICING = {
    DEFAULT_MODEL: {
        "input": 0.50,
        "output_text_and_thinking": 3.00,
        "output_image": 60.00,
    },
}
PRICING_SOURCE = "https://aistudio.google.com/docs/pricing#gemini-3.1-flash-image"
HISTORICAL_BATCH_PRICING_SOURCE = (
    "https://ai.google.dev/gemini-api/docs/pricing?frmapp=yes#gemini-3.1-flash-image"
)
HISTORICAL_BATCH_MULTIPLIER = 0.5
IMAGE_TOKENS_1K = 1120
BATCH_DISPLAY_PREFIX = "taphoa-banana-v3-"
BATCH_API_MODE = "batch_api_50pct_discount"
FAILED_BATCH_STATES = {"JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED"}
FINISHED_BATCH_STATES = {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"}
BATCH_STATES = FINISHED_BATCH_STATES | FAILED_BATCH_STATES | {
    "JOB_STATE_UNSPECIFIED", "JOB_STATE_QUEUED", "JOB_STATE_PENDING", "JOB_STATE_RUNNING",
    "JOB_STATE_CANCELLING", "JOB_STATE_PAUSED", "JOB_STATE_UPDATING",
}
GEMINI_ERROR_STATUSES = {
    "ABORTED", "ALREADY_EXISTS", "CANCELLED", "DATA_LOSS", "DEADLINE_EXCEEDED",
    "FAILED_PRECONDITION", "INTERNAL", "INVALID_ARGUMENT", "NOT_FOUND",
    "OUT_OF_RANGE", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
    "UNAVAILABLE", "UNIMPLEMENTED", "UNKNOWN",
}
TOKEN_MODALITIES = {"TEXT", "IMAGE", "AUDIO", "VIDEO", "DOCUMENT", "MODALITY_UNSPECIFIED"}

PILOT_SKUS = [
    "coca-cola-can-320ml",
    "red-bull-can-250ml",
    "hao-hao-tom-chua-cay-75g",
    "orion-chocopie-6-cai",
    "chinsu-nuoc-mam-ca-hoi-500ml",
    "doublemint-gum-5-thanh",
]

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

CAMERA_ANGLES = [45, 55, 65, 75]


# ---------------------------------------------------------------------------
# Catalog & Reference Helpers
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


def _load_font(size: int = 16) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def build_reference_collage(
    sku_ids: list[str],
    catalog_map: dict[str, dict[str, Any]],
    ref_by_sku: dict[str, list[dict[str, Any]]],
    out_path: Path,
) -> dict[str, Any]:
    """Merge multi-angle references for 5-6 SKUs into ONE compact labeled 1024x684 JPEG collage."""
    cols = 3
    rows = 2
    tile_w, tile_h = 340, 340
    header_h = 34
    canvas = Image.new("RGB", (cols * tile_w, rows * tile_h), (245, 245, 245))
    draw = ImageDraw.Draw(canvas)
    font_hdr = _load_font(15)
    font_sub = _load_font(13)

    collage_meta: list[dict[str, Any]] = []

    for idx, sid in enumerate(sku_ids[:6]):
        r_idx, c_idx = divmod(idx, cols)
        x0, y0 = c_idx * tile_w, r_idx * tile_h

        sku = catalog_map[sid]
        refs = ref_by_sku.get(sid, [])
        real_refs = [r for r in refs if r.get("source") != "procedural_fallback"]

        # Header bar
        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + header_h], fill=(28, 32, 40))
        short_label = f"[{idx + 1}] {sku['name_en'][:32]}"
        draw.text((x0 + 8, y0 + 8), short_label, fill=(255, 255, 255), font=font_hdr)

        # Tile border
        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + tile_h - 1], outline=(180, 185, 195), width=2)

        body_y0 = y0 + header_h + 4
        body_h = tile_h - header_h - 8
        body_w = tile_w - 8

        if real_refs:
            # Place up to 2 distinct real reference views side-by-side in the tile
            chosen = real_refs[:2]
            sub_w = body_w // len(chosen)
            for j, r in enumerate(chosen):
                raw_p = REF_ROOT / r["raw_path"]
                cut_p = REF_ROOT / r["cutout_path"]
                img_p = raw_p if raw_p.exists() else cut_p
                try:
                    with Image.open(img_p) as ref:
                        im = ref.convert("RGBA")
                except (EOFError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
                    logging.getLogger(__name__).warning(
                        "Skipping unreadable reference view %d for %s (%s)", j + 1, sid, type(exc).__name__
                    )
                    continue
                bg = Image.new("RGBA", im.size, (250, 250, 250, 255))
                bg.alpha_composite(im)
                rgb = bg.convert("RGB")
                rgb.thumbnail((sub_w - 8, body_h - 8), Image.Resampling.LANCZOS)
                px = x0 + 4 + j * sub_w + (sub_w - rgb.width) // 2
                py = body_y0 + (body_h - rgb.height) // 2
                canvas.paste(rgb, (px, py))
            collage_meta.append({"index": idx + 1, "sku_id": sid, "has_real_ref": True, "num_views": len(chosen)})
        else:
            # Procedural fallback SKU: do NOT show synthetic placeholder box (which causes ugly cartoon look);
            # instead show a clean authentic product specification card so Gemini renders real VN retail packaging.
            draw.rectangle([x0 + 12, body_y0 + 12, x0 + tile_w - 12, y0 + tile_h - 12], fill=(235, 240, 248), outline=(140, 160, 190))
            lines = [
                "AUTHENTIC VN RETAIL ITEM",
                f"Brand: {sku['brand']}",
                f"VI: {sku['name_vi'][:34]}",
                f"VI: {sku['name_vi'][34:68]}" if len(sku["name_vi"]) > 34 else "",
                f"Type: {sku['packaging']}",
                "(Render real Vietnamese",
                "store packaging accurately)",
            ]
            ty = body_y0 + 36
            for ln in lines:
                if ln:
                    draw.text((x0 + 22, ty), ln, fill=(35, 45, 65), font=font_sub)
                    ty += 28
            collage_meta.append({"index": idx + 1, "sku_id": sid, "has_real_ref": False, "num_views": 0})

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=88, optimize=True)
    return {"collage_path": str(out_path), "items": collage_meta}


# ---------------------------------------------------------------------------
# Prompt Builder (with Iterative Pilot Versions v1 -> v2 -> v3)
# ---------------------------------------------------------------------------

def build_table_prompt(
    sku_ids: list[str],
    catalog_map: dict[str, dict[str, Any]],
    collage_items: list[dict[str, Any]],
    bg: dict[str, str],
    angle_deg: int,
    lighting: dict[str, str],
    occlusion: dict[str, str],
    prompt_version: str = "v3",
) -> str:
    """Build photorealistic Vietnamese tạp hóa multi-item table prompt."""
    # Assign diverse natural orientations to each item
    orientations = [
        "standing upright, angled slightly toward the camera",
        "lying flat on its back/side, rotated ~25 degrees",
        "standing upright, turned 30 degrees to the side",
        "lying flat at a slight diagonal angle",
        "standing upright slightly behind another item",
        "lying flat near the front edge, angled casually",
    ]
    item_lines = []
    for idx, (sid, meta) in enumerate(zip(sku_ids, collage_items)):
        sku = catalog_map[sid]
        scale_hint = PACKAGING_SCALE_HINTS.get(sku["packaging"], "standard retail size")
        orient = orientations[idx % len(orientations)]
        ref_note = (
            f"matching reference tile [{idx + 1}] faithfully"
            if meta["has_real_ref"]
            else f"authentic real Vietnamese grocery store packaging for '{sku['name_vi']}' (ignore the text card in tile [{idx + 1}], render the genuine real-world Vietnamese product)"
        )
        item_lines.append(
            f"  {idx + 1}. {sku['name_en']} ({sku['name_vi']}) — {scale_hint}; {orient}; {ref_note}."
        )
    items_block = "\n".join(item_lines)

    if prompt_version == "v1":
        # Deliberately simpler initial baseline prompt for pilot v1 comparison
        return (
            f"Generate a realistic photo of {len(sku_ids)} Vietnamese grocery items placed on {bg['prompt']}. "
            f"Use the reference sheet image to match the packaging of each item:\n"
            f"{items_block}\n"
            f"Shot from a {angle_deg}-degree top-down angle with a smartphone camera. "
            f"Lighting: {lighting['prompt']}. {occlusion['prompt']}."
        )

    if prompt_version == "v2":
        # v2: Stronger anti-CGI smartphone realism + explicit relative physical scale + VN product authority over noisy refs
        return (
            f"Candid handheld smartphone photo taken by a Vietnamese neighborhood grocery (quán tạp hóa) cashier "
            f"looking down at {angle_deg} degrees onto {bg['prompt']} (a full-size shop counter, NOT a small metal tray).\n\n"
            f"EXACTLY these {len(sku_ids)} authentic Vietnamese domestic-market grocery items are casually placed together on the counter:\n"
            f"{items_block}\n\n"
            f"CRITICAL REALISM & ACCURACY RULES:\n"
            f"- VIETNAMESE PACKAGING AUTHORITY: Use the attached reference sheet ONLY as a helpful visual hint when a tile matches the exact Vietnamese product. "
            f"If a reference tile shows a wrong variant or foreign/mismatched product (e.g., tall European Red Bull instead of Vietnam's short stubby gold 250ml Bò Húc can, "
            f"or red chili sauce instead of brown fish sauce), IGNORE that mismatched tile and render the authentic Vietnamese domestic supermarket/tạp hóa packaging!\n"
            f"- TRUE PHYSICAL SCALE: Respect real-world proportions strictly (e.g., gum pack ~7cm is tiny next to a 11.5cm can, "
            f"which is smaller than a 15cm noodle pouch or 22cm bottle).\n"
            f"- REAL MID-RANGE ANDROID SMARTPHONE CAMERA: Natural handheld exposure, subtle sensor grain, slight lens softness at edges, "
            f"authentic imperfect white balance, realistic plastic wrapper crinkles and specular highlights. "
            f"NOT a 3D render, NOT studio product photography, NOT overly sharp or glossy AI aesthetic.\n"
            f"- LIGHTING & ENVIRONMENT: {lighting['prompt']}.\n"
            f"- PLACEMENT & OCCLUSION: {occlusion['prompt']}. Include varied orientations (some standing upright, some lying flat, slightly rotated).\n"
            f"- PACKAGING FIDELITY: Keep Vietnamese brand logos, colors, and Vietnamese diacritics crisp and accurate; no gibberish text or extra invented items."
        )

    # v3 (Final tuned prompt): Adds stricter item-count discipline, anti-duplication, realistic contact shadows,
    # Vietnamese domestic packaging authority, and cashier POV framing for clean YOLO detection + SigLIP2 recognition.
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
# Gemini Client & Generation Helpers
# ---------------------------------------------------------------------------

def get_gemini_client():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Run `source /tmp/taphoa_banana_api.env` first."
        )
    # This CLI reports its own sanitized Gemini diagnostics.
    for namespace in ("google_genai", "google.genai", "httpx", "httpx2", "httpcore", "httpcore2", "urllib3"):
        logger = logging.getLogger(namespace)
        logger.propagate = False
        logger.handlers = [logging.NullHandler()]
    from google import genai

    return _gemini_call("initialize client", genai.Client, vertexai=False, api_key=api_key)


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


def _gemini_call(operation: str, call: Any, /, **kwargs: Any) -> Any:
    try:
        return call(**kwargs)
    except Exception as exc:  # noqa: BLE001 - Do not let SDK or transport exception text escape.
        diagnostic = _safe_gemini_error(exc)
    raise RuntimeError(f"Gemini {operation} failed ({diagnostic})")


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
        counts = Counter()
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


def generate_single_scene(
    client: Any,
    model: str,
    collage_path: Path,
    prompt: str,
    out_img_path: Path,
    aspect_ratio: str = "4:3",
    image_size: str = "1K",
    max_retries: int = 4,
) -> dict[str, Any]:
    """Generate one table image with exponential backoff and exact token usage logging."""
    from google.genai import types

    collage_bytes = collage_path.read_bytes()
    t0 = time.time()
    last_err: str | None = None
    prior_responses = []
    response_meta: dict[str, Any] = {}

    for attempt in range(1, max_retries + 1):
        try:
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
            images = _response_images(resp)
            response_meta = {"usage": extract_usage(resp), "images_returned": len(images)}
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
                "elapsed_s": round(time.time() - t0, 2),
                "attempts": attempt,
                **response_meta,
                "prior_responses": prior_responses,
                "output_path": str(out_img_path),
            }
        except Exception as exc:  # noqa: BLE001 - Retry SDK and transport failures with sanitized diagnostics.
            last_err = "No image bytes returned in response" if response_meta and not images else _safe_gemini_error(exc)
            sleep_s = min(30.0, (2.0 ** attempt) + random.uniform(0.2, 1.0))
            if attempt < max_retries:
                if response_meta:
                    prior_responses.append(response_meta)
                    response_meta = {}
                time.sleep(sleep_s)

    return {
        "ok": False,
        "model": model,
        "elapsed_s": round(time.time() - t0, 2),
        "attempts": max_retries,
        "error": last_err,
        "usage": {},
        **response_meta,
        "prior_responses": prior_responses,
    }


# ---------------------------------------------------------------------------
# Mode: pilot
# ---------------------------------------------------------------------------

def run_pilot(args: argparse.Namespace) -> None:
    catalog_map, _ = load_catalog()
    ref_by_sku = load_ref_index()

    pilot_dir = CACHE_ROOT / "pilot"
    pilot_dir.mkdir(parents=True, exist_ok=True)

    collage_path = pilot_dir / "pilot_collage_6sku.jpg"
    collage_info = build_reference_collage(PILOT_SKUS, catalog_map, ref_by_sku, collage_path)

    version = args.pilot_version
    # Vary slight table/angle details across pilot v1/v2/v3 or keep same table for apples-to-apples comparison
    bg = TABLE_BACKGROUNDS[0]  # stainless_inox for clean apples-to-apples pilot comparison
    lighting = LIGHTING_STYLES[0]  # cool_fluorescent
    occlusion = OCCLUSION_STYLES[0]  # light_overlap
    angle_deg = 55

    prompt = build_table_prompt(
        sku_ids=PILOT_SKUS,
        catalog_map=catalog_map,
        collage_items=collage_info["items"],
        bg=bg,
        angle_deg=angle_deg,
        lighting=lighting,
        occlusion=occlusion,
        prompt_version=version,
    )

    out_img = pilot_dir / f"pilot_{version}.jpg"
    client = get_gemini_client()
    res = generate_single_scene(
        client=client,
        model=args.model,
        collage_path=collage_path,
        prompt=prompt,
        out_img_path=out_img,
    )
    record = {
        "pilot_version": version,
        "skus": PILOT_SKUS,
        "background": bg["id"],
        "angle_deg": angle_deg,
        "lighting": lighting["id"],
        "occlusion": occlusion["id"],
        "prompt": prompt,
        "collage_path": str(collage_path),
        **res,
    }
    (pilot_dir / f"pilot_{version}.json").write_text(json.dumps(record, indent=2, ensure_ascii=False))
    with (pilot_dir / "pilot_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(json.dumps({k: v for k, v in record.items() if k != "prompt"}, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Mode: plan
# ---------------------------------------------------------------------------

def run_plan(args: argparse.Namespace) -> None:
    rng = random.Random(args.seed)
    _, skus = load_catalog()
    ref_by_sku = load_ref_index()

    num_scenes = args.num_scenes
    # Categorize SKUs: weak/procedural (real_count == 0) get 3x target; others get 2-3x
    weak_ids = []
    strong_ids = []
    for s in skus:
        refs = ref_by_sku.get(s["id"], [])
        real_n = sum(1 for r in refs if r.get("source") != "procedural_fallback")
        if real_n == 0:
            weak_ids.append(s["id"])
        else:
            strong_ids.append(s["id"])

    # Build a balanced placement pool:
    # - Every weak SKU appears 3 times (32 * 3 = 96)
    # - Every strong SKU appears 2 times (68 * 2 = 136) -> 232 base placements
    # - Add 1 extra placement for hard lookalike SKUs to reach ~255 placements (45 scenes x ~5.67 SKUs)
    pool: list[str] = []
    for sid in weak_ids:
        pool.extend([sid, sid, sid])
    for sid in strong_ids:
        pool.extend([sid, sid])

    # Extra slots for lookalike groups with >=2 SKUs
    la_groups = Counter(s.get("lookalike_group", "") for s in skus if s.get("lookalike_group"))
    lookalike_strong = [s["id"] for s in skus if s["id"] in strong_ids and la_groups[s.get("lookalike_group", "")] >= 2]
    rng.shuffle(lookalike_strong)
    target_total = num_scenes * 5 + min(num_scenes, 25)  # e.g. 45*5 + 25 = 250 -> ~5.56 SKUs/scene
    extra_needed = max(0, target_total - len(pool))
    for i in range(extra_needed):
        pool.append(lookalike_strong[i % len(lookalike_strong)])

    rng.shuffle(pool)

    # Pack into num_scenes buckets of 5-6 distinct SKUs per scene (no duplicate SKU in same scene!)
    scenes_skus: list[list[str]] = [[] for _ in range(num_scenes)]
    scene_caps = [6 if i < (len(pool) - num_scenes * 5) else 5 for i in range(num_scenes)]

    unplaced: list[str] = []
    for sid in pool:
        placed = False
        # Pick scene with fewest items that doesn't already contain sid and is under cap
        order = sorted(range(num_scenes), key=lambda i: (len(scenes_skus[i]) >= scene_caps[i], len(scenes_skus[i])))
        for i in order:
            if len(scenes_skus[i]) < scene_caps[i] and sid not in scenes_skus[i]:
                scenes_skus[i].append(sid)
                placed = True
                break
        if not placed:
            unplaced.append(sid)

    # If any leftover, allow up to 6 in any scene without duplicate
    for sid in unplaced:
        for i in range(num_scenes):
            if len(scenes_skus[i]) < 6 and sid not in scenes_skus[i]:
                scenes_skus[i].append(sid)
                break

    # Build scene plan with balanced backgrounds, angles, lighting, occlusion
    plan_scenes: list[dict[str, Any]] = []
    for i, s_skus in enumerate(scenes_skus):
        bg = TABLE_BACKGROUNDS[i % len(TABLE_BACKGROUNDS)]
        angle = CAMERA_ANGLES[i % len(CAMERA_ANGLES)]
        light = LIGHTING_STYLES[(i // len(TABLE_BACKGROUNDS)) % len(LIGHTING_STYLES)]
        occl = OCCLUSION_STYLES[i % len(OCCLUSION_STYLES)]
        plan_scenes.append({
            "scene_id": f"banana_{i + 1:03d}",
            "skus": s_skus,
            "background": bg["id"],
            "angle_deg": angle,
            "lighting": light["id"],
            "occlusion": occl["id"],
            "prompt_version": "v3",
        })

    # Verify 100% SKU coverage
    counts = Counter(sid for sc in plan_scenes for sid in sc["skus"])
    missing = [s["id"] for s in skus if counts[s["id"]] == 0]
    assert not missing, f"Missing SKUs in plan: {missing}"

    plan = {
        "schema_version": "1.0.0",
        "seed": args.seed,
        "num_scenes": len(plan_scenes),
        "total_placements": sum(len(sc["skus"]) for sc in plan_scenes),
        "unique_skus_covered": len(counts),
        "min_coverage_per_sku": min(counts.values()),
        "max_coverage_per_sku": max(counts.values()),
        "weak_skus_count": len(weak_ids),
        "weak_skus_min_coverage": min(counts[sid] for sid in weak_ids),
        "scenes": plan_scenes,
    }

    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    plan_path = CACHE_ROOT / "scene_plan.json"
    plan_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
    print(json.dumps({k: v for k, v in plan.items() if k != "scenes"}, indent=2))


# ---------------------------------------------------------------------------
# Mode: batch
# ---------------------------------------------------------------------------

def run_batch(args: argparse.Namespace) -> None:
    plan_path = CACHE_ROOT / "scene_plan.json"
    if not plan_path.exists():
        raise FileNotFoundError(f"Run --mode plan first! Missing {plan_path}")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    collages_dir = CACHE_ROOT / "collages"
    raw_dir = CACHE_ROOT / "raw"
    by_key = {}
    for sc in plan["scenes"]:
        sid = sc["scene_id"]
        if not re.fullmatch(r"banana_\d+", sid) or sid in by_key:
            raise ValueError(f"Invalid or duplicate scene ID in plan: {sid!r}")
        by_key[sid] = {
            "scene": sc,
            "collage_path": collages_dir / f"{sid}_collage.jpg",
            "out_img": raw_dir / f"{sid}.jpg",
            "out_meta": raw_dir / f"{sid}.json",
        }

    # Serialize lookup and creation across processes sharing this cache.
    with (CACHE_ROOT / ".batch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another batch operation is using this cache") from exc

        if args.recover_batch_job:
            name = _gemini_resource_name(args.recover_batch_job, "batches")
            result = args.batch_result_jsonl
            if result is None:
                client = get_gemini_client()
                job = _gemini_call("get batch job", client.batches.get, name=name)
                if not _matches_batch(job, args.model):
                    raise ValueError(f"{name} is not a {BATCH_DISPLAY_PREFIX} job for {args.model}")
                result = _download_batch_results(client, job, name)
            _ingest_batch_results(result, name, args.model, by_key, args.force)
            return

        pending = [item for item in by_key.values() if args.force or not _completed_scene(item)]
        skipped = len(by_key) - len(pending)
        if args.limit > 0:
            pending = pending[:args.limit]
        print(f"Batch status: {skipped} already cached, {len(pending)} pending (model={args.model})")
        if not pending:
            return

        client = get_gemini_client()
        jobs = _gemini_call("list batch jobs", lambda: list(client.batches.list()))
        existing = [
            f"{_gemini_resource_name(job.name, 'batches')} ({_batch_state(job)})"
            for job in jobs
            if _matches_batch(job, args.model) and _batch_state(job) not in FAILED_BATCH_STATES
        ]
        if existing:
            raise RuntimeError(
                f"Existing matching batch jobs: {', '.join(existing)}. "
                "Use --mode batch --recover-batch-job batches/JOB_ID."
            )

        catalog_map, _ = load_catalog()
        ref_by_sku = load_ref_index()
        bg_map = {b["id"]: b for b in TABLE_BACKGROUNDS}
        light_map = {l["id"]: l for l in LIGHTING_STYLES}
        occl_map = {o["id"]: o for o in OCCLUSION_STYLES}
        for item in pending:
            sc = item["scene"]
            collage_info = build_reference_collage(sc["skus"], catalog_map, ref_by_sku, item["collage_path"])
            item["prompt"] = build_table_prompt(
                sku_ids=sc["skus"],
                catalog_map=catalog_map,
                collage_items=collage_info["items"],
                bg=bg_map[sc["background"]],
                angle_deg=sc["angle_deg"],
                lighting=light_map[sc["lighting"]],
                occlusion=occl_map[sc["occlusion"]],
                prompt_version=sc.get("prompt_version", "v3"),
            )

        raw_dir.mkdir(parents=True, exist_ok=True)
        if args.use_batch_api:
            _run_gemini_batch_api(client, args.model, pending)
        else:
            _run_concurrent_batch(client, args.model, pending, max_workers=args.workers)


def _completed_scene(item: dict[str, Any]) -> bool:
    return (
        item["out_img"].is_file()
        and item["out_meta"].is_file()
        and bool(json.loads(item["out_meta"].read_text(encoding="utf-8")).get("ok"))
    )


def _model_id(model: str) -> str:
    return model.removeprefix("models/")


def _gemini_resource_name(name: Any, collection: str) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if (
        not isinstance(name, str)
        or not re.fullmatch(rf"{collection}/[A-Za-z0-9_-]+", name)
        or (api_key and api_key in name)
    ):
        raise ValueError(f"Invalid Gemini {collection} resource name")
    return name


def _batch_state(job: Any) -> str:
    state = _field(job, "state")
    state = getattr(state, "value", state)
    return state if isinstance(state, str) and state in BATCH_STATES else "JOB_STATE_UNSPECIFIED"


def _matches_batch(job: Any, model: str) -> bool:
    job_model = _field(job, "model")
    display_name = _field(job, "display_name", "displayName") or ""
    return (display_name == BATCH_DISPLAY_PREFIX.rstrip("-") or display_name.startswith(BATCH_DISPLAY_PREFIX)) and (
        not job_model or _model_id(job_model) == _model_id(model)
    )


def _download_batch_results(client: Any, job: Any, job_name: str) -> Path | io.BytesIO:
    state = _batch_state(job)
    if state not in FINISHED_BATCH_STATES:
        raise RuntimeError(f"Batch job {job_name} is {state}; retry recovery when results are available.")
    dest_file = _gemini_resource_name(_field(_field(job, "dest"), "file_name", "fileName"), "files")
    result_path = CACHE_ROOT / f"batch_result_{job_name.rsplit('/', 1)[-1]}.jsonl"
    if result_path.is_file():
        return result_path
    print(f"Downloading batch results for {job_name}...")
    # Result JSONL can contain free-form provider errors. Persist only parsed images and metadata.
    return io.BytesIO(_gemini_call("download batch results", client.files.download, file=dest_file))


def _atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp_path = Path(f.name)
        try:
            f.write(data)
            f.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _run_gemini_batch_api(
    client: Any,
    model: str,
    pending: list[dict[str, Any]],
) -> None:
    """Submit once and save the resulting image and usage for each request."""
    from google.genai import types

    jsonl_path = CACHE_ROOT / f"batch_requests_{int(time.time())}.jsonl"
    by_key: dict[str, dict[str, Any]] = {}

    with jsonl_path.open("w", encoding="utf-8") as f:
        for item in pending:
            sid = item["scene"]["scene_id"]
            by_key[sid] = item
            b64_img = base64.b64encode(item["collage_path"].read_bytes()).decode("ascii")
            req_obj = {
                "key": sid,
                "request": {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}},
                                {"text": item["prompt"]},
                            ],
                        }
                    ],
                    "generation_config": {
                        "response_modalities": ["IMAGE"],
                        "image_config": {
                            "aspect_ratio": "4:3",
                            "image_size": "1K",
                        },
                    },
                },
            }
            f.write(json.dumps(req_obj) + "\n")

    print(f"Uploading batch JSONL ({jsonl_path.stat().st_size / 1e6:.2f} MB, {len(pending)} requests)...")
    uploaded = _gemini_call(
        "upload batch requests", client.files.upload,
        file=str(jsonl_path),
        config=types.UploadFileConfig(display_name=jsonl_path.name, mime_type="jsonl"),
    )
    print(f"Uploaded batch requests. Creating batch job on {model}...")
    batch_job = _gemini_call(
        "create batch job", client.batches.create,
        model=model,
        src=_gemini_resource_name(uploaded.name, "files"),
        config={"display_name": f"{BATCH_DISPLAY_PREFIX}{int(time.time())}"},
    )
    job_name = _gemini_resource_name(batch_job.name, "batches")
    print(f"Batch job created: {job_name} (state={_batch_state(batch_job)})")

    # Poll until completion (up to 12 minutes; if still pending/running too long, report job name)
    t0 = time.time()
    while True:
        job = _gemini_call("get batch job", client.batches.get, name=job_name)
        state = _batch_state(job)
        elapsed = int(time.time() - t0)
        print(f"  [{elapsed}s] Batch state: {state}", flush=True)
        if state in FINISHED_BATCH_STATES | FAILED_BATCH_STATES:
            break
        if elapsed > 720:
            raise TimeoutError(f"Batch job {job_name} did not finish within 12m (state={state})")
        time.sleep(15)

    if state in FAILED_BATCH_STATES:
        diagnostic = _safe_gemini_error(_field(job, "error"))
        raise RuntimeError(f"Batch job {job_name} ended with state={state} ({diagnostic})")

    result = _download_batch_results(client, job, job_name)
    _ingest_batch_results(result, job_name, model, by_key, force=True)
    jsonl_path.unlink(missing_ok=True)


def _ingest_batch_results(
    result: Path | io.BytesIO,
    job_name: str,
    model: str,
    by_key: dict[str, dict[str, Any]],
    force: bool,
) -> None:
    saved = skipped = failed = 0
    with (result.open("rb") if isinstance(result, Path) else result) as results:
        offsets = {}
        while line := results.readline():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except (UnicodeError, ValueError):
                raise ValueError("Invalid batch result JSONL") from None
            if not isinstance(obj, dict):
                raise TypeError("Invalid batch result row")
            sid = obj.get("key")
            if not isinstance(sid, str) or sid not in by_key or sid in offsets:
                raise ValueError("Unexpected or repeated scene key in batch result")
            response_model = _field(obj.get("response"), "model_version", "modelVersion")
            if response_model and (not isinstance(response_model, str) or _model_id(response_model) != _model_id(model)):
                raise ValueError(f"Batch result for {sid} uses a different model than requested")
            offsets[sid] = results.tell() - len(line)
        if not offsets:
            raise ValueError("No batch result rows")

        for sid, offset in offsets.items():
            item = by_key[sid]
            completed = _completed_scene(item)
            if completed and not force:
                skipped += 1
                continue
            results.seek(offset)
            obj = json.loads(results.readline())
            resp = obj.get("response")
            meta = {
                **item["scene"],
                "ok": False,
                "api_mode": BATCH_API_MODE,
                "batch_job_name": job_name,
                "model": model,
                "usage": {},
                "images_returned": 0,
            }
            item["out_meta"].parent.mkdir(parents=True, exist_ok=True)
            error = None
            try:
                meta["usage"] = extract_usage(resp)
                images = _response_images(resp)
                meta["images_returned"] = len(images)
                row_error = obj.get("error") or obj.get("status")
                if row_error:
                    error = f"Gemini batch row failed ({_safe_gemini_error(row_error)})"
                elif not images:
                    error = "No image in batch response"
                else:
                    im = Image.open(io.BytesIO(_decode_image(images[0]))).convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=92, optimize=True)
                    _atomic_write(item["out_img"], buf.getvalue())
                    meta.update(ok=True, width=im.width, height=im.height,
                                collage_path=str(item["collage_path"]), output_path=str(item["out_img"]))
                    saved += 1
            except (AttributeError, OSError, TypeError, ValueError) as exc:
                error = f"Could not process batch response ({_safe_gemini_error(exc)})"
            if error:
                failed += 1
                print(f"{sid}: {error}", file=sys.stderr)
                if completed:
                    continue
                meta["error"] = error
            _atomic_write(item["out_meta"], json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8"))
    print(f"Batch job {job_name}: {saved} saved, {skipped} cached, {failed} failed, "
          f"{len(by_key) - len(offsets)} planned scenes without result rows.")


def _run_concurrent_batch(
    client: Any,
    model: str,
    pending: list[dict[str, Any]],
    max_workers: int = 3,
) -> None:
    """Resumable concurrent runner with exponential backoff & per-scene checkpointing."""
    ok_count = 0
    total_prompt_tok = 0
    total_cand_tok = 0

    def _worker(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        res = generate_single_scene(
            client=client,
            model=model,
            collage_path=item["collage_path"],
            prompt=item["prompt"],
            out_img_path=item["out_img"],
        )
        meta = {
            **item["scene"],
            "api_mode": "direct_resumable",
            "collage_path": str(item["collage_path"]),
            **res,
        }
        item["out_meta"].write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        return item["scene"]["scene_id"], meta

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_worker, it) for it in pending]
        for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            sid, meta = fut.result()
            u = meta.get("usage", {})
            total_prompt_tok += u.get("prompt_token_count", 0)
            total_cand_tok += u.get("candidates_token_count", 0)
            if meta.get("ok"):
                ok_count += 1
            status = "OK" if meta.get("ok") else f"FAIL({meta.get('error', '')[:60]})"
            print(
                f"  [{idx:02d}/{len(pending):02d}] {sid}: {status} | "
                f"in={u.get('prompt_token_count', 0)} out={u.get('candidates_token_count', 0)} | "
                f"{meta.get('elapsed_s', 0)}s",
                flush=True,
            )

    print(
        f"Concurrent batch done: {ok_count}/{len(pending)} OK | "
        f"prompt_tokens={total_prompt_tok:,} | candidate_tokens={total_cand_tok:,}"
    )


# ---------------------------------------------------------------------------
# Mode: augment-phone ($0 extra API cost)
# ---------------------------------------------------------------------------

def apply_phone_camera_augmentation(img: Image.Image, rng: random.Random, variant_idx: int) -> tuple[Image.Image, dict[str, Any]]:
    """Simulate realistic mid-range Android smartphone camera degradation at $0 API cost."""
    arr = np.array(img, dtype=np.float32)
    h, w, _ = arr.shape
    ops: dict[str, Any] = {"variant": variant_idx}

    # 1. Mild auto-white-balance / color temperature shift
    r_gain = rng.uniform(0.92, 1.09)
    g_gain = rng.uniform(0.96, 1.04)
    b_gain = rng.uniform(0.90, 1.08)
    arr[:, :, 0] *= r_gain
    arr[:, :, 1] *= g_gain
    arr[:, :, 2] *= b_gain
    ops["wb_rgb"] = [round(r_gain, 3), round(g_gain, 3), round(b_gain, 3)]

    # 2. Slight exposure / contrast jitter
    exposure = rng.uniform(0.86, 1.12)
    arr *= exposure
    arr = np.clip(arr, 0, 255)
    ops["exposure"] = round(exposure, 3)

    # 3. Mild handheld directional motion blur (50% chance on variant 1, 70% on variant 2)
    if rng.random() < (0.55 if variant_idx == 1 else 0.75):
        k = rng.choice([3, 5])
        kernel = np.zeros((k, k), dtype=np.float32)
        if rng.random() < 0.5:
            kernel[k // 2, :] = 1.0 / k
        else:
            np.fill_diagonal(kernel, 1.0 / k)
        arr = cv2.filter2D(arr, -1, kernel)
        ops["motion_blur_k"] = k
    else:
        ops["motion_blur_k"] = 0

    # 4. ISO low-light sensor noise
    sigma = rng.uniform(3.5, 9.5) if variant_idx == 1 else rng.uniform(6.0, 13.0)
    noise = np.random.default_rng(rng.randint(0, 2**31 - 1)).normal(0.0, sigma, arr.shape).astype(np.float32)
    arr = np.clip(arr + noise, 0, 255).astype(np.uint8)
    ops["iso_noise_sigma"] = round(sigma, 2)

    # 5. Mild handheld perspective/crop jitter (3-6% edge crop + tiny perspective warp)
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    jitter = rng.uniform(0.015, 0.038)
    dx, dy = w * jitter, h * jitter
    dst = np.float32([
        [rng.uniform(0, dx), rng.uniform(0, dy)],
        [w - rng.uniform(0, dx), rng.uniform(0, dy)],
        [w - rng.uniform(0, dx), h - rng.uniform(0, dy)],
        [rng.uniform(0, dx), h - rng.uniform(0, dy)],
    ])
    M = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(arr, M, (w, h), borderMode=cv2.BORDER_REFLECT_101)
    ops["perspective_jitter"] = round(jitter, 3)

    out_im = Image.fromarray(warped)
    # 6. Realistic phone JPEG compression (q=62..82)
    jpeg_q = rng.randint(64, 82)
    buf = io.BytesIO()
    out_im.save(buf, format="JPEG", quality=jpeg_q)
    buf.seek(0)
    out_im = Image.open(buf).convert("RGB")
    ops["jpeg_quality"] = jpeg_q
    return out_im, ops


def run_augment_phone(args: argparse.Namespace) -> None:
    raw_dir = CACHE_ROOT / "raw"
    aug_dir = CACHE_ROOT / "augmented"
    aug_dir.mkdir(parents=True, exist_ok=True)

    raw_imgs = sorted(raw_dir.glob("banana_*.jpg"))
    if not raw_imgs:
        raise FileNotFoundError(f"No raw Banana images in {raw_dir}. Run --mode batch first.")

    rng = random.Random(args.seed + 101)
    aug_manifest: list[dict[str, Any]] = []
    for p in raw_imgs:
        sid = p.stem
        im = Image.open(p).convert("RGB")
        for v in range(1, args.variants + 1):
            out_p = aug_dir / f"{sid}_phone_v{v}.jpg"
            aug_im, ops = apply_phone_camera_augmentation(im, rng, v)
            aug_im.save(out_p, format="JPEG", quality=ops["jpeg_quality"])
            aug_manifest.append({
                "scene_id": sid,
                "variant": v,
                "source_path": str(p),
                "augmented_path": str(out_p),
                "ops": ops,
            })

    (aug_dir / "augmented_manifest.json").write_text(json.dumps(aug_manifest, indent=2))
    print(f"Phone-camera augmentation complete: {len(raw_imgs)} raw -> {len(aug_manifest)} augmented variants ($0 API cost)")


# ---------------------------------------------------------------------------
# Mode: auto-label (V2 ONNX D2_v2 + E7_v2 QA & Auto-Annotation)
# ---------------------------------------------------------------------------

def _download_v2_models() -> tuple[Path, Path]:
    from huggingface_hub import hf_hub_download

    TMP_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    det_path = Path(
        hf_hub_download(
            repo_id="datamonsterr/taphoa-vn-recognition-models",
            filename="experiments/D2_v2_yolo11s_nc1/D2_v2_yolo11s_nc1.onnx",
            local_dir=str(TMP_MODEL_DIR),
        )
    )
    emb_path = Path(
        hf_hub_download(
            repo_id="datamonsterr/taphoa-vn-recognition-models",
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


def _detect_yolo_onnx(sess: Any, img_rgb: np.ndarray, conf_thresh: float = 0.25, iou_thresh: float = 0.45) -> list[dict[str, Any]]:
    in_name = sess.get_inputs()[0].name
    in_shape = sess.get_inputs()[0].shape
    imgsz = int(in_shape[2]) if isinstance(in_shape[2], int) else 640

    lb, r, (dw, dh) = _letterbox(img_rgb, imgsz)
    inp = lb.astype(np.float32) / 255.0
    inp = np.transpose(inp, (2, 0, 1))[None, ...]

    out = sess.run(None, {in_name: inp})[0]
    # YOLO11 ONNX output shape: [1, 5, N] (cx, cy, w, h, conf) for nc=1, or [1, N, 5/6]
    if out.ndim == 3 and out.shape[1] < out.shape[2]:
        preds = out[0].T  # [N, C]
    else:
        preds = out[0]

    h, w = img_rgb.shape[:2]
    boxes = []
    scores = []
    for row in preds:
        if preds.shape[1] == 5:
            cx, cy, bw, bh, conf = row[:5]
        elif preds.shape[1] == 6:
            # Already NMS'd [x1, y1, x2, y2, conf, cls]
            x1, y1, x2, y2, conf = row[:5]
            if conf < conf_thresh:
                continue
            x1 = float(np.clip((x1 - dw) / r, 0, w))
            y1 = float(np.clip((y1 - dh) / r, 0, h))
            x2 = float(np.clip((x2 - dw) / r, 0, w))
            y2 = float(np.clip((y2 - dh) / r, 0, h))
            boxes.append([x1, y1, x2, y2])
            scores.append(float(conf))
            continue
        else:
            cx, cy, bw, bh = row[:4]
            conf = float(np.max(row[4:]))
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
        return []
    boxes_np = np.array(boxes, dtype=np.float32)
    scores_np = np.array(scores, dtype=np.float32)
    keep = _nms_xyxy(boxes_np, scores_np, iou_thresh=iou_thresh) if preds.shape[1] != 6 else list(range(len(boxes)))
    return [{"bbox": [round(float(v), 1) for v in boxes_np[i]], "conf": round(float(scores_np[i]), 4)} for i in keep]


def _embed_siglip_onnx(sess: Any, crops_rgb: list[Image.Image]) -> np.ndarray:
    """Embed PIL RGB crops with SigLIP2 ONNX (standard [-1, 1] 224x224 normalization, L2-normalized)."""
    if not crops_rgb:
        return np.zeros((0, 768), dtype=np.float32)
    in_name = sess.get_inputs()[0].name
    in_shape = sess.get_inputs()[0].shape
    sz = int(in_shape[2]) if isinstance(in_shape[2], int) else 224

    batch = []
    for im in crops_rgb:
        sq = ImageOps.pad(im.convert("RGB"), (sz, sz), color=LETTERBOX_FILL_RGB, method=Image.Resampling.BICUBIC)
        arr = (np.array(sq, dtype=np.float32) / 255.0 - 0.5) / 0.5
        batch.append(np.transpose(arr, (2, 0, 1)))
    inp = np.stack(batch, axis=0).astype(np.float32)
    # Run in mini-batches of 16 to avoid memory spikes
    outs = []
    for i in range(0, len(inp), 16):
        o = sess.run(None, {in_name: inp[i : i + 16]})[0]
        outs.append(o)
    embs = np.concatenate(outs, axis=0).astype(np.float32)
    norms = np.linalg.norm(embs, axis=1, keepdims=True) + 1e-12
    return embs / norms


def run_auto_label(args: argparse.Namespace) -> None:
    import onnxruntime as ort

    _, skus = load_catalog()
    ref_by_sku = load_ref_index()
    sku_ids_ordered = [s["id"] for s in skus]
    sku_to_idx = {sid: i for i, sid in enumerate(sku_ids_ordered)}

    det_path, emb_path = _download_v2_models()
    so = ort.SessionOptions()
    so.intra_op_num_threads = 4
    det_sess = ort.InferenceSession(str(det_path), so, providers=["CPUExecutionProvider"])
    emb_sess = ort.InferenceSession(str(emb_path), so, providers=["CPUExecutionProvider"])

    print(f"Loaded D2_v2 ({det_path.name}) & E7_v2 ({emb_path.name})")

    # 1. Build 100-SKU reference gallery prototypes from references_100_v2
    gallery_vecs = []
    for sid in sku_ids_ordered:
        refs = ref_by_sku.get(sid, [])
        imgs = []
        for r in refs[:4]:
            p = REF_ROOT / r["cutout_path"]
            if not p.exists():
                p = REF_ROOT / r["raw_path"]
            if p.exists():
                im = Image.open(p).convert("RGBA")
                bg = Image.new("RGBA", im.size, (*LETTERBOX_FILL_RGB, 255))
                bg.alpha_composite(im)
                imgs.append(bg.convert("RGB"))
        embs = _embed_siglip_onnx(emb_sess, imgs)
        proto = embs.mean(axis=0)
        proto = proto / (np.linalg.norm(proto) + 1e-12)
        gallery_vecs.append(proto)
    gallery_mat = np.stack(gallery_vecs, axis=0)  # [100, D]
    print(f"Built 100-SKU reference gallery: {gallery_mat.shape}")

    # 2. Run detector + embedder on every raw Banana scene
    raw_dir = CACHE_ROOT / "raw"
    labels_dir = CACHE_ROOT / "labels"
    crops_dir = CACHE_ROOT / "crops"
    labels_dir.mkdir(parents=True, exist_ok=True)
    crops_dir.mkdir(parents=True, exist_ok=True)

    meta_files = sorted(raw_dir.glob("banana_*.json"))
    manifest_rows: list[dict[str, Any]] = []

    total_prompted = 0
    total_detected = 0
    total_matched_constrained = 0
    unconstrained_top1_in_scene = 0
    unconstrained_exact_match = 0
    unconstrained_top3_in_scene = 0
    all_constrained_sims: list[float] = []
    all_unconstrained_margins: list[float] = []
    per_bg_recovery: dict[str, list[float]] = defaultdict(list)

    for mf in meta_files:
        meta = json.loads(mf.read_text(encoding="utf-8"))
        if not meta.get("ok"):
            continue
        sid = meta["scene_id"]
        img_p = raw_dir / f"{sid}.jpg"
        if not img_p.exists():
            continue

        im_pil = Image.open(img_p).convert("RGB")
        im_np = np.array(im_pil)
        w, h = im_pil.size
        scene_skus: list[str] = meta["skus"]
        total_prompted += len(scene_skus)

        dets = _detect_yolo_onnx(det_sess, im_np, conf_thresh=args.conf_thresh, iou_thresh=0.45)
        # Keep top-K detections if detector finds extra background clutter (max len(scene_skus) + 2)
        dets = sorted(dets, key=lambda d: d["conf"], reverse=True)[: len(scene_skus) + 2]
        total_detected += len(dets)

        crops = []
        for d in dets:
            x1, y1, x2, y2 = d["bbox"]
            pad_x, pad_y = (x2 - x1) * 0.04, (y2 - y1) * 0.04
            cx1, cy1 = max(0, int(x1 - pad_x)), max(0, int(y1 - pad_y))
            cx2, cy2 = min(w, int(x2 + pad_x)), min(h, int(y2 + pad_y))
            crops.append(im_pil.crop((cx1, cy1, cx2, cy2)))

        crop_embs = _embed_siglip_onnx(emb_sess, crops)  # [M, D]
        sims_100 = crop_embs @ gallery_mat.T if len(crops) > 0 else np.zeros((0, 100), dtype=np.float32)

        # Constrained Hungarian assignment against the known scene_skus
        scene_sku_indices = [sku_to_idx[s] for s in scene_skus]
        assigned_map: dict[int, tuple[str, float]] = {}
        if len(crops) > 0:
            sub_sims = sims_100[:, scene_sku_indices]  # [M, K]
            row_ind, col_ind = linear_sum_assignment(-sub_sims)
            for r_i, c_i in zip(row_ind, col_ind):
                sim_val = float(sub_sims[r_i, c_i])
                assigned_map[int(r_i)] = (scene_skus[int(c_i)], sim_val)
                all_constrained_sims.append(sim_val)
                total_matched_constrained += 1

        # Save YOLO labels (nc=1 class 0) and A1 crops for assigned detections
        yolo_lines = []
        det_records = []
        for i, d in enumerate(dets):
            x1, y1, x2, y2 = d["bbox"]
            cx = ((x1 + x2) / 2.0) / w
            cy = ((y1 + y2) / 2.0) / h
            bw = (x2 - x1) / w
            bh = (y2 - y1) / h

            # Unconstrained 100-SKU prediction
            row_sim = sims_100[i]
            top_order = np.argsort(row_sim)[::-1]
            top1_sku = sku_ids_ordered[int(top_order[0])]
            top1_sim = float(row_sim[top_order[0]])
            top2_sim = float(row_sim[top_order[1]])
            margin = top1_sim - top2_sim
            top3_skus = [sku_ids_ordered[int(k)] for k in top_order[:3]]

            all_unconstrained_margins.append(margin)
            if top1_sku in scene_skus:
                unconstrained_top1_in_scene += 1
            if any(s in scene_skus for s in top3_skus):
                unconstrained_top3_in_scene += 1

            assigned_sku, assigned_sim = assigned_map.get(i, (None, 0.0))
            if assigned_sku is not None and top1_sku == assigned_sku:
                unconstrained_exact_match += 1

            crop_out_str = None
            if assigned_sku is not None:
                yolo_lines.append(f"0 {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}")
                sku_crop_dir = crops_dir / assigned_sku
                sku_crop_dir.mkdir(parents=True, exist_ok=True)
                crop_out = sku_crop_dir / f"{sid}_{i:02d}.jpg"
                crops[i].save(crop_out, format="JPEG", quality=92)
                crop_out_str = str(crop_out)

            det_records.append({
                "det_idx": i,
                "bbox": d["bbox"],
                "det_conf": d["conf"],
                "assigned_sku": assigned_sku,
                "assigned_sim": round(assigned_sim, 4),
                "unconstrained_top1": top1_sku,
                "unconstrained_top1_sim": round(top1_sim, 4),
                "unconstrained_margin": round(margin, 4),
                "unconstrained_in_scene": top1_sku in scene_skus,
                "crop_path": crop_out_str,
            })

        (labels_dir / f"{sid}.txt").write_text("\n".join(yolo_lines) + ("\n" if yolo_lines else ""))
        rec_rate = min(1.0, len(assigned_map) / max(1, len(scene_skus)))
        per_bg_recovery[meta["background"]].append(rec_rate)

        manifest_rows.append({
            "scene_id": sid,
            "image_path": str(img_p),
            "label_path": str(labels_dir / f"{sid}.txt"),
            "background": meta["background"],
            "angle_deg": meta["angle_deg"],
            "lighting": meta["lighting"],
            "occlusion": meta["occlusion"],
            "prompted_skus": scene_skus,
            "num_prompted": len(scene_skus),
            "num_detected": len(dets),
            "num_assigned": len(assigned_map),
            "recovery_rate": round(rec_rate, 4),
            "detections": det_records,
        })

    manifest_path = CACHE_ROOT / "manifest.jsonl"
    with manifest_path.open("w", encoding="utf-8") as f:
        for row in manifest_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    qa_summary = {
        "scenes_evaluated": len(manifest_rows),
        "total_prompted_items": total_prompted,
        "total_detected_boxes": total_detected,
        "total_assigned_crops": total_matched_constrained,
        "item_recovery_rate": round(total_matched_constrained / max(1, total_prompted), 4),
        "unconstrained_top1_in_scene_rate": round(unconstrained_top1_in_scene / max(1, total_detected), 4),
        "unconstrained_top3_in_scene_rate": round(unconstrained_top3_in_scene / max(1, total_detected), 4),
        "unconstrained_exact_match_vs_constrained": round(unconstrained_exact_match / max(1, total_matched_constrained), 4),
        "mean_constrained_cosine_sim": round(float(np.mean(all_constrained_sims)) if all_constrained_sims else 0.0, 4),
        "mean_unconstrained_cosine_margin": round(float(np.mean(all_unconstrained_margins)) if all_unconstrained_margins else 0.0, 4),
        "per_background_recovery": {k: round(float(np.mean(v)), 4) for k, v in per_bg_recovery.items()},
    }
    (CACHE_ROOT / "qa_summary.json").write_text(json.dumps(qa_summary, indent=2))
    print("Auto-label & QA Summary:")
    print(json.dumps(qa_summary, indent=2))


# ---------------------------------------------------------------------------
# Mode: report (Charts + Metrics JSON)
# ---------------------------------------------------------------------------

def _render_pilot_chart(out_path: Path) -> dict[str, Any]:
    pilot_dir = CACHE_ROOT / "pilot"
    versions = ["v1", "v2", "v3"]
    metas = {}
    imgs = {}
    for v in versions:
        mp = pilot_dir / f"pilot_{v}.json"
        ip = pilot_dir / f"pilot_{v}.jpg"
        if mp.exists():
            metas[v] = json.loads(mp.read_text())
        if ip.exists():
            imgs[v] = Image.open(ip).convert("RGB")

    fig, axes = plt.subplots(1, 4, figsize=(20, 5.4), dpi=160)
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "Phase 1: Single-Prompt Pilot Progression (1 Composite Collage -> v1 -> v2 -> v3 Tuned Prompt)",
        color="white",
        fontsize=14,
        fontweight="bold",
        y=0.98,
    )

    collage_p = pilot_dir / "pilot_collage_6sku.jpg"
    panels = [
        ("Input: 1 Composite Collage\n(6 SKUs)", Image.open(collage_p).convert("RGB") if collage_p.exists() else None, "One JPEG containing product references"),
    ]
    subtitles = {
        "v1": "Baseline prompt\n(general smartphone spec)",
        "v2": "v2: Physical scale + anti-CGI\nAndroid optics + VN cues",
        "v3": "v3 (Production): Strict count,\ncontact shadows & cashier POV",
    }
    for v in versions:
        m = metas.get(v, {})
        u = m.get("usage", {})
        counts = (f"input {u['prompt_token_count']:,} | candidate {u['candidates_token_count']:,} tokens"
                  if u else "Usage unavailable")
        cap = f"{subtitles[v]}\n{counts}"
        panels.append((f"Pilot {v.upper()} Output", imgs.get(v), cap))

    for ax, (title, im, caption) in zip(axes, panels):
        ax.set_facecolor("#1e293b")
        if im is not None:
            ax.imshow(im)
        ax.set_title(title, color="#f8fafc", fontsize=11, fontweight="bold", pad=8)
        ax.set_xlabel(caption, color="#cbd5e1", fontsize=9, labelpad=6)
        ax.set_xticks([])
        ax.set_yticks([])
        for sp in ax.spines.values():
            sp.set_edgecolor("#334155")

    plt.tight_layout(rect=[0, 0.02, 1, 0.93])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)
    return metas


def _render_pipeline_showcase_chart(manifest: list[dict[str, Any]], out_path: Path) -> None:
    if not manifest:
        return
    # Pick 3 diverse high-recovery scenes
    ranked = sorted(manifest, key=lambda r: (r["recovery_rate"], r["num_assigned"]), reverse=True)
    chosen = []
    seen_bgs = set()
    for r in ranked:
        if r["background"] not in seen_bgs:
            chosen.append(r)
            seen_bgs.add(r["background"])
        if len(chosen) == 3:
            break
    if len(chosen) < 3:
        chosen = ranked[:3]

    fig, axes = plt.subplots(len(chosen), 3, figsize=(18, 4.8 * len(chosen)), dpi=160)
    if len(chosen) == 1:
        axes = [axes]
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "End-to-End Nano Banana Pipeline: 1 Collage Input -> 45°-75° Table Synthesis -> D2_v2 + E7_v2 Auto-Labels",
        color="white",
        fontsize=14,
        fontweight="bold",
        y=0.99,
    )

    for row_idx, rec in enumerate(chosen):
        sid = rec["scene_id"]
        collage_p = CACHE_ROOT / "collages" / f"{sid}_collage.jpg"
        raw_p = Path(rec["image_path"])

        im_col = Image.open(collage_p).convert("RGB")
        im_raw = Image.open(raw_p).convert("RGB")

        ax0, ax1, ax2 = axes[row_idx]
        ax0.imshow(im_col)
        ax0.set_title(f"{sid}: Composite Reference Collage ({rec['num_prompted']} SKUs)", color="#f8fafc", fontsize=10, fontweight="bold")

        ax1.imshow(im_raw)
        ax1.set_title(
            f"Nano Banana Output ({rec['background']}, {rec['angle_deg']}°, {rec['lighting']})",
            color="#f8fafc",
            fontsize=10,
            fontweight="bold",
        )

        ax2.imshow(im_raw)
        for d in rec["detections"]:
            x1, y1, x2, y2 = d["bbox"]
            assigned = d.get("assigned_sku")
            color = "#22c55e" if d.get("unconstrained_in_scene") else "#f59e0b"
            rect = patches.Rectangle((x1, y1), x2 - x1, y2 - y1, linewidth=2.2, edgecolor=color, facecolor="none")
            ax2.add_patch(rect)
            lbl = (assigned or d["unconstrained_top1"])[:18] + f" ({d['assigned_sim']:.2f})"
            ax2.text(
                x1 + 3,
                max(14, y1 - 4),
                lbl,
                color="white",
                fontsize=7.5,
                fontweight="bold",
                bbox={"facecolor": color, "alpha": 0.82, "pad": 1.5, "edgecolor": "none"},
            )
        ax2.set_title(
            f"V2 ONNX QA: {rec['num_assigned']}/{rec['num_prompted']} assigned (green=unconstrained in-scene)",
            color="#f8fafc",
            fontsize=10,
            fontweight="bold",
        )
        for ax in (ax0, ax1, ax2):
            ax.set_xticks([])
            ax.set_yticks([])

    plt.tight_layout(rect=[0, 0.01, 1, 0.96])
    fig.savefig(out_path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)


def _render_backgrounds_angles_chart(manifest: list[dict[str, Any]], out_path: Path) -> None:
    exemplars = {
        "stainless_inox": "banana_001",
        "plastic_blue_red": "banana_002",
        "worn_wood": "banana_003",
        "ceramic_tile": "banana_004",
        "glass_showcase": "banana_005",
        "cardboard_woven": "banana_012",
    }
    by_scene = {row["scene_id"]: row for row in manifest}
    fig, axes = plt.subplots(2, 3, figsize=(18, 11.5), dpi=160)
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "Vietnamese Tạp Hóa Table Backgrounds and Requested 45°–75° Handheld Angles",
        color="white",
        fontsize=15,
        fontweight="bold",
        y=0.97,
    )

    for ax, bg in zip(axes.flat, TABLE_BACKGROUNDS):
        bid = bg["id"]
        rec = by_scene.get(exemplars[bid])
        ax.set_facecolor("#1e293b")
        if rec and rec["background"] == bid:
            im = Image.open(rec["image_path"]).convert("RGB")
            ax.imshow(im)
            ax.set_title(
                f"{bg['label']}\n{rec['scene_id']} | {rec['angle_deg']}° | {rec['lighting']}\n"
                f"{rec['num_detected']} candidates, {rec['num_prompted']} prompted, {rec['num_assigned']} assigned",
                color="#f8fafc",
                fontsize=10,
                fontweight="bold",
                pad=6,
            )
        else:
            ax.set_title(f"{bg['label']} (exemplar unavailable)", color="#94a3b8")
        ax.set_xticks([])
        ax.set_yticks([])

    fig.subplots_adjust(top=0.86, bottom=0.04, hspace=0.42, wspace=0.14)
    fig.savefig(out_path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)


def _render_cost_and_coverage_eda(stats: dict[str, Any], out_path: Path) -> None:
    fig, axes = plt.subplots(2, 2, figsize=(16, 10.5), dpi=160)
    fig.patch.set_facecolor("#0f172a")
    fig.suptitle(
        "Gemini Token Cost, SKU Coverage and V2 ONNX QA Proxies",
        color="white",
        fontsize=14,
        fontweight="bold",
        y=0.98,
    )

    # Panel 1: standard-equivalent cost and cost using the historical Batch rate
    ax = axes[0, 0]
    ax.set_facecolor("#1e293b")
    cost = stats["cost_analysis"]
    comparisons = {
        "Standard\nequivalent": cost["standard_equivalent_cost_per_sku_placement_usd"],
        "Historical Batch\nrate assumption": cost["est_cost_per_sku_placement_usd"],
        "Including phone\nvariants": cost["est_cost_per_sku_placement_with_augmentation_usd"],
    }
    methods = [label for label, value in comparisons.items() if value is not None]
    vals = [comparisons[label] * 100 for label in methods]
    bars = ax.bar(methods, vals, color=["#3b82f6", "#8b5cf6", "#10b981"], width=0.58)
    for b, v in zip(bars, vals):
        ax.annotate(f"{v:.2f}¢", (b.get_x() + b.get_width() / 2, v),
                    xytext=(0, 3), textcoords="offset points", ha="center", color="white", fontsize=9.5)
    ax.margins(y=0.15)
    ax.set_ylabel("Estimated cost per prompted SKU placement (US cents)", color="#e2e8f0", fontsize=9)
    ax.set_title("Generation Cost Spread Across SKU Placements", color="white", fontsize=11, fontweight="bold")
    probe = stats["prompt_image_comparison"]
    if probe:
        image_tokens = probe["image_tokens"]
        ax.set_xlabel(
            f"Same pilot prompt: {image_tokens['collage']:,} image tokens for the collage, "
            f"{image_tokens['individual_first_views']:,} for 6 views, "
            f"{image_tokens['individual_two_views']:,} for 12 views",
            color="#e2e8f0", fontsize=8.5,
        )
    ax.tick_params(colors="#cbd5e1", labelsize=8.5)
    ax.grid(axis="y", alpha=0.2, color="#94a3b8")

    # Panel 2: SKU Coverage Histogram across all 100 VN SKUs
    ax = axes[0, 1]
    ax.set_facecolor("#1e293b")
    cov = stats["coverage"]["per_sku_counts"]
    cnt_dist = Counter(cov.values())
    xs = sorted(cnt_dist.keys())
    ys = [cnt_dist[x] for x in xs]
    bars = ax.bar([f"{x}x" for x in xs], ys, color="#38bdf8", width=0.55)
    for b, y in zip(bars, ys):
        ax.text(b.get_x() + b.get_width() / 2, y + 1.0, f"{y} SKUs", ha="center", va="bottom", color="white", fontweight="bold", fontsize=9.5)
    ax.set_ylabel(f"Number of SKUs (out of {len(cov)})", color="#e2e8f0", fontsize=10)
    ax.set_title(
        f"SKU Coverage ({stats['coverage']['unique_skus_covered']}/{len(cov)} covered, "
        f"{stats['coverage']['weak_skus_count']} weak SKUs ≥ {stats['coverage']['weak_skus_min_coverage']}×)",
        color="white",
        fontsize=11,
        fontweight="bold",
    )
    ax.tick_params(colors="#cbd5e1", labelsize=9.5)
    ax.grid(axis="y", alpha=0.2, color="#94a3b8")

    # Panel 3: Per-Background Item Recovery Rate (D2_v2 + Hungarian Assignment)
    ax = axes[1, 0]
    ax.set_facecolor("#1e293b")
    bg_rec = stats["qa"].get("per_background_recovery", {})
    bg_names = [b["label"] for b in TABLE_BACKGROUNDS if b["id"] in bg_rec]
    bg_vals = [bg_rec[b["id"]] * 100 for b in TABLE_BACKGROUNDS if b["id"] in bg_rec]
    bars = ax.barh(bg_names, bg_vals, color="#22c55e", height=0.58)
    for b, v in zip(bars, bg_vals):
        ax.text(v + 1.0, b.get_y() + b.get_height() / 2, f"{v:.1f}%", va="center", color="white", fontweight="bold", fontsize=9.5)
    ax.set_xlim(0, 112)
    ax.set_xlabel("Assigned share of prompted items (%)", color="#e2e8f0", fontsize=10)
    ax.set_title("ONNX Assignment Coverage by Vietnamese Table Surface", color="white", fontsize=11, fontweight="bold")
    ax.tick_params(colors="#cbd5e1", labelsize=9)
    ax.grid(axis="x", alpha=0.2, color="#94a3b8")

    # Panel 4: Live V2 ONNX QA Metrics Summary
    ax = axes[1, 1]
    ax.set_facecolor("#1e293b")
    qa = stats["qa"]
    metric_labels = {
        "item_recovery_rate": "Assigned /\nPrompted Items",
        "unconstrained_top1_in_scene_rate": "Unconstrained\nTop-1 In-Scene",
        "unconstrained_top3_in_scene_rate": "Unconstrained\nTop-3 In-Scene",
        "unconstrained_exact_match_vs_constrained": "Top-1 / Assigned\nSKU Agreement",
    }
    metric_names = [label for key, label in metric_labels.items() if key in qa]
    metric_vals = [qa[key] * 100 for key in metric_labels if key in qa]
    bars = ax.bar(metric_names, metric_vals, color=["#22c55e", "#3b82f6", "#06b6d4", "#a855f7", "#f59e0b"], width=0.58)
    for b, v in zip(bars, metric_vals):
        ax.text(b.get_x() + b.get_width() / 2, v + 1.5, f"{v:.1f}%", ha="center", va="bottom", color="white", fontweight="bold", fontsize=9.5)
    ax.set_ylim(0, 112)
    ax.set_ylabel("Proxy rate (%)", color="#e2e8f0", fontsize=10)
    ax.set_title("V2 ONNX QA Proxies Based on Prompted SKUs", color="white", fontsize=11, fontweight="bold")
    if qa.get("scenes_evaluated"):
        ax.set_xlabel(
            f"Candidate count matched prompt count in "
            f"{qa['scenes_with_candidate_count_equal_to_prompt_count']}/{qa['scenes_evaluated']} scenes",
            color="#e2e8f0", fontsize=8.5,
        )
    ax.tick_params(colors="#cbd5e1", labelsize=8.5)
    ax.grid(axis="y", alpha=0.2, color="#94a3b8")

    plt.tight_layout(rect=[0, 0.01, 1, 0.94])
    fig.savefig(out_path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)


def _response_cost(response: dict[str, Any], model: str, legacy_pilot: bool) -> tuple[float, int, bool] | None:
    rates = STANDARD_PRICING.get(model)
    usage = response.get("usage") or {}
    if not rates or not {"prompt_token_count", "candidates_token_count", "total_token_count"} <= usage.keys():
        return None
    prompt = usage["prompt_token_count"]
    candidates = usage["candidates_token_count"]
    thoughts = usage.get("thoughts_token_count", 0)
    if usage["total_token_count"] != prompt + candidates + thoughts:
        return None

    details = usage.get("candidates_tokens_details") or {}
    estimated_image_tokens = legacy_pilot and not details
    if details:
        if details.keys() - {"TEXT", "IMAGE"}:
            return None
        images = details.get("IMAGE", 0)
        if response.get("images_returned", 0) and not images:
            return None
    elif estimated_image_tokens:
        images = IMAGE_TOKENS_1K
    elif not candidates or response.get("images_returned") == 0:
        images = 0
    else:
        return None
    text = details.get("TEXT", 0)
    residual = candidates - images - text
    if residual < 0:
        return None
    standard = (
        prompt * rates["input"]
        + (candidates - images + thoughts) * rates["output_text_and_thinking"]
        + images * rates["output_image"]
    ) / 1_000_000
    return standard, residual, estimated_image_tokens


def _summarize_responses(records: list[dict[str, Any]]) -> dict[str, Any]:
    counts: Counter = Counter()
    prompt_modalities: Counter = Counter()
    candidate_modalities: Counter = Counter()
    standard = estimated = 0.0
    for record in records:
        model = _model_id(record.get("model") or "")
        batch = record.get("api_mode") == BATCH_API_MODE
        for response in [*record.get("prior_responses", []), record]:
            counts["response_records"] += 1
            usage = response.get("usage") or {}
            counts["usage_metadata_records"] += bool(usage)
            for field, label in (("prompt", "prompt"), ("candidates", "candidate"),
                                 ("thoughts", "thoughts"), ("total", "total")):
                counts[f"{label}_tokens"] += usage.get(f"{field}_token_count", 0)
            counts["thoughts_count_available_records"] += "thoughts_token_count" in usage
            counts["images_returned"] += response.get("images_returned", 0)
            counts["image_count_records"] += "images_returned" in response
            prompt_modalities.update(usage.get("prompt_tokens_details") or {})
            candidate_modalities.update(usage.get("candidates_tokens_details") or {})
            legacy_pilot = bool(response.get("pilot_version") and response.get("ok")
                                and "images_returned" not in response)
            cost = _response_cost(response, model, legacy_pilot)
            if cost is None:
                counts["unpriced_response_records"] += 1
                continue
            equivalent, residual, image_estimate = cost
            counts["candidate_residual_tokens_priced_as_text_or_thinking"] += residual
            counts["legacy_pilot_records_using_1k_image_token_estimate"] += image_estimate
            counts["estimated_legacy_pilot_image_tokens"] += IMAGE_TOKENS_1K if image_estimate else 0
            standard += equivalent
            estimated += equivalent * (HISTORICAL_BATCH_MULTIPLIER if batch else 1.0)

    return {
        **dict(counts),
        "prompt_tokens": counts["prompt_tokens"],
        "candidate_tokens": counts["candidate_tokens"],
        "thoughts_tokens": counts["thoughts_tokens"],
        "total_tokens": counts["total_tokens"],
        "prompt_tokens_details": dict(prompt_modalities),
        "candidates_tokens_details": dict(candidate_modalities),
        "unpriced_response_records": counts["unpriced_response_records"],
        "priced_standard_equivalent_subtotal_usd": round(standard, 9),
        "priced_estimated_subtotal_usd": round(estimated, 9),
        "standard_equivalent_cost_usd": None if counts["unpriced_response_records"] else round(standard, 9),
        "est_cost_usd": None if counts["unpriced_response_records"] else round(estimated, 9),
    }


def _prompt_image_comparison() -> dict[str, Any] | None:
    path = CACHE_ROOT / "pilot" / "input_token_comparison.json"
    if not path.is_file():
        return None
    totals = json.loads(path.read_text(encoding="utf-8"))
    text = totals["text"]
    image_tokens = {
        layout: totals[layout] - text
        for layout in ("collage", "individual_first_views", "individual_two_views")
    }
    return {
        "source": "pilot/input_token_comparison.json",
        "method": "Gemini count_tokens with the same pilot v3 text for each reference layout",
        "input_tokens": totals,
        "image_tokens": image_tokens,
        "image_tokens_saved_with_collage": {
            layout: count - image_tokens["collage"]
            for layout, count in image_tokens.items() if layout != "collage"
        },
    }


def run_report(args: argparse.Namespace) -> None:
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    STATS_PATH.parent.mkdir(parents=True, exist_ok=True)

    # 1. Pilot chart & pilot stats
    pilot_metas = _render_pilot_chart(CHARTS_DIR / "pilot_prompt_tuning.png")
    pilot_log = CACHE_ROOT / "pilot" / "pilot_log.jsonl"
    pilot_runs = (
        [json.loads(line) for line in pilot_log.read_text().splitlines() if line.strip()]
        if pilot_log.is_file() else list(pilot_metas.values())
    )

    # 2. Load raw batch metadata, manifest, augmented manifest, QA summary
    raw_dir = CACHE_ROOT / "raw"
    raw_metas = [json.loads(p.read_text()) for p in sorted(raw_dir.glob("banana_*.json"))]
    ok_metas = [m for m in raw_metas if m.get("ok")]

    manifest_path = CACHE_ROOT / "manifest.jsonl"
    manifest = ([json.loads(ln) for ln in manifest_path.read_text().splitlines() if ln.strip()]
                if manifest_path.is_file() else [])
    qa_path = CACHE_ROOT / "qa_summary.json"
    qa_summary = json.loads(qa_path.read_text()) if qa_path.is_file() else {}
    qa_summary.update(
        interpretation="ONNX assignment coverage uses prompted SKU counts. Hungarian assignment is constrained "
                       "to prompted SKU identities. Agreement compares model outputs. Manual visual QA measures correctness.",
        scenes_with_candidate_count_equal_to_prompt_count=sum(
            row["num_detected"] == row["num_prompted"] for row in manifest
        ),
        scenes_at_legacy_candidate_cap=sum(
            row["num_detected"] == row["num_prompted"] + 2 for row in manifest
        ),
    )

    aug_manifest_path = CACHE_ROOT / "augmented" / "augmented_manifest.json"
    aug_manifest = json.loads(aug_manifest_path.read_text()) if aug_manifest_path.exists() else []

    pilot_usage = _summarize_responses(pilot_runs)
    batch_usage = _summarize_responses(raw_metas)
    total_usage = _summarize_responses(pilot_runs + raw_metas)
    api_modes = Counter(m.get("api_mode", "direct_resumable") for m in raw_metas)
    by_model = defaultdict(list)
    for record in pilot_runs + raw_metas:
        by_model[_model_id(record.get("model") or "unknown")].append(record)

    sku_counts = Counter(sid for m in ok_metas for sid in m["skus"])
    total_placements = sum(sku_counts.values())
    placements_by_scene = {m["scene_id"]: len(m["skus"]) for m in ok_metas}
    valid_variants = [v for v in aug_manifest if v["scene_id"] in placements_by_scene]
    augmented_placements = sum(placements_by_scene[v["scene_id"]] for v in valid_variants)
    dataset_scenes = len(ok_metas) + len(valid_variants)
    catalog, _ = load_catalog()
    ref_by_sku = load_ref_index()
    weak_ids = [sid for sid in catalog
                if not any(r.get("source") != "procedural_fallback" for r in ref_by_sku.get(sid, []))]
    coverage = {sid: sku_counts[sid] for sid in sorted(catalog)}
    plan_path = CACHE_ROOT / "scene_plan.json"
    planned = len(json.loads(plan_path.read_text())["scenes"]) if plan_path.is_file() else None

    def per_unit(cost: float | None, units: int) -> float | None:
        return round(cost / units, 9) if cost is not None and units else None

    estimated_batch = batch_usage["est_cost_usd"]
    standard_batch = batch_usage["standard_equivalent_cost_usd"]

    stats = {
        "model": next(iter(by_model)) if len(by_model) == 1 else None,
        "api_modes": dict(api_modes),
        "pricing": {
            "standard_source": PRICING_SOURCE,
            "standard_usd_per_million_tokens_by_model": STANDARD_PRICING,
            "historical_batch_source": HISTORICAL_BATCH_PRICING_SOURCE,
            "historical_batch_usd_per_million_tokens": {"input": 0.25, "output_text_and_thinking": 1.50, "output_image": 30.00},
            "historical_batch_multiplier": HISTORICAL_BATCH_MULTIPLIER,
            "basis": "Public Standard rates and historical 50% Batch rates for gemini-3.1-flash-image. "
                     "The current model listing shows Standard only. Costs are token-based estimates without invoice data. "
                     "Standard-equivalent uses Standard rates for the same recorded usage.",
            "output_allocation": "Reported candidate IMAGE tokens include every image returned. "
                                 "Candidate tokens beyond the modality details use the text/thinking rate. "
                                 "Any separately reported thoughts use that rate too. "
                                 "Legacy successful pilots lack modality details. Each is estimated with 1,120 image "
                                 "tokens for the configured 1K output and its candidate remainder at the text/thinking rate.",
        },
        "cost_by_model": {model: _summarize_responses(rows) for model, rows in sorted(by_model.items())},
        "prompt_image_comparison": _prompt_image_comparison(),
        "pilot": {
            "runs": len(pilot_runs),
            **pilot_usage,
            "by_version": {v: _summarize_responses([m]) for v, m in pilot_metas.items()},
        },
        "batch": {
            "total_scenes_planned": planned,
            "total_scenes_with_metadata": len(raw_metas),
            "total_scenes_succeeded": len(ok_metas),
            "total_scenes_failed": len(raw_metas) - len(ok_metas),
            "total_augmented_variants": len(valid_variants),
            "total_dataset_scenes_with_aug": dataset_scenes,
            "total_sku_placements": total_placements,
            "total_sku_placements_with_aug": total_placements + augmented_placements,
            "avg_skus_per_scene": round(total_placements / len(ok_metas), 2) if ok_metas else None,
            "avg_prompt_tokens_per_metered_response": per_unit(
                batch_usage["prompt_tokens"], batch_usage.get("usage_metadata_records", 0)
            ),
            "avg_candidate_tokens_per_metered_response": per_unit(
                batch_usage["candidate_tokens"], batch_usage.get("usage_metadata_records", 0)
            ),
            **batch_usage,
        },
        "cost_analysis": {
            **total_usage,
            "est_batch_cost_usd": estimated_batch,
            "standard_equivalent_batch_cost_usd": standard_batch,
            "est_total_cost_usd": total_usage["est_cost_usd"],
            "standard_equivalent_total_cost_usd": total_usage["standard_equivalent_cost_usd"],
            "est_cost_per_scene_usd": per_unit(estimated_batch, len(ok_metas)),
            "est_cost_per_sku_placement_usd": per_unit(estimated_batch, total_placements),
            "standard_equivalent_cost_per_sku_placement_usd": per_unit(standard_batch, total_placements),
            "est_cost_per_augmented_scene_usd": per_unit(estimated_batch, dataset_scenes),
            "est_cost_per_sku_placement_with_augmentation_usd": (
                per_unit(estimated_batch, total_placements + augmented_placements) if valid_variants else None
            ),
        },
        "coverage": {
            "unique_skus_covered": sum(count > 0 for count in coverage.values()),
            "min_coverage": min(coverage.values(), default=0),
            "max_coverage": max(coverage.values(), default=0),
            "weak_skus_count": len(weak_ids),
            "weak_skus_min_coverage": min((sku_counts.get(sid, 0) for sid in weak_ids), default=0),
            "per_sku_counts": coverage,
        },
        "qa": qa_summary,
    }

    STATS_PATH.write_text(json.dumps(stats, indent=2, ensure_ascii=False))
    (CACHE_ROOT / "banana_synth_stats.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False))

    # 3. Remaining 3 charts
    _render_pipeline_showcase_chart(manifest, CHARTS_DIR / "banana_collage_to_table_pipeline.png")
    _render_backgrounds_angles_chart(manifest, CHARTS_DIR / "banana_table_backgrounds_and_angles.png")
    _render_cost_and_coverage_eda(stats, CHARTS_DIR / "banana_cost_and_coverage_eda.png")

    print(f"Saved charts to {CHARTS_DIR} and stats to {STATS_PATH}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Nano Banana Multi-Item Tạp Hóa Synthesis Pipeline (#494)")
    parser.add_argument(
        "--mode",
        required=True,
        choices=["pilot", "plan", "batch", "augment-phone", "auto-label", "report"],
    )
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "ml" / "autoresearch" / "synth_config.yaml")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--pilot-version", default="v1", choices=["v1", "v2", "v3"])
    parser.add_argument("--num-scenes", type=int, default=45)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--use-batch-api", action="store_true")
    parser.add_argument("--recover-batch-job", metavar="batches/JOB_ID",
                        help="Recover an existing job in batch mode without submitting a new job")
    parser.add_argument("--batch-result-jsonl", type=Path,
                        help="Read a downloaded result file during recovery, without contacting Gemini")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--variants", type=int, default=2)
    parser.add_argument("--conf-thresh", type=float, default=0.25)
    args = parser.parse_args()
    synthesis_cfg = yaml.safe_load(args.config.read_text(encoding="utf-8")).get("synthesis", {})
    if args.mode in {"pilot", "batch"} and not synthesis_cfg.get("gemini_enabled", False):
        parser.error(f"Gemini image generation is disabled in {args.config}; set synthesis.gemini_enabled: true to opt in")
    if args.recover_batch_job:
        if args.mode != "batch" or not re.fullmatch(r"batches/[A-Za-z0-9_-]+", args.recover_batch_job):
            parser.error("--recover-batch-job requires --mode batch and a batches/JOB_ID resource name")
        if args.limit:
            parser.error("--limit is for new generation; recovery imports all result rows")
    elif args.batch_result_jsonl:
        parser.error("--batch-result-jsonl requires --recover-batch-job")

    if args.mode == "pilot":
        run_pilot(args)
    elif args.mode == "plan":
        run_plan(args)
    elif args.mode == "batch":
        run_batch(args)
    elif args.mode == "augment-phone":
        run_augment_phone(args)
    elif args.mode == "auto-label":
        run_auto_label(args)
    elif args.mode == "report":
        run_report(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
