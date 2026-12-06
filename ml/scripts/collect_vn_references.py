#!/usr/bin/env python3
"""Collect real Vietnamese product reference images and extract cutouts.

Fetches real product photos from public no-key sources (OpenFoodFacts Vietnam,
OpenFoodFacts World, Wikimedia Commons, and optional local --extra-dir folders),
extracts RGBA product cutouts for synthetic compositing, deduplicates using both
exact pixel SHA-256 and perceptual dHash, and falls back to procedural packaging
templates ONLY when zero real photos can be obtained for a SKU.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import math
import random
import re
import struct
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

USER_AGENT = "taphoa-mini-ml-collector/1.0 (https://github.com/datamonsterr/taphoa-mini)"
SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

# Built-in 25-SKU Vietnamese tap hoa fallback catalog used when --catalog is missing.
DEFAULT_VN_CATALOG: list[dict[str, Any]] = [
    {
        "id": "cocacola-can-320ml",
        "name_vi": "Coca-Cola lon 320ml",
        "name_en": "Coca-Cola Can 320ml",
        "brand": "Coca-Cola",
        "category": "beverages",
        "packaging": "can",
        "lookalike_group": "cola_cans",
        "search_queries": ["Coca Cola 320ml", "Coca Cola can", "Coca-Cola Vietnam"],
    },
    {
        "id": "pepsi-can-320ml",
        "name_vi": "Pepsi lon 320ml",
        "name_en": "Pepsi Can 320ml",
        "brand": "Pepsi",
        "category": "beverages",
        "packaging": "can",
        "lookalike_group": "cola_cans",
        "search_queries": ["Pepsi 320ml", "Pepsi can", "Pepsi Vietnam"],
    },
    {
        "id": "redbull-can-250ml",
        "name_vi": "Nước tăng lực Red Bull 250ml",
        "name_en": "Red Bull Energy Drink 250ml",
        "brand": "Red Bull",
        "category": "beverages",
        "packaging": "can",
        "lookalike_group": "energy_drinks",
        "search_queries": ["Red Bull 250ml", "Red Bull Vietnam", "Red Bull can"],
    },
    {
        "id": "number1-bottle-330ml",
        "name_vi": "Nước tăng lực Number 1 330ml",
        "name_en": "Number 1 Energy Drink 330ml",
        "brand": "Tan Hiep Phat",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "energy_drinks",
        "search_queries": ["Number 1 energy drink", "Nuoc tang luc Number 1", "Number 1 330ml"],
    },
    {
        "id": "sting-dau-330ml",
        "name_vi": "Nước tăng lực Sting Dâu 330ml",
        "name_en": "Sting Strawberry 330ml",
        "brand": "Sting",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "energy_drinks",
        "search_queries": ["Sting strawberry", "Sting dau 330ml", "Sting energy drink"],
    },
    {
        "id": "c2-tra-xanh-360ml",
        "name_vi": "Trà xanh C2 vị chanh 360ml",
        "name_en": "C2 Green Tea Lemon 360ml",
        "brand": "URC C2",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "bottled_tea",
        "search_queries": ["C2 green tea", "Tra xanh C2", "C2 lemon tea bottle"],
    },
    {
        "id": "khongdo-tra-xanh-455ml",
        "name_vi": "Trà xanh Không Độ 455ml",
        "name_en": "Zero Degree Green Tea 455ml",
        "brand": "Tan Hiep Phat",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "bottled_tea",
        "search_queries": ["Tra xanh Khong Do", "Zero Degree green tea", "Khong Do 455ml"],
    },
    {
        "id": "lavie-water-500ml",
        "name_vi": "Nước khoáng La Vie 500ml",
        "name_en": "La Vie Mineral Water 500ml",
        "brand": "La Vie",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "bottled_water",
        "search_queries": ["La Vie 500ml", "La Vie mineral water", "Nuoc khoang La Vie"],
    },
    {
        "id": "aquafina-water-500ml",
        "name_vi": "Nước tinh khiết Aquafina 500ml",
        "name_en": "Aquafina Purified Water 500ml",
        "brand": "Aquafina",
        "category": "beverages",
        "packaging": "bottle",
        "lookalike_group": "bottled_water",
        "search_queries": ["Aquafina 500ml", "Aquafina water bottle", "Aquafina Vietnam"],
    },
    {
        "id": "vinamilk-tuoi-180ml",
        "name_vi": "Sữa tươi Vinamilk 100% 180ml",
        "name_en": "Vinamilk Fresh Milk 180ml",
        "brand": "Vinamilk",
        "category": "dairy",
        "packaging": "box",
        "lookalike_group": "milk_cartons",
        "search_queries": ["Vinamilk 180ml", "Vinamilk sua tuoi", "Vinamilk milk carton"],
    },
    {
        "id": "milo-box-180ml",
        "name_vi": "Sữa lúa mạch Milo 180ml",
        "name_en": "Nestle Milo 180ml",
        "brand": "Nestle Milo",
        "category": "dairy",
        "packaging": "box",
        "lookalike_group": "milk_cartons",
        "search_queries": ["Nestle Milo 180ml", "Milo drink box", "Milo Vietnam"],
    },
    {
        "id": "haohao-tom-chua-cay",
        "name_vi": "Mì gói Hảo Hảo Tôm Chua Cay 75g",
        "name_en": "Hao Hao Hot and Sour Shrimp Noodles 75g",
        "brand": "Acecook",
        "category": "instant_noodles",
        "packaging": "pouch",
        "lookalike_group": "instant_noodles",
        "search_queries": ["Hao Hao noodles", "Acecook Hao Hao", "Mi Hao Hao tom chua cay"],
    },
    {
        "id": "omachi-xot-bo-ham",
        "name_vi": "Mì Omachi Xốt Bò Hầm 80g",
        "name_en": "Omachi Beef Stew Instant Noodles 80g",
        "brand": "Masan Omachi",
        "category": "instant_noodles",
        "packaging": "pouch",
        "lookalike_group": "instant_noodles",
        "search_queries": ["Omachi noodles", "Mi Omachi", "Omachi Masan"],
    },
    {
        "id": "chinsu-tuong-ot-250g",
        "name_vi": "Tương ớt Chin-Su 250g",
        "name_en": "Chin-Su Chili Sauce 250g",
        "brand": "Chin-Su",
        "category": "condiments",
        "packaging": "bottle",
        "lookalike_group": "sauces",
        "search_queries": ["Chin-Su chili sauce", "Tuong ot Chin-Su", "Chinsu 250g"],
    },
    {
        "id": "namngu-nuoc-mam-500ml",
        "name_vi": "Nước mắm Nam Ngư 500ml",
        "name_en": "Nam Ngu Fish Sauce 500ml",
        "brand": "Nam Ngu",
        "category": "condiments",
        "packaging": "bottle",
        "lookalike_group": "sauces",
        "search_queries": ["Nam Ngu fish sauce", "Nuoc mam Nam Ngu", "Nam Ngu 500ml"],
    },
    {
        "id": "chocopie-orion-box",
        "name_vi": "Bánh Orion ChocoPie hộp 6 cái",
        "name_en": "Orion ChocoPie Box",
        "brand": "Orion",
        "category": "snacks",
        "packaging": "box",
        "lookalike_group": "snack_boxes",
        "search_queries": ["Orion Choco Pie", "ChocoPie Orion", "Choco Pie box"],
    },
    {
        "id": "oreo-vanilla-119g",
        "name_vi": "Bánh quy Oreo Vani 119g",
        "name_en": "Oreo Vanilla Cookies 119g",
        "brand": "Oreo",
        "category": "snacks",
        "packaging": "pack",
        "lookalike_group": "snack_boxes",
        "search_queries": ["Oreo vanilla cookies", "Oreo original pack", "Oreo 119g"],
    },
    {
        "id": "oishi-snack-tom",
        "name_vi": "Snack Oishi Tôm Cay 42g",
        "name_en": "Oishi Prawn Crackers 42g",
        "brand": "Oishi",
        "category": "snacks",
        "packaging": "pouch",
        "lookalike_group": "snack_pouches",
        "search_queries": ["Oishi prawn crackers", "Snack Oishi", "Oishi crackers"],
    },
    {
        "id": "doublemint-gum-pack",
        "name_vi": "Kẹo cao su Wrigley Doublemint",
        "name_en": "Wrigley Doublemint Gum",
        "brand": "Wrigley",
        "category": "confectionery",
        "packaging": "pack",
        "lookalike_group": "gum_candy",
        "search_queries": ["Wrigley Doublemint gum", "Doublemint chewing gum"],
    },
    {
        "id": "g7-coffee-3in1",
        "name_vi": "Cà phê hòa tan G7 3in1 hộp",
        "name_en": "Trung Nguyen G7 3in1 Coffee",
        "brand": "Trung Nguyen",
        "category": "beverages",
        "packaging": "box",
        "lookalike_group": "instant_coffee",
        "search_queries": ["G7 3in1 coffee", "Trung Nguyen G7", "Ca phe G7"],
    },
    {
        "id": "ps-toothpaste-180g",
        "name_vi": "Kem đánh răng P/S Bảo Vệ 123 180g",
        "name_en": "P/S Toothpaste 180g",
        "brand": "P/S",
        "category": "personal_care",
        "packaging": "tube",
        "lookalike_group": "personal_care",
        "search_queries": ["P/S toothpaste", "Pepsodent toothpaste box", "Kem danh rang PS"],
    },
    {
        "id": "lifebuoy-soap-90g",
        "name_vi": "Xà bông cục Lifebuoy 90g",
        "name_en": "Lifebuoy Bar Soap 90g",
        "brand": "Lifebuoy",
        "category": "personal_care",
        "packaging": "bar",
        "lookalike_group": "personal_care",
        "search_queries": ["Lifebuoy soap", "Lifebuoy total 10 soap", "Xa bong Lifebuoy"],
    },
    {
        "id": "ao-mua-tien-loi",
        "name_vi": "Áo mưa tiện lợi dùng 1 lần",
        "name_en": "Disposable Raincoat Pack",
        "brand": "Tap Hoa",
        "category": "household",
        "packaging": "raincoat_pack",
        "lookalike_group": "misc_counter",
        "search_queries": ["disposable raincoat packet", "poncho raincoat package"],
    },
    {
        "id": "bat-lua-gas-bic",
        "name_vi": "Bật lửa gas dùng 1 lần",
        "name_en": "Disposable Gas Lighter",
        "brand": "BIC",
        "category": "household",
        "packaging": "lighter",
        "lookalike_group": "misc_counter",
        "search_queries": ["BIC lighter", "disposable gas lighter"],
    },
    {
        "id": "bo-bai-tay-52",
        "name_vi": "Bộ bài tây 52 lá",
        "name_en": "Playing Card Deck 52",
        "brand": "Bicycle",
        "category": "household",
        "packaging": "card_box",
        "lookalike_group": "misc_counter",
        "search_queries": ["Bicycle playing cards deck", "playing cards box"],
    },
]

# Brand color palettes for procedural packaging fallback (primary, accent, text)
FALLBACK_PALETTES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "beverages": ((200, 32, 38), (245, 220, 90), (255, 255, 255)),
    "dairy": ((24, 112, 200), (240, 248, 255), (255, 255, 255)),
    "instant_noodles": ((225, 65, 35), (255, 210, 45), (255, 255, 255)),
    "condiments": ((185, 28, 28), (250, 195, 50), (255, 255, 255)),
    "snacks": ((160, 45, 35), (240, 200, 110), (255, 255, 255)),
    "confectionery": ((30, 145, 85), (235, 250, 240), (255, 255, 255)),
    "personal_care": ((25, 130, 190), (220, 45, 55), (255, 255, 255)),
    "household": ((55, 95, 165), (240, 175, 40), (255, 255, 255)),
    "instant_noodles_food": ((225, 65, 35), (255, 210, 45), (255, 255, 255)),
    "snacks_confectionery": ((160, 45, 35), (240, 200, 110), (255, 255, 255)),
    "sauces_condiments": ((185, 28, 28), (250, 195, 50), (255, 255, 255)),
    "household_personal_misc": ((35, 115, 175), (240, 185, 55), (255, 255, 255)),
}

WIKIMEDIA_PRODUCT_CONTEXT_TOKENS = {
    "can",
    "cans",
    "bottle",
    "bottles",
    "pack",
    "packet",
    "box",
    "bag",
    "pouch",
    "sachet",
    "tube",
    "jar",
    "tin",
    "drink",
    "drinks",
    "soda",
    "cola",
    "beer",
    "lager",
    "milk",
    "tea",
    "coffee",
    "water",
    "juice",
    "noodle",
    "noodles",
    "ramen",
    "snack",
    "snacks",
    "chips",
    "crisp",
    "crisps",
    "biscuit",
    "biscuits",
    "cookie",
    "cookies",
    "wafer",
    "cake",
    "candy",
    "candies",
    "lollipop",
    "gum",
    "chewing",
    "chocolate",
    "sauce",
    "ketchup",
    "seasoning",
    "oil",
    "soap",
    "shampoo",
    "toothpaste",
    "detergent",
    "tissue",
    "lighter",
    "battery",
    "batteries",
    "food",
    "product",
    "packaging",
    "beverage",
    "nuoc",
    "bia",
    "sua",
    "tra",
    "banh",
    "keo",
    "tuong",
    "chupa",
    "oreo",
    "pringles",
    "alpenliebe",
    "yakult",
    "colgate",
    "lifebuoy",
    "redbull",
    "heineken",
}

WIKIMEDIA_BAD_TOKENS = (
    "logo",
    "map",
    "flag",
    "icon",
    ".svg",
    "portrait",
    "person",
    "people",
    "building",
    "street",
    "city",
    "river",
    "mountain",
    "landscape",
    "stadium",
    "museum",
    "factory",
    "storefront",
    "supermarket",
    "billboard",
    "poster",
    "advertisement",
    "truck",
    "bus_",
    "train",
    "airplane",
    "church",
    "temple",
    "bridge",
    "flower",
    "animal",
    "sunset",
    "beach",
    "coat_of_arms",
    "emblem",
    "seal",
    "banner",
    "collage",
    "screenshot",
    "diagram",
    "chart",
    "headquarters",
    "festival",
    "parade",
    "concert",
    "signage",
    "shop_sign",
    "neon_sign",
    "statue",
    "monument",
    "cemetery",
    "wedding",
    "funeral",
    "military",
    "soldier",
    "police",
    "hospital",
    "school",
    "university",
)

STOP_TOKENS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "vietnam",
    "vn",
    "can",
    "bottle",
    "box",
    "pack",
    "pouch",
    "sachet",
    "tube",
    "bar",
    "drink",
    "water",
    "milk",
    "tea",
    "coffee",
    "sauce",
    "noodles",
    "instant",
    "snack",
    "original",
    "classic",
    "flavor",
    "nuoc",
    "ngot",
    "tra",
    "xanh",
    "sua",
    "tuoi",
    "banh",
    "keo",
    "goi",
    "lon",
    "chai",
    "hop",
    "vi",
    "mi",
    "tuong",
    "dau",
    "an",
}


def _norm_ascii(text: str) -> str:
    """Normalize text to lowercase ASCII tokens for brand/product matching."""
    import unicodedata

    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _brand_tokens(sku: SkuCatalogEntry) -> list[str]:
    """Extract distinctive brand/product tokens (>=3 chars) for strict matching."""
    tokens: list[str] = []
    for raw in (sku.brand, sku.id.replace("-", " ")):
        for tok in _norm_ascii(raw).split():
            if len(tok) >= 3 and not tok.isdigit() and tok not in STOP_TOKENS and not re.match(r"^\d+(ml|g|kg|l)$", tok):
                if tok not in tokens:
                    tokens.append(tok)
    return tokens


def load_world_filtered_index(world_dir: Path | None) -> list[dict[str, Any]]:
    """Load embedder_crops records from world_vn_filtered/manifest.jsonl."""
    if world_dir is None or not world_dir.exists():
        return []
    manifest_path = world_dir / "manifest.jsonl"
    if not manifest_path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("vn_tier") == "exact_vn_brand" and rec.get("rel_path"):
            img_path = world_dir / rec["rel_path"]
            if img_path.exists():
                rec["_abs_path"] = img_path
                rec["_norm_brand"] = _norm_ascii(str(rec.get("brand", "")))
                rec["_norm_label"] = _norm_ascii(str(rec.get("original_label", "")))
                records.append(rec)
    return records


def match_world_filtered_images(
    sku: SkuCatalogEntry,
    world_records: list[dict[str, Any]],
    limit: int,
) -> list[tuple[Path, str]]:
    """Match verified exact_vn_brand crops from world_vn_filtered to a catalog SKU."""
    if not world_records or limit <= 0:
        return []
    sku_brand = _norm_ascii(sku.brand)
    sku_name = _norm_ascii(f"{sku.name_en} {sku.name_vi} {sku.id.replace('-', ' ')}")
    sku_tokens = set(sku_name.split())
    brand_toks = _brand_tokens(sku)

    # Alias map for common brand spelling differences between catalog_100 and world_vn_filtered
    brand_aliases: dict[str, set[str]] = {
        "coca cola": {"coca cola", "coke"},
        "red bull": {"red bull", "redbull"},
        "nescafe": {"nescafe"},
        "tiger": {"tiger", "tiger beer"},
        "heineken": {"heineken"},
        "head shoulders": {"head shoulders", "head and shoulders"},
        "close up": {"close up", "closeup"},
        "milo": {"milo", "nestle milo"},
        "lays": {"lays", "lay s"},
        "lay s": {"lays", "lay s"},
        "p s": {"p s", "pepsodent"},
        "7up": {"7up", "seven up"},
        "mama": {"mama", "mama noodles"},
    }
    accepted_brands = {sku_brand}
    for k, vals in brand_aliases.items():
        if sku_brand == k or sku_brand in vals:
            accepted_brands.update(vals)

    is_zero = any(t in sku_tokens for t in ("zero", "khong", "black", "light", "diet", "sugarfree"))
    scored: list[tuple[float, Path, str]] = []
    for rec in world_records:
        rb = rec["_norm_brand"]
        if not rb or rb == "sea vietnam":
            continue
        brand_match = (
            rb in accepted_brands
            or (len(sku_brand) >= 4 and (sku_brand in rb or rb in sku_brand))
            or (brand_toks and brand_toks[0] in rb.split())
        )
        if not brand_match:
            continue
        label = rec["_norm_label"]
        label_toks = set(label.split())
        rec_is_zero = any(t in label_toks for t in ("zero", "light", "diet", "sans", "no"))
        score = 2.0
        # Penalize zero-sugar vs regular mismatch
        if is_zero != rec_is_zero:
            score -= 1.2
        elif is_zero and rec_is_zero:
            score += 1.5
        # Reward variant/flavor/packaging token overlap
        overlap = len((sku_tokens - STOP_TOKENS) & (label_toks - STOP_TOKENS))
        score += 0.5 * overlap
        # Prefer SEA/VN country records
        if rec.get("country") in ("vietnam", "thailand", "singapore", "indonesia", "japan", "south-korea"):
            score += 0.6
        # Prefer reasonable portrait/square product aspect ratio
        ar = float(rec.get("aspect_ratio", 1.0))
        if 0.3 <= ar <= 2.2:
            score += 0.3
        if score > 0.5:
            scored.append((score, rec["_abs_path"], f"world_vn_filtered:{rec.get('id', '')}"))

    scored.sort(key=lambda x: (-x[0], str(x[1])))
    return [(p, src) for _, p, src in scored[:limit]]


def load_reuse_refs_index(reuse_dir: Path | None) -> dict[str, list[tuple[Path, str, str]]]:
    """Load clean (non-fallback, non-noisy-wikimedia) images from a prior references dir."""
    if reuse_dir is None or not reuse_dir.exists():
        return {}
    idx_path = reuse_dir / "references_index.json"
    if not idx_path.exists():
        return {}
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    by_norm_sku: dict[str, list[tuple[Path, str, str]]] = {}
    for rec in data.get("references", []):
        src = str(rec.get("source", ""))
        if src in ("procedural_fallback", "wikimedia_commons"):
            continue
        raw_p = reuse_dir / str(rec.get("raw_path", ""))
        if not raw_p.exists():
            continue
        norm_id = re.sub(r"[^a-z0-9]+", "", str(rec.get("sku_id", "")).lower())
        by_norm_sku.setdefault(norm_id, []).append((raw_p, src, str(rec.get("source_url", ""))))
    return by_norm_sku


@dataclass
class ReferenceRecord:
    sku_id: str
    raw_path: str
    cutout_path: str
    source: str
    source_url: str
    width: int
    height: int
    dhash: str
    pixel_sha256: str
    cutout_method: str
    foreground_ratio: float


@dataclass
class SkuCatalogEntry:
    id: str
    name_vi: str
    name_en: str = ""
    brand: str = ""
    category: str = "general"
    packaging: str = "box"
    lookalike_group: str = ""
    search_queries: list[str] = field(default_factory=list)


def load_catalog(catalog_path: Path | None) -> tuple[list[SkuCatalogEntry], str]:
    """Load SKU catalog JSON (supports list or dict wrapper) or return built-in fallback."""
    if catalog_path is None or not catalog_path.exists():
        raw_items = DEFAULT_VN_CATALOG
        origin = "builtin_25_vn_demo"
    else:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            for key in ("skus", "products", "items", "catalog"):
                if isinstance(data.get(key), list):
                    raw_items = data[key]
                    break
            else:
                raise ValueError(f"Unsupported catalog JSON structure in {catalog_path}")
        else:
            raise ValueError(f"Catalog JSON must be a list or object: {catalog_path}")
        origin = str(catalog_path)

    entries: list[SkuCatalogEntry] = []
    for item in raw_items:
        sku_id = str(item.get("id") or item.get("sku_id") or item.get("product_id") or "").strip()
        if not sku_id:
            continue
        name_vi = str(item.get("name_vi") or item.get("name") or sku_id)
        name_en = str(item.get("name_en") or name_vi)
        brand = str(item.get("brand") or "")
        category = str(item.get("category") or "general")
        packaging = str(item.get("packaging") or item.get("packaging_type") or "box")
        lookalike_group = str(item.get("lookalike_group") or category)
        queries = item.get("search_queries") or []
        if isinstance(queries, str):
            queries = [queries]
        if not queries:
            queries = [q for q in [f"{brand} {name_en}".strip(), name_vi, name_en] if q]
        entries.append(
            SkuCatalogEntry(
                id=sku_id,
                name_vi=name_vi,
                name_en=name_en,
                brand=brand,
                category=category,
                packaging=packaging,
                lookalike_group=lookalike_group,
                search_queries=[str(q) for q in queries if str(q).strip()],
            )
        )
    return entries, origin


def exact_pixel_sha256(img: Image.Image) -> str:
    """Match embed_accuracy.rs fingerprint: SHA256(width_le || height_le || raw_rgb)."""
    rgb = img.convert("RGB")
    h = hashlib.sha256()
    h.update(struct.pack("<II", rgb.width, rgb.height))
    h.update(rgb.tobytes())
    return h.hexdigest()


def compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    """Compute 64-bit perceptual difference hash (dHash)."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    arr = np.asarray(gray, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = 0
    for b in diff.flatten():
        bits = (bits << 1) | int(b)
    return bits


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def extract_cutout(img: Image.Image, method: str = "auto") -> tuple[Image.Image, str, float]:
    """Extract an RGBA product cutout from an input image.

    Returns (cropped_rgba_image, method_used, foreground_ratio).
    """
    if method == "none":
        rgba = img.convert("RGBA")
        return rgba, "none", 1.0

    # Preserve existing meaningful alpha channel
    if img.mode in ("RGBA", "LA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        alpha = np.asarray(rgba)[:, :, 3]
        fg_ratio = float(np.mean(alpha > 20))
        if 0.08 < fg_ratio < 0.94:
            return _crop_to_alpha(rgba), "existing_alpha", fg_ratio

    # Try rembg if requested or available in auto mode
    if method in ("rembg", "auto"):
        try:
            import rembg  # type: ignore

            rgba = rembg.remove(img.convert("RGBA"))
            alpha = np.asarray(rgba)[:, :, 3]
            fg_ratio = float(np.mean(alpha > 20))
            if 0.05 < fg_ratio < 0.98:
                return _crop_to_alpha(rgba), "rembg", fg_ratio
        except Exception:
            if method == "rembg":
                raise

    rgb_np = np.asarray(img.convert("RGB"))
    h, w = rgb_np.shape[:2]

    # Sample border pixels to detect uniform / white studio background
    border = np.concatenate(
        [rgb_np[0, :, :], rgb_np[-1, :, :], rgb_np[:, 0, :], rgb_np[:, -1, :]],
        axis=0,
    ).astype(np.float32)
    bg_median = np.median(border, axis=0)
    bg_mad = float(np.median(np.linalg.norm(border - bg_median, axis=1)))
    is_light_or_uniform = bg_mad < 28.0 or float(np.mean(bg_median)) > 220.0

    if method == "floodfill" or (method == "auto" and is_light_or_uniform):
        rgba, fg_ratio = _floodfill_cutout(rgb_np, bg_median)
        if 0.06 < fg_ratio < 0.96:
            return _crop_to_alpha(rgba), "floodfill_alpha", fg_ratio

    # Fallback: OpenCV GrabCut initialized with center foreground box
    if method in ("grabcut", "auto") and min(h, w) >= 48:
        try:
            rgba, fg_ratio = _grabcut_cutout(rgb_np)
            if 0.08 < fg_ratio < 0.96:
                return _crop_to_alpha(rgba), "grabcut", fg_ratio
        except Exception:
            pass

    # Safe fallback: slight rounded corner soft alpha
    rgba = _soft_rect_cutout(rgb_np)
    return rgba, "soft_rect_fallback", 0.95


def _floodfill_cutout(rgb_np: np.ndarray, bg_color: np.ndarray) -> tuple[Image.Image, float]:
    h, w = rgb_np.shape[:2]
    lab = cv2.cvtColor(rgb_np, cv2.COLOR_RGB2LAB).astype(np.float32)
    bg_rgb_u8 = np.clip(bg_color, 0, 255).astype(np.uint8).reshape(1, 1, 3)
    bg_lab = cv2.cvtColor(bg_rgb_u8, cv2.COLOR_RGB2LAB).astype(np.float32).reshape(3)

    dist = np.linalg.norm(lab - bg_lab, axis=2)
    # Candidate background pixels close to border color
    bg_cand = (dist < 22.0).astype(np.uint8)

    # Flood-fill only regions connected to image borders so white labels inside product stay opaque
    flood = np.zeros((h + 2, w + 2), dtype=np.uint8)
    bg_connected = bg_cand.copy()
    for x in range(w):
        if bg_connected[0, x] == 1:
            cv2.floodFill(bg_connected, flood, (x, 0), 2)
        if bg_connected[h - 1, x] == 1:
            cv2.floodFill(bg_connected, flood, (x, h - 1), 2)
    for y in range(h):
        if bg_connected[y, 0] == 1:
            cv2.floodFill(bg_connected, flood, (0, y), 2)
        if bg_connected[y, w - 1] == 1:
            cv2.floodFill(bg_connected, flood, (w - 1, y), 2)

    fg_mask = (bg_connected != 2).astype(np.uint8) * 255
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)
    fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)

    # Keep only significant connected components (>2% of image area)
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(fg_mask, connectivity=8)
    clean_mask = np.zeros_like(fg_mask)
    min_area = max(32, int(0.015 * h * w))
    for lbl in range(1, num_labels):
        if stats[lbl, cv2.CC_STAT_AREA] >= min_area:
            clean_mask[labels == lbl] = 255

    alpha = cv2.GaussianBlur(clean_mask, (3, 3), 0)
    rgba_np = np.dstack([rgb_np, alpha])
    fg_ratio = float(np.mean(alpha > 20))
    return Image.fromarray(rgba_np, mode="RGBA"), fg_ratio


def _grabcut_cutout(rgb_np: np.ndarray) -> tuple[Image.Image, float]:
    h, w = rgb_np.shape[:2]
    # Run GrabCut on downscaled version for speed, then upsample mask
    scale = min(1.0, 320.0 / max(h, w))
    sw, sh = max(32, int(w * scale)), max(32, int(h * scale))
    small_bgr = cv2.cvtColor(cv2.resize(rgb_np, (sw, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2BGR)

    mask = np.zeros((sh, sw), dtype=np.uint8)
    mx, my = max(2, int(sw * 0.08)), max(2, int(sh * 0.08))
    rect = (mx, my, max(10, sw - 2 * mx), max(10, sh - 2 * my))
    bgd_model = np.zeros((1, 65), np.float64)
    fgd_model = np.zeros((1, 65), np.float64)
    cv2.grabCut(small_bgr, mask, rect, bgd_model, fgd_model, 3, cv2.GC_INIT_WITH_RECT)

    fg_small = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
    fg_full = cv2.resize(fg_small, (w, h), interpolation=cv2.INTER_LINEAR)
    alpha = cv2.GaussianBlur(fg_full, (3, 3), 0)
    rgba_np = np.dstack([rgb_np, alpha])
    fg_ratio = float(np.mean(alpha > 20))
    return Image.fromarray(rgba_np, mode="RGBA"), fg_ratio


def _soft_rect_cutout(rgb_np: np.ndarray) -> Image.Image:
    h, w = rgb_np.shape[:2]
    alpha = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(alpha)
    radius = max(4, min(w, h) // 16)
    draw.rounded_rectangle([2, 2, w - 3, h - 3], radius=radius, fill=255)
    alpha = alpha.filter(ImageFilter.GaussianBlur(radius=1.0))
    rgba_np = np.dstack([rgb_np, np.asarray(alpha)])
    return Image.fromarray(rgba_np, mode="RGBA")


def _crop_to_alpha(rgba: Image.Image, pad: int = 2) -> Image.Image:
    arr = np.asarray(rgba)
    ys, xs = np.where(arr[:, :, 3] > 16)
    if len(xs) == 0 or len(ys) == 0:
        return rgba
    x0 = max(0, int(xs.min()) - pad)
    y0 = max(0, int(ys.min()) - pad)
    x1 = min(rgba.width, int(xs.max()) + 1 + pad)
    y1 = min(rgba.height, int(ys.max()) + 1 + pad)
    return rgba.crop((x0, y0, x1, y1))


def _clean_search_queries(sku: SkuCatalogEntry) -> list[str]:
    """Build clean, high-recall queries (English/brand-focused + VN) for OFF/Wikimedia."""
    queries: list[str] = []
    # 1. Clean English name without volume/country noise
    en_clean = re.sub(r"\b\d+(ml|g|kg|l)\b", "", sku.name_en, flags=re.IGNORECASE)
    en_clean = re.sub(r"\b(vietnam|vn|can|pet|bottle|pouch|sachet|pack|box|tube|loose)\b", "", en_clean, flags=re.IGNORECASE)
    en_clean = " ".join(en_clean.split()).strip()
    if en_clean and len(en_clean) >= 3:
        queries.append(en_clean)
    # 2. Brand core (before parentheses/slashes) + first distinctive word from name_en
    brand_core = re.split(r"[(/]", sku.brand)[0].strip()
    if brand_core and brand_core.lower() not in ("generic", "tap hoa"):
        if brand_core not in queries:
            queries.append(brand_core)
    # 3. Original catalog queries
    for q in sku.search_queries:
        if q not in queries:
            queries.append(q)
    return queries[:4]


def fetch_openfoodfacts_urls(
    session: requests.Session,
    queries: list[str],
    limit: int,
    timeout: float,
    sku: SkuCatalogEntry | None = None,
) -> list[tuple[str, str]]:
    """Return list of (url, source_tag) from OpenFoodFacts VN/World (and Beauty/Products)."""
    results: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    endpoints = [
        ("https://vn.openfoodfacts.org/cgi/search.pl", "openfoodfacts_vn"),
        ("https://world.openfoodfacts.org/cgi/search.pl", "openfoodfacts_world"),
    ]
    if sku is not None and sku.category in ("household_personal_misc", "personal_care", "household"):
        endpoints.extend(
            [
                ("https://world.openbeautyfacts.org/cgi/search.pl", "openbeautyfacts"),
                ("https://world.openproductsfacts.org/cgi/search.pl", "openproductsfacts"),
            ]
        )
    brand_toks = _brand_tokens(sku) if sku is not None else []
    search_list = _clean_search_queries(sku) if sku is not None else list(queries[:2])

    for base_url, tag in endpoints:
        if len(results) >= limit:
            break
        for q in search_list[:3]:
            if len(results) >= limit:
                break
            try:
                resp = session.get(
                    base_url,
                    params={
                        "search_terms": q,
                        "search_simple": 1,
                        "action": "process",
                        "json": 1,
                        "page_size": 16,
                        "fields": "code,product_name,brands,image_front_url,image_url",
                    },
                    timeout=timeout,
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                for prod in payload.get("products", []):
                    img_url = prod.get("image_front_url") or prod.get("image_url")
                    if not img_url or not isinstance(img_url, str):
                        continue
                    if img_url in seen_urls:
                        continue
                    # Brand relevance check across ALL distinctive brand/id tokens
                    if brand_toks:
                        meta_txt = _norm_ascii(f"{prod.get('brands', '')} {prod.get('product_name', '')}")
                        if not any(bt in meta_txt for bt in brand_toks):
                            continue
                    seen_urls.add(img_url)
                    results.append((img_url, tag))
                    if len(results) >= limit:
                        break
            except Exception:
                continue
    return results


def fetch_wikimedia_urls(
    session: requests.Session,
    queries: list[str],
    limit: int,
    timeout: float,
    sku: SkuCatalogEntry | None = None,
) -> list[tuple[str, str]]:
    """Return tightly filtered (url, 'wikimedia_commons') product photos."""
    results: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    api_url = "https://commons.wikimedia.org/w/api.php"
    brand_toks = _brand_tokens(sku) if sku is not None else []

    for q in queries[:2]:
        if len(results) >= limit:
            break
        try:
            resp = session.get(
                api_url,
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrnamespace": 6,
                    "gsrsearch": q,
                    "gsrlimit": 8,
                    "prop": "imageinfo",
                    "iiprop": "url|mime|size",
                    "iiurlwidth": 640,
                    "format": "json",
                },
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            pages = resp.json().get("query", {}).get("pages", {})
            for page in pages.values():
                title = str(page.get("title", "")).lower()
                if any(bad in title for bad in WIKIMEDIA_BAD_TOKENS):
                    continue
                # Require BOTH a brand token AND a product/packaging context token in filename
                # to eliminate shrines, cities, portraits, comics, cosplays, and landscapes.
                norm_title = _norm_ascii(title)
                title_toks = set(norm_title.split())
                if brand_toks and not any(bt in norm_title for bt in brand_toks):
                    continue
                if not (title_toks & WIKIMEDIA_PRODUCT_CONTEXT_TOKENS):
                    continue
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime", ""))
                if mime not in ("image/jpeg", "image/png", "image/webp"):
                    continue
                w = int(info.get("width") or 0)
                h = int(info.get("height") or 0)
                if w > 0 and h > 0:
                    ar = max(w / h, h / w)
                    if ar > 4.2 or min(w, h) < 120:
                        continue
                url = info.get("thumburl") or info.get("url")
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                results.append((url, "wikimedia_commons"))
                if len(results) >= limit:
                    break
        except Exception:
            continue
    return results


def download_image(
    session: requests.Session,
    url: str,
    min_resolution: int,
    timeout: float,
) -> Image.Image | None:
    try:
        resp = session.get(url, timeout=timeout)
        if resp.status_code != 200 or len(resp.content) < 1024:
            return None
        img = Image.open(io.BytesIO(resp.content))
        img.load()
        if min(img.width, img.height) < min_resolution:
            return None
        # Cap oversized images for fast processing
        if max(img.width, img.height) > 1024:
            img.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
        return img
    except Exception:
        return None


def find_local_images(extra_dirs: list[Path], sku_id: str) -> list[Path]:
    found: list[Path] = []
    slug_norm = re.sub(r"[^a-z0-9]+", "", sku_id.lower())
    for d in extra_dirs:
        if not d.exists():
            continue
        sub = d / sku_id
        if sub.is_dir():
            for p in sorted(sub.iterdir()):
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                    found.append(p)
        else:
            for p in sorted(d.iterdir()):
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                    stem_norm = re.sub(r"[^a-z0-9]+", "", p.stem.lower())
                    if stem_norm.startswith(slug_norm):
                        found.append(p)
    return found


def generate_procedural_packaging(
    sku: SkuCatalogEntry,
    variant_idx: int,
    rng: random.Random,
) -> tuple[Image.Image, Image.Image]:
    """Generate a realistic procedural packaging template (raw RGB + RGBA cutout).

    Used ONLY when zero real photos can be fetched for a SKU.
    """
    pkg_raw = sku.packaging.lower()
    pkg_aliases = {
        "pet_bottle": "bottle",
        "sachet": "pouch",
        "loose": "box",
    }
    pkg = pkg_aliases.get(pkg_raw, pkg_raw)
    # Aspect ratio by packaging type
    dims_map = {
        "can": (220, 380),
        "bottle": (210, 440),
        "pouch": (320, 260),
        "box": (340, 260),
        "pack": (300, 200),
        "tube": (360, 140),
        "bar": (300, 200),
        "card_box": (230, 320),
        "lighter": (130, 340),
        "raincoat_pack": (260, 340),
    }
    w, h = dims_map.get(pkg, (280, 320))
    # Slight deterministic color variation per SKU + variant
    base_p, base_a, text_c = FALLBACK_PALETTES.get(
        sku.category, ((90, 110, 160), (235, 205, 80), (255, 255, 255))
    )
    sku_hash = int(hashlib.md5(sku.id.encode("utf-8")).hexdigest()[:8], 16)
    shift = ((sku_hash % 61) - 30) + variant_idx * 12
    primary = tuple(max(20, min(235, c + shift)) for c in base_p)
    accent = tuple(max(20, min(245, c - shift // 2)) for c in base_a)

    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    if pkg == "bottle":
        # Cap + neck + shoulder + body
        cap_w = int(w * 0.28)
        draw.rounded_rectangle([(w - cap_w) // 2, 6, (w + cap_w) // 2, 42], radius=6, fill=accent + (255,))
        draw.polygon(
            [
                ((w - cap_w) // 2, 42),
                ((w + cap_w) // 2, 42),
                (w - 18, 118),
                (18, 118),
            ],
            fill=tuple(min(255, c + 35) for c in primary) + (245,),
        )
        draw.rounded_rectangle([14, 110, w - 14, h - 10], radius=24, fill=primary + (255,))
        # Label band
        draw.rectangle([16, int(h * 0.36), w - 16, int(h * 0.76)], fill=accent + (255,))
    elif pkg == "can":
        draw.rounded_rectangle([18, 10, w - 18, 30], radius=8, fill=(205, 210, 215, 255))
        draw.rounded_rectangle([12, 22, w - 12, h - 14], radius=18, fill=primary + (255,))
        draw.rectangle([12, int(h * 0.32), w - 12, int(h * 0.72)], fill=accent + (255,))
        draw.rounded_rectangle([18, h - 22, w - 18, h - 8], radius=6, fill=(195, 200, 205, 255))
    elif pkg == "lighter":
        draw.rounded_rectangle([24, 10, w - 24, 68], radius=8, fill=(195, 200, 208, 255))
        draw.rounded_rectangle([16, 60, w - 16, h - 12], radius=16, fill=primary + (255,))
        draw.rectangle([18, int(h * 0.45), w - 18, int(h * 0.75)], fill=accent + (255,))
    elif pkg in ("pouch", "raincoat_pack"):
        draw.rounded_rectangle([10, 10, w - 10, h - 10], radius=14, fill=primary + (255,))
        # Crimped seal edges
        draw.rectangle([10, 10, w - 10, 26], fill=accent + (255,))
        draw.rectangle([10, h - 26, w - 10, h - 10], fill=accent + (255,))
        draw.rounded_rectangle([26, int(h * 0.28), w - 26, int(h * 0.74)], radius=12, fill=accent + (255,))
    else:
        draw.rounded_rectangle([10, 10, w - 10, h - 10], radius=12, fill=primary + (255,))
        draw.rectangle([10, int(h * 0.30), w - 10, int(h * 0.72)], fill=accent + (255,))

    # Add cylindrical specular highlight strip
    arr = np.asarray(canvas).astype(np.float32)
    xs = np.linspace(0, 1, w)[None, :]
    highlight = np.exp(-((xs - (0.32 + 0.08 * variant_idx)) ** 2) / 0.012) * 38.0
    mask = arr[:, :, 3] > 200
    for c in range(3):
        arr[:, :, c] = np.where(mask, np.clip(arr[:, :, c] + highlight, 0, 255), arr[:, :, c])
    # Subtle grain so variants have unique pixel hashes
    noise = np.random.default_rng(sku_hash + variant_idx * 997).normal(0, 2.5, (h, w, 3))
    arr[:, :, :3] = np.where(mask[:, :, None], np.clip(arr[:, :, :3] + noise, 0, 255), arr[:, :, :3])
    canvas = Image.fromarray(arr.astype(np.uint8), mode="RGBA")

    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    brand_txt = (sku.brand or sku.id.split("-")[0]).upper()[:16]
    name_txt = (sku.name_en or sku.name_vi)[:22]
    draw.text((24, int(h * 0.38)), brand_txt, fill=(25, 25, 30, 255), font=font)
    draw.text((24, int(h * 0.50)), name_txt, fill=(20, 20, 25, 255), font=font)
    draw.text((24, int(h * 0.62)), sku.id[:20], fill=(40, 40, 45, 255), font=font)

    # Mini barcode stripes at bottom
    bx = 24
    by0, by1 = int(h * 0.80), int(h * 0.90)
    for i in range(18):
        bw = 2 if (sku_hash >> (i % 16)) & 1 else 4
        if bx + bw < w - 24:
            draw.rectangle([bx, by0, bx + bw, by1], fill=(20, 20, 20, 230))
        bx += bw + 3

    # Slight rotation for variant > 0
    if variant_idx > 0:
        angle = rng.uniform(-7.0, 7.0)
        canvas = canvas.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)

    cutout = _crop_to_alpha(canvas)
    # Create clean studio raw RGB photo
    pad = 24
    bg_val = 238 - variant_idx * 8
    raw = Image.new("RGB", (cutout.width + pad * 2, cutout.height + pad * 2), (bg_val, bg_val, bg_val))
    raw.paste(cutout, (pad, pad), cutout)
    return raw, cutout


def collect_for_sku(
    sku: SkuCatalogEntry,
    output_dir: Path,
    extra_dirs: list[Path],
    max_per_sku: int,
    min_resolution: int,
    bg_removal: str,
    no_network: bool,
    no_fallback: bool,
    timeout: float,
    seed: int,
    world_records: list[dict[str, Any]] | None = None,
    reuse_refs: dict[str, list[tuple[Path, str, str]]] | None = None,
) -> list[tuple[ReferenceRecord, int]]:
    """Collect candidate images for one SKU (deduplicated locally; global dedup happens in main)."""
    rng = random.Random(f"{seed}:{sku.id}")
    raw_dir = output_dir / "raw" / sku.id
    cut_dir = output_dir / "cutouts" / sku.id
    raw_dir.mkdir(parents=True, exist_ok=True)
    cut_dir.mkdir(parents=True, exist_ok=True)

    candidates: list[tuple[Image.Image, str, str]] = []

    # 1. Local --extra-dir images
    for local_path in find_local_images(extra_dirs, sku.id):
        if len(candidates) >= max_per_sku * 2:
            break
        try:
            img = Image.open(local_path)
            img.load()
            if min(img.width, img.height) >= min_resolution:
                candidates.append((img, "extra_dir", str(local_path)))
        except Exception:
            continue

    # 1b. Reuse clean verified OpenFoodFacts downloads from prior references dir
    if reuse_refs and len(candidates) < max_per_sku * 2:
        norm_id = re.sub(r"[^a-z0-9]+", "", sku.id.lower())
        for raw_p, src_tag, src_url in reuse_refs.get(norm_id, []):
            if len(candidates) >= max_per_sku * 2:
                break
            try:
                img = Image.open(raw_p)
                img.load()
                if min(img.width, img.height) >= min_resolution:
                    candidates.append((img, src_tag, src_url))
            except Exception:
                continue

    # 1c. Match verified real brand photos from world_vn_filtered cache
    if world_records and len(candidates) < max_per_sku * 2:
        need = max_per_sku * 2 - len(candidates)
        for img_path, src_url in match_world_filtered_images(sku, world_records, limit=need):
            try:
                img = Image.open(img_path)
                img.load()
                if min(img.width, img.height) >= min_resolution:
                    candidates.append((img, "world_vn_filtered", src_url))
            except Exception:
                continue

    # 2. Public no-key network sources
    if not no_network and len(candidates) < max_per_sku * 2:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        need = max_per_sku * 3 - len(candidates)
        urls = fetch_openfoodfacts_urls(session, sku.search_queries, limit=need, timeout=timeout, sku=sku)
        if len(urls) < max_per_sku * 2:
            wm_queries = _clean_search_queries(sku)[:2]
            urls.extend(
                fetch_wikimedia_urls(session, wm_queries, limit=max_per_sku * 2, timeout=timeout, sku=sku)
            )
        for url, source_tag in urls:
            if len(candidates) >= max_per_sku * 3:
                break
            img = download_image(session, url, min_resolution=min_resolution, timeout=timeout)
            if img is not None:
                candidates.append((img, source_tag, url))

    # Process candidates into raw + cutout (keep up to max_per_sku * 2 so global dedup across sibling SKUs still leaves unique real images!)
    collected: list[tuple[ReferenceRecord, int]] = []
    local_dhashes: list[int] = []
    local_sha256s: set[str] = set()

    for img, source_tag, source_url in candidates:
        if len(collected) >= max_per_sku * 2:
            break
        if max(img.width, img.height) > 640:
            img = img.copy()
            img.thumbnail((640, 640), Image.Resampling.LANCZOS)
        raw_rgb = img.convert("RGB")
        sha = exact_pixel_sha256(raw_rgb)
        dh = compute_dhash(raw_rgb)
        if sha in local_sha256s or any(hamming_distance(dh, prev) <= 6 for prev in local_dhashes):
            continue
        cutout, cutout_method, fg_ratio = extract_cutout(img, method=bg_removal)
        idx = len(collected)
        raw_path = raw_dir / f"{idx:02d}.jpg"
        cut_path = cut_dir / f"{idx:02d}.png"
        raw_rgb.save(raw_path, format="JPEG", quality=85)
        # Re-read JPEG to compute exact post-JPEG pixel hash matching embed_accuracy.rs
        reloaded = Image.open(raw_path).convert("RGB")
        sha_saved = exact_pixel_sha256(reloaded)
        if sha_saved in local_sha256s:
            raw_path.unlink(missing_ok=True)
            continue
        cutout.save(cut_path, format="PNG")
        local_sha256s.add(sha_saved)
        local_dhashes.append(dh)
        rec = ReferenceRecord(
            sku_id=sku.id,
            raw_path=str(raw_path.relative_to(output_dir)),
            cutout_path=str(cut_path.relative_to(output_dir)),
            source=source_tag,
            source_url=source_url,
            width=reloaded.width,
            height=reloaded.height,
            dhash=f"{dh:016x}",
            pixel_sha256=sha_saved,
            cutout_method=cutout_method,
            foreground_ratio=round(fg_ratio, 4),
        )
        collected.append((rec, dh))

    # 3. Procedural fallback ONLY if 0 real photos were fetched
    if not collected and not no_fallback:
        for v in range(min(2, max_per_sku)):
            raw_rgb, cutout = generate_procedural_packaging(sku, variant_idx=v, rng=rng)
            raw_path = raw_dir / f"{v:02d}_fallback.jpg"
            cut_path = cut_dir / f"{v:02d}_fallback.png"
            raw_rgb.save(raw_path, format="JPEG", quality=93)
            reloaded = Image.open(raw_path).convert("RGB")
            cutout.save(cut_path, format="PNG")
            dh = compute_dhash(reloaded)
            rec = ReferenceRecord(
                sku_id=sku.id,
                raw_path=str(raw_path.relative_to(output_dir)),
                cutout_path=str(cut_path.relative_to(output_dir)),
                source="procedural_fallback",
                source_url="",
                width=reloaded.width,
                height=reloaded.height,
                dhash=f"{dh:016x}",
                pixel_sha256=exact_pixel_sha256(reloaded),
                cutout_method="procedural_alpha",
                foreground_ratio=1.0,
            )
            collected.append((rec, dh))

    return collected


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Collect VN product reference images & cutouts.")
    p.add_argument(
        "--catalog",
        type=Path,
        default=Path("ml/data/catalog_100_vn_skus.json"),
        help="Path to SKU catalog JSON (falls back to built-in 25-SKU VN catalog if missing).",
    )
    p.add_argument(
        "--output-dir",
        type=Path,
        default=Path("ml/.cache/references"),
        help="Directory to write raw references, cutouts, and references_index.json.",
    )
    p.add_argument(
        "--extra-dir",
        type=Path,
        action="append",
        default=[],
        help="Optional local directory with <sku_id>/*.jpg images (repeatable).",
    )
    p.add_argument(
        "--world-filtered-dir",
        type=Path,
        default=None,
        help="Optional path to world_vn_filtered cache (with manifest.jsonl) for exact_vn_brand matching.",
    )
    p.add_argument(
        "--reuse-refs-dir",
        type=Path,
        default=None,
        help="Optional prior references dir (with references_index.json) to reuse verified real photos.",
    )
    p.add_argument("--max-per-sku", type=int, default=4, help="Max reference images per SKU.")
    p.add_argument("--min-resolution", type=int, default=120, help="Minimum image short-side px.")
    p.add_argument(
        "--bg-removal",
        choices=["auto", "floodfill", "grabcut", "rembg", "none"],
        default="auto",
        help="Background removal method for product cutouts.",
    )
    p.add_argument("--no-network", action="store_true", help="Disable web API fetching.")
    p.add_argument("--no-fallback", action="store_true", help="Disable procedural fallback.")
    p.add_argument("--seed", type=int, default=42, help="Deterministic random seed.")
    p.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds.")
    p.add_argument("--workers", type=int, default=4, help="Parallel fetch worker threads.")
    p.add_argument("--limit-skus", type=int, default=0, help="Optional cap on number of SKUs.")
    p.add_argument(
        "--write-sample-catalog",
        type=Path,
        default=None,
        help="Optionally dump the built-in 25-SKU sample catalog JSON and exit.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.write_sample_catalog is not None:
        args.write_sample_catalog.parent.mkdir(parents=True, exist_ok=True)
        args.write_sample_catalog.write_text(
            json.dumps(DEFAULT_VN_CATALOG, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"Wrote {len(DEFAULT_VN_CATALOG)} sample SKUs to {args.write_sample_catalog}")
        return 0

    catalog, catalog_origin = load_catalog(args.catalog)
    if args.limit_skus > 0:
        catalog = catalog[: args.limit_skus]

    args.output_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    print(f"[collector] Loaded {len(catalog)} SKUs from {catalog_origin}")
    world_records = load_world_filtered_index(args.world_filtered_dir)
    reuse_refs = load_reuse_refs_index(args.reuse_refs_dir)
    if world_records:
        print(f"[collector] Indexed {len(world_records)} exact_vn_brand crops from {args.world_filtered_dir}")
    if reuse_refs:
        print(f"[collector] Indexed {len(reuse_refs)} reusable SKUs from {args.reuse_refs_dir}")

    per_sku_raw: dict[str, list[tuple[ReferenceRecord, int]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                collect_for_sku,
                sku,
                args.output_dir,
                args.extra_dir,
                args.max_per_sku,
                args.min_resolution,
                args.bg_removal,
                args.no_network,
                args.no_fallback,
                args.timeout,
                args.seed,
                world_records,
                reuse_refs,
            ): sku
            for sku in catalog
        }
        for fut in concurrent.futures.as_completed(futs):
            sku = futs[fut]
            try:
                per_sku_raw[sku.id] = fut.result()
            except Exception as exc:
                print(f"[collector] WARN {sku.id}: {exc}", file=sys.stderr)
                per_sku_raw[sku.id] = []

    # Global deduplication across all SKUs (deterministic SKU order)
    global_sha: set[str] = set()
    global_dhashes: list[int] = []
    deduped_records: list[dict[str, Any]] = []
    sku_summaries: dict[str, dict[str, Any]] = {}
    duplicates_dropped = 0

    for sku in catalog:
        kept_for_sku: list[ReferenceRecord] = []
        for rec, dh in per_sku_raw.get(sku.id, []):
            if len(kept_for_sku) >= args.max_per_sku:
                (args.output_dir / rec.raw_path).unlink(missing_ok=True)
                (args.output_dir / rec.cutout_path).unlink(missing_ok=True)
                continue
            if rec.pixel_sha256 in global_sha or any(hamming_distance(dh, g) <= 5 for g in global_dhashes):
                duplicates_dropped += 1
                (args.output_dir / rec.raw_path).unlink(missing_ok=True)
                (args.output_dir / rec.cutout_path).unlink(missing_ok=True)
                continue
            global_sha.add(rec.pixel_sha256)
            global_dhashes.append(dh)
            kept_for_sku.append(rec)
            deduped_records.append(asdict(rec))

        # If global dedup wiped a SKU's only images, emit 1 procedural fallback
        if not kept_for_sku and not args.no_fallback:
            rng = random.Random(f"{args.seed}:global_fb:{sku.id}")
            raw_rgb, cutout = generate_procedural_packaging(sku, variant_idx=0, rng=rng)
            raw_path = args.output_dir / "raw" / sku.id / "00_fallback.jpg"
            cut_path = args.output_dir / "cutouts" / sku.id / "00_fallback.png"
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            cut_path.parent.mkdir(parents=True, exist_ok=True)
            raw_rgb.save(raw_path, format="JPEG", quality=93)
            reloaded = Image.open(raw_path).convert("RGB")
            cutout.save(cut_path, format="PNG")
            dh = compute_dhash(reloaded)
            sha = exact_pixel_sha256(reloaded)
            global_sha.add(sha)
            global_dhashes.append(dh)
            rec = ReferenceRecord(
                sku_id=sku.id,
                raw_path=str(raw_path.relative_to(args.output_dir)),
                cutout_path=str(cut_path.relative_to(args.output_dir)),
                source="procedural_fallback",
                source_url="",
                width=reloaded.width,
                height=reloaded.height,
                dhash=f"{dh:016x}",
                pixel_sha256=sha,
                cutout_method="procedural_alpha",
                foreground_ratio=1.0,
            )
            kept_for_sku.append(rec)
            deduped_records.append(asdict(rec))

        real_cnt = sum(1 for r in kept_for_sku if r.source != "procedural_fallback")
        fb_cnt = sum(1 for r in kept_for_sku if r.source == "procedural_fallback")
        sku_summaries[sku.id] = {
            "id": sku.id,
            "name_vi": sku.name_vi,
            "name_en": sku.name_en,
            "brand": sku.brand,
            "category": sku.category,
            "packaging": sku.packaging,
            "lookalike_group": sku.lookalike_group,
            "real_count": real_cnt,
            "fallback_count": fb_cnt,
            "total_count": len(kept_for_sku),
            "sources": sorted({r.source for r in kept_for_sku}),
        }

    real_skus = sum(1 for s in sku_summaries.values() if s["real_count"] > 0)
    fallback_skus = sum(1 for s in sku_summaries.values() if s["real_count"] == 0 and s["fallback_count"] > 0)
    real_images = sum(1 for r in deduped_records if r["source"] != "procedural_fallback")
    fallback_images = sum(1 for r in deduped_records if r["source"] == "procedural_fallback")
    source_counts: dict[str, int] = {}
    for r in deduped_records:
        source_counts[r["source"]] = source_counts.get(r["source"], 0) + 1

    index = {
        "catalog_origin": catalog_origin,
        "seed": args.seed,
        "bg_removal": args.bg_removal,
        "elapsed_seconds": round(time.time() - t0, 2),
        "summary": {
            "total_skus": len(catalog),
            "real_skus": real_skus,
            "fallback_skus": fallback_skus,
            "real_sku_ratio": round(real_skus / max(1, len(catalog)), 4),
            "total_images": len(deduped_records),
            "real_images": real_images,
            "fallback_images": fallback_images,
            "real_image_ratio": round(real_images / max(1, len(deduped_records)), 4),
            "duplicates_dropped": duplicates_dropped,
            "source_counts": source_counts,
        },
        "skus": [sku_summaries[s.id] for s in catalog],
        "references": deduped_records,
    }
    index_path = args.output_dir / "references_index.json"
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    s = index["summary"]
    print(
        f"[collector] Done in {index['elapsed_seconds']}s: "
        f"{s['real_skus']}/{s['total_skus']} SKUs real ({s['real_sku_ratio']*100:.1f}%), "
        f"{s['real_images']} real + {s['fallback_images']} fallback images "
        f"(dropped {s['duplicates_dropped']} dupes) -> {index_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
