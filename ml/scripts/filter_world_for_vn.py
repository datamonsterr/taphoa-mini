#!/usr/bin/env python3
"""
Global ("World") Retail & Product Dataset Miner, VN-Market Filter & Extractor.

Mines 5 major global/world retail & product sources:
  1. OpenFoodFacts / OpenBeautyFacts / OpenProductsFacts (Global VN brands + SEA countries)
  2. RPC — Retail Product Checkout (HuggingFace `finedet/rpc`, streaming: train crops + val/test checkout scenes)
  3. SKU-110K — Dense Retail Shelves (HuggingFace `finedet/sku110k`, streaming: detector scenes)
  4. Freiburg Groceries (Kaggle `mayarmohamedswilam/freiburg-groceries`, filtered to VN-packaged classes)
  5. GroceryStoreDataset (GitHub `marcusklasson/GroceryStoreDataset`, filtered to packaged cartons/bottles)

Outputs clean, deduplicated, quality-verified data into `ml/.cache/world_vn_filtered/`:
  - embedder_crops/<vn_category>/<brand_or_sku>/<id>.jpg
  - detector_scenes/images/<source>_<id>.jpg
  - detector_scenes/labels/<source>_<id>.txt   (YOLO format, class 0 = product)
  - manifest.jsonl
  - funnel_stats.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[2]
TAXONOMY_PATH = REPO_ROOT / "ml" / "data" / "world_vn_filter_taxonomy.json"
DEFAULT_OUT_DIR = REPO_ROOT / "ml" / ".cache" / "world_vn_filtered"

USER_AGENT = "TaphoaMiniML-WorldFilter/1.0 (https://github.com/datamonsterr/taphoa-mini)"


def slugify(text: str, max_len: int = 48) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "unknown").strip().lower()).strip("_")
    return (s or "unknown")[:max_len]


def make_session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update({"User-Agent": USER_AGENT})
    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=2)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


class WorldVNMiningPipeline:
    def __init__(self, taxonomy_path: Path, out_dir: Path, targets: dict[str, int]):
        with open(taxonomy_path, "r", encoding="utf-8") as f:
            self.tax = json.load(f)

        self.out_dir = out_dir
        self.crops_dir = out_dir / "embedder_crops"
        self.scenes_img_dir = out_dir / "detector_scenes" / "images"
        self.scenes_lbl_dir = out_dir / "detector_scenes" / "labels"
        self.manifest_path = out_dir / "manifest.jsonl"
        self.funnel_path = out_dir / "funnel_stats.json"

        self.crops_dir.mkdir(parents=True, exist_ok=True)
        self.scenes_img_dir.mkdir(parents=True, exist_ok=True)
        self.scenes_lbl_dir.mkdir(parents=True, exist_ok=True)

        self.qg = self.tax["quality_gates"]
        self.min_w = int(self.qg["min_width_px"])
        self.min_h = int(self.qg["min_height_px"])
        self.max_ar = float(self.qg["max_aspect_ratio"])
        self.max_dim = int(self.qg["max_image_dim_saved"])

        self.targets = targets
        self.seen_sha256: set[str] = set()
        self.records: list[dict[str, Any]] = []
        self.funnel: dict[str, dict[str, int]] = {}
        self.sess = make_session()

    def init_source_funnel(self, source: str) -> dict[str, int]:
        stats = {
            "scanned": 0,
            "filtered_in": 0,
            "filtered_out": 0,
            "download_attempted": 0,
            "verified_saved": 0,
            "dedup_skipped": 0,
            "quality_rejected": 0,
            "download_failed": 0,
        }
        self.funnel[source] = stats
        return stats

    def _validate_and_encode_image(
        self, img: Image.Image
    ) -> tuple[bytes, int, int, str] | None:
        try:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            w, h = img.size
            if w < self.min_w or h < self.min_h:
                return None
            ar = max(w / h, h / w)
            if ar > self.max_ar:
                return None
            if max(w, h) > self.max_dim:
                scale = self.max_dim / float(max(w, h))
                new_w = max(self.min_w, int(round(w * scale)))
                new_h = max(self.min_h, int(round(h * scale)))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                w, h = img.size
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88, optimize=True)
            data = buf.getvalue()
            sha = hashlib.sha256(data).hexdigest()
            return data, w, h, sha
        except Exception:
            return None

    def save_crop_image(
        self,
        img: Image.Image,
        *,
        source: str,
        rec_id: str,
        original_label: str,
        brand: str,
        vn_category: str,
        vn_tier: str,
        country: str = "global",
        barcode: str | None = None,
    ) -> bool:
        stats = self.funnel[source]
        enc = self._validate_and_encode_image(img)
        if enc is None:
            stats["quality_rejected"] += 1
            return False
        data, w, h, sha = enc
        if sha in self.seen_sha256:
            stats["dedup_skipped"] += 1
            return False
        self.seen_sha256.add(sha)

        cat_slug = slugify(vn_category)
        sub_slug = slugify(brand or original_label)
        target_dir = self.crops_dir / cat_slug / sub_slug
        target_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{slugify(rec_id, 64)}.jpg"
        out_path = target_dir / fname
        out_path.write_bytes(data)

        rel_path = str(out_path.relative_to(self.out_dir))
        self.records.append(
            {
                "id": rec_id,
                "rel_path": rel_path,
                "label_path": None,
                "source": source,
                "original_label": original_label,
                "brand": brand,
                "vn_category": vn_category,
                "vn_tier": vn_tier,
                "country": country,
                "barcode": barcode,
                "width": w,
                "height": h,
                "aspect_ratio": round(w / h, 4),
                "file_bytes": len(data),
                "sha256": sha,
                "has_bbox": False,
                "num_bboxes": 0,
                "bbox_areas_norm": [],
            }
        )
        stats["verified_saved"] += 1
        return True

    def save_detector_scene(
        self,
        img: Image.Image,
        bboxes_xywh: list[list[float]],
        *,
        source: str,
        rec_id: str,
        original_label: str,
        vn_category: str = "retail_checkout_scene",
        country: str = "global",
    ) -> bool:
        stats = self.funnel[source]
        orig_w, orig_h = img.size
        if orig_w < self.min_w or orig_h < self.min_h:
            stats["quality_rejected"] += 1
            return False

        yolo_lines: list[str] = []
        areas_norm: list[float] = []
        for box in bboxes_xywh:
            if len(box) != 4:
                continue
            x, y, bw, bh = [float(v) for v in box]
            # Clamp to image bounds
            x1 = max(0.0, min(orig_w, x))
            y1 = max(0.0, min(orig_h, y))
            x2 = max(0.0, min(orig_w, x + bw))
            y2 = max(0.0, min(orig_h, y + bh))
            cw = x2 - x1
            ch = y2 - y1
            if cw < 4.0 or ch < 4.0:
                continue
            cx = (x1 + cw / 2.0) / orig_w
            cy = (y1 + ch / 2.0) / orig_h
            nw = cw / orig_w
            nh = ch / orig_h
            if not (0.0 < nw <= 1.0 and 0.0 < nh <= 1.0):
                continue
            yolo_lines.append(f"0 {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")
            areas_norm.append(round(nw * nh, 6))

        if not yolo_lines:
            stats["quality_rejected"] += 1
            return False

        enc = self._validate_and_encode_image(img)
        if enc is None:
            stats["quality_rejected"] += 1
            return False
        data, w, h, sha = enc
        if sha in self.seen_sha256:
            stats["dedup_skipped"] += 1
            return False
        self.seen_sha256.add(sha)

        stem = f"{slugify(source, 24)}_{slugify(rec_id, 48)}"
        img_path = self.scenes_img_dir / f"{stem}.jpg"
        lbl_path = self.scenes_lbl_dir / f"{stem}.txt"
        img_path.write_bytes(data)
        lbl_path.write_text("\n".join(yolo_lines) + "\n", encoding="utf-8")

        self.records.append(
            {
                "id": rec_id,
                "rel_path": str(img_path.relative_to(self.out_dir)),
                "label_path": str(lbl_path.relative_to(self.out_dir)),
                "source": source,
                "original_label": original_label,
                "brand": "multi_item_scene",
                "vn_category": vn_category,
                "vn_tier": "detector_scene",
                "country": country,
                "barcode": None,
                "width": w,
                "height": h,
                "aspect_ratio": round(w / h, 4),
                "file_bytes": len(data),
                "sha256": sha,
                "has_bbox": True,
                "num_bboxes": len(yolo_lines),
                "bbox_areas_norm": areas_norm,
            }
        )
        stats["verified_saved"] += 1
        return True

    def _download_image(self, url: str, timeout: int = 12) -> Image.Image | None:
        try:
            r = self.sess.get(url, timeout=timeout)
            if r.status_code != 200 or len(r.content) < 1024:
                return None
            img = Image.open(io.BytesIO(r.content))
            img.load()
            return img
        except Exception:
            return None

    # ------------------------------------------------------------------
    # SOURCE 1: OpenFoodFacts / OpenBeautyFacts / OpenProductsFacts
    # ------------------------------------------------------------------
    def _match_off_category(self, categories_tags: list[str], fallback: str | None = None) -> str | None:
        rules = self.tax["source_mappings"]["openfoodfacts_global_sea"]["category_tag_rules"]
        joined = " ".join(t.lower() for t in (categories_tags or []))
        for vn_cat, keywords in rules.items():
            for kw in keywords:
                if kw in joined:
                    return vn_cat
        return fallback

    def mine_openfoodfacts(self) -> None:
        source = "openfoodfacts_global_sea"
        stats = self.init_source_funnel(source)
        target_brands_total = self.targets["off_brands"]
        target_sea_total = self.targets["off_sea"]
        per_brand_cap = max(8, target_brands_total // max(1, len(self.tax["global_vn_brands"])) + 8)

        print(f"\n[1/5] Mining {source} (target: ~{target_brands_total} brand + ~{target_sea_total} SEA)...")

        domain_hosts = {
            "openfoodfacts": "https://world.openfoodfacts.org/api/v2/search",
            "openbeautyfacts": "https://world.openbeautyfacts.org/api/v2/search",
            "openproductsfacts": "https://world.openproductsfacts.org/api/v2/search",
        }
        sea_set = set(self.tax["sea_priority_countries"])
        seen_codes: set[str] = set()
        candidates: list[dict[str, Any]] = []

        # Phase 1A: Exact VN-ubiquitous global brands
        brand_counts: Counter[str] = Counter()
        for b in self.tax["global_vn_brands"]:
            if len(candidates) >= target_brands_total * 1.4:
                break
            brand_slug = b["brand_slug"]
            display = b["display_name"]
            vn_cat = b["vn_category"]
            host = domain_hosts[b["off_domain"]]

            # Query global with preference for SEA countries first
            try:
                r = self.sess.get(
                    host,
                    params={
                        "brands_tags": brand_slug,
                        "page_size": 30,
                        "fields": "code,product_name,brands,categories_tags,countries_tags,image_front_url,image_url",
                        "sort_by": "unique_scans_n",
                    },
                    timeout=18,
                )
                if r.status_code != 200:
                    continue
                payload = r.json()
                total_available = int(payload.get("count", 0))
                products = payload.get("products", [])
                stats["scanned"] += max(len(products), min(total_available, 500))
            except Exception:
                continue

            # Sort SEA-tagged products first
            def is_sea(p: dict[str, Any]) -> int:
                ctags = [c.replace("en:", "").lower() for c in (p.get("countries_tags") or [])]
                if "vietnam" in ctags:
                    return 0
                if any(c in sea_set for c in ctags):
                    return 1
                return 2

            products.sort(key=is_sea)

            for p in products:
                if brand_counts[brand_slug] >= per_brand_cap:
                    break
                code = str(p.get("code") or "").strip()
                url = p.get("image_front_url") or p.get("image_url")
                if not code or not url or code in seen_codes:
                    stats["filtered_out"] += 1
                    continue
                seen_codes.add(code)
                ctags = [c.replace("en:", "").lower() for c in (p.get("countries_tags") or [])]
                country = next((c for c in ctags if c in sea_set), ctags[0] if ctags else "global")
                stats["filtered_in"] += 1
                brand_counts[brand_slug] += 1
                candidates.append(
                    {
                        "rec_id": f"off_{brand_slug}_{code}",
                        "url": url,
                        "original_label": p.get("product_name") or display,
                        "brand": display,
                        "vn_category": vn_cat,
                        "vn_tier": "exact_vn_brand",
                        "country": country,
                        "barcode": code,
                    }
                )

        # Phase 1B: SEA-packaged products (VN, TH, SG, MY, ID, JP, KR)
        sea_candidates: list[dict[str, Any]] = []
        per_country_cap = max(30, target_sea_total // len(self.tax["sea_priority_countries"]) + 20)
        for country in self.tax["sea_priority_countries"]:
            try:
                r = self.sess.get(
                    domain_hosts["openfoodfacts"],
                    params={
                        "countries_tags_en": country,
                        "page_size": 80,
                        "fields": "code,product_name,brands,categories_tags,countries_tags,image_front_url,image_url",
                        "sort_by": "unique_scans_n",
                    },
                    timeout=20,
                )
                if r.status_code != 200:
                    continue
                payload = r.json()
                products = payload.get("products", [])
                stats["scanned"] += len(products)
            except Exception:
                continue

            added = 0
            for p in products:
                if added >= per_country_cap:
                    break
                code = str(p.get("code") or "").strip()
                url = p.get("image_front_url") or p.get("image_url")
                if not code or not url or code in seen_codes:
                    stats["filtered_out"] += 1
                    continue
                vn_cat = self._match_off_category(p.get("categories_tags") or [])
                if not vn_cat:
                    stats["filtered_out"] += 1
                    continue
                seen_codes.add(code)
                brand_raw = (p.get("brands") or "").split(",")[0].strip() or f"sea_{country}"
                stats["filtered_in"] += 1
                added += 1
                sea_candidates.append(
                    {
                        "rec_id": f"off_sea_{country}_{code}",
                        "url": url,
                        "original_label": p.get("product_name") or brand_raw,
                        "brand": brand_raw,
                        "vn_category": vn_cat,
                        "vn_tier": "exact_vn_brand" if country == "vietnam" else "vn_equivalent",
                        "country": country,
                        "barcode": code,
                    }
                )

        all_cands = candidates[: int(target_brands_total * 1.25)] + sea_candidates[: int(target_sea_total * 1.25)]
        max_save = target_brands_total + target_sea_total
        print(f"  OFF/OBF/OPF candidates queued: {len(all_cands)} (downloading concurrently)...")

        def fetch(cand: dict[str, Any]) -> tuple[dict[str, Any], Image.Image | None]:
            return cand, self._download_image(cand["url"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            for cand, img in pool.map(fetch, all_cands):
                if stats["verified_saved"] >= max_save:
                    break
                stats["download_attempted"] += 1
                if img is None:
                    stats["download_failed"] += 1
                    continue
                self.save_crop_image(
                    img,
                    source=source,
                    rec_id=cand["rec_id"],
                    original_label=cand["original_label"],
                    brand=cand["brand"],
                    vn_category=cand["vn_category"],
                    vn_tier=cand["vn_tier"],
                    country=cand["country"],
                    barcode=cand["barcode"],
                )

        print(f"  -> {source}: saved={stats['verified_saved']}, scanned={stats['scanned']}, dedup={stats['dedup_skipped']}, rej={stats['quality_rejected']}")

    # ------------------------------------------------------------------
    # SOURCE 2: RPC (Retail Product Checkout) via HF streaming
    # ------------------------------------------------------------------
    def mine_rpc(self) -> None:
        from datasets import load_dataset

        # 2A: Single-item turntable crops (embedder_crops)
        src_crops = "rpc_checkout_crops"
        st_c = self.init_source_funnel(src_crops)
        target_crops = self.targets["rpc_crops"]
        super_map = self.tax["source_mappings"]["rpc_checkout"]["supercategory_map"]

        print(f"\n[2/5] Mining {src_crops} & rpc_checkout_scenes from HF `finedet/rpc` (streaming)...")
        try:
            ds_train = load_dataset("finedet/rpc", split="train", streaming=True)
            cat_names = ds_train.features["objects"]["category"].feature.names
            per_super_cap = max(25, target_crops // len(super_map) + 15)
            super_counts: Counter[str] = Counter()

            for idx, row in enumerate(ds_train):
                if st_c["verified_saved"] >= target_crops or idx >= target_crops * 4:
                    break
                st_c["scanned"] += 1
                objs = row.get("objects") or {}
                bboxes = objs.get("bbox") or []
                cats = objs.get("category") or []
                if not bboxes or not cats:
                    st_c["filtered_out"] += 1
                    continue
                cat_label = cat_names[cats[0]]
                # Format: "112_canned_food" -> supercategory = "canned_food"
                parts = cat_label.split("_", 1)
                supercat = parts[1] if len(parts) == 2 else cat_label
                mapping = super_map.get(supercat)
                if not mapping or not mapping.get("keep"):
                    st_c["filtered_out"] += 1
                    continue
                if super_counts[supercat] >= per_super_cap:
                    st_c["filtered_out"] += 1
                    continue

                st_c["filtered_in"] += 1
                st_c["download_attempted"] += 1
                img: Image.Image = row["image"]
                x, y, bw, bh = [float(v) for v in bboxes[0]]
                iw, ih = img.size
                pad_x = bw * 0.08
                pad_y = bh * 0.08
                x1 = max(0, int(x - pad_x))
                y1 = max(0, int(y - pad_y))
                x2 = min(iw, int(x + bw + pad_x))
                y2 = min(ih, int(y + bh + pad_y))
                if x2 - x1 < self.min_w or y2 - y1 < self.min_h:
                    st_c["quality_rejected"] += 1
                    continue
                crop = img.crop((x1, y1, x2, y2))
                ok = self.save_crop_image(
                    crop,
                    source=src_crops,
                    rec_id=f"rpc_crop_{idx}_{cat_label}",
                    original_label=cat_label,
                    brand=f"rpc_{supercat}",
                    vn_category=mapping["vn_category"],
                    vn_tier=mapping["vn_tier"],
                    country="china_asian_cvs",
                )
                if ok:
                    super_counts[supercat] += 1
        except Exception as e:
            print(f"  [WARN] rpc_checkout_crops error: {e}")

        print(f"  -> {src_crops}: saved={st_c['verified_saved']}, scanned={st_c['scanned']}")

        # 2B: Multi-item checkout table scenes (detector_scenes)
        src_scenes = "rpc_checkout_scenes"
        st_s = self.init_source_funnel(src_scenes)
        target_scenes = self.targets["rpc_scenes"]
        try:
            ds_val = load_dataset("finedet/rpc", split="validation", streaming=True)
            for idx, row in enumerate(ds_val):
                if st_s["verified_saved"] >= target_scenes or idx >= target_scenes * 2:
                    break
                st_s["scanned"] += 1
                objs = row.get("objects") or {}
                bboxes = objs.get("bbox") or []
                if len(bboxes) < 2:
                    st_s["filtered_out"] += 1
                    continue
                st_s["filtered_in"] += 1
                st_s["download_attempted"] += 1
                self.save_detector_scene(
                    row["image"],
                    bboxes,
                    source=src_scenes,
                    rec_id=f"val_{idx:05d}",
                    original_label=f"rpc_checkout_{len(bboxes)}items",
                    vn_category="retail_checkout_scene",
                    country="china_asian_cvs",
                )
        except Exception as e:
            print(f"  [WARN] rpc_checkout_scenes error: {e}")

        print(f"  -> {src_scenes}: saved={st_s['verified_saved']}, scanned={st_s['scanned']}")

    # ------------------------------------------------------------------
    # SOURCE 3: SKU-110K Dense Retail Shelves via HF streaming
    # ------------------------------------------------------------------
    def mine_sku110k(self) -> None:
        from datasets import load_dataset

        source = "sku110k_shelves"
        stats = self.init_source_funnel(source)
        target_scenes = self.targets["sku110k_scenes"]
        cfg = self.tax["source_mappings"]["sku110k_shelves"]
        min_b = int(cfg["min_bboxes"])
        max_b = int(cfg["max_bboxes"])

        print(f"\n[3/5] Mining {source} from HF `finedet/sku110k` (streaming, target={target_scenes})...")
        try:
            ds = load_dataset("finedet/sku110k", split="validation", streaming=True)
            for idx, row in enumerate(ds):
                if stats["verified_saved"] >= target_scenes or idx >= target_scenes * 3:
                    break
                stats["scanned"] += 1
                objs = row.get("objects") or {}
                bboxes = objs.get("bbox") or []
                if not (min_b <= len(bboxes) <= max_b):
                    stats["filtered_out"] += 1
                    continue
                stats["filtered_in"] += 1
                stats["download_attempted"] += 1
                self.save_detector_scene(
                    row["image"],
                    bboxes,
                    source=source,
                    rec_id=f"val_{idx:05d}",
                    original_label=f"sku110k_shelf_{len(bboxes)}items",
                    vn_category="retail_shelf_scene",
                    country="global_retail",
                )
        except Exception as e:
            print(f"  [WARN] sku110k_shelves error: {e}")

        print(f"  -> {source}: saved={stats['verified_saved']}, scanned={stats['scanned']}")

    # ------------------------------------------------------------------
    # SOURCE 4: Freiburg Groceries via Kaggle (temp download & cleanup)
    # ------------------------------------------------------------------
    def mine_freiburg(self) -> None:
        source = "freiburg_groceries"
        stats = self.init_source_funnel(source)
        target = self.targets["freiburg_crops"]
        class_map = self.tax["source_mappings"]["freiburg_groceries"]["class_map"]
        kept_classes = [k for k, v in class_map.items() if v.get("keep")]
        per_class_cap = max(25, target // max(1, len(kept_classes)) + 5)

        print(f"\n[4/5] Mining {source} from Kaggle (target={target}, 16/25 VN-appropriate classes)...")
        tmp_dir = self.out_dir / "_tmp_freiburg"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            cmd = f"source ~/.profile && kaggle datasets download -d mayarmohamedswilam/freiburg-groceries -p {tmp_dir}"
            res = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, timeout=300)
            if res.returncode != 0:
                print(f"  [WARN] Kaggle download failed: {res.stderr[:300]}")
                return
            zips = list(tmp_dir.glob("*.zip"))
            if not zips:
                print("  [WARN] No zip downloaded for freiburg-groceries")
                return
            zpath = zips[0]
            class_counts: Counter[str] = Counter()
            with zipfile.ZipFile(zpath, "r") as zf:
                img_members = [
                    m for m in zf.namelist()
                    if m.lower().endswith((".png", ".jpg", ".jpeg")) and "/images/" in ("/" + m)
                ]
                for m in img_members:
                    stats["scanned"] += 1
                    parts = Path(m).parts
                    cls_name = parts[-2].upper() if len(parts) >= 2 else "UNKNOWN"
                    mapping = class_map.get(cls_name)
                    if not mapping or not mapping.get("keep"):
                        stats["filtered_out"] += 1
                        continue
                    if class_counts[cls_name] >= per_class_cap or stats["verified_saved"] >= target:
                        stats["filtered_out"] += 1
                        continue
                    stats["filtered_in"] += 1
                    stats["download_attempted"] += 1
                    try:
                        raw = zf.read(m)
                        img = Image.open(io.BytesIO(raw))
                        img.load()
                        ok = self.save_crop_image(
                            img,
                            source=source,
                            rec_id=f"freiburg_{Path(m).stem}",
                            original_label=cls_name,
                            brand=f"freiburg_{cls_name.lower()}",
                            vn_category=mapping["vn_category"],
                            vn_tier=mapping["vn_tier"],
                            country="germany_global_pkg",
                        )
                        if ok:
                            class_counts[cls_name] += 1
                    except Exception:
                        stats["download_failed"] += 1
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        print(f"  -> {source}: saved={stats['verified_saved']}, scanned={stats['scanned']}, filtered_out={stats['filtered_out']}")

    # ------------------------------------------------------------------
    # SOURCE 5: GroceryStoreDataset (GitHub) — packaged cartons/bottles
    # ------------------------------------------------------------------
    def mine_grocery_store_packaged(self) -> None:
        source = "grocery_store_packaged"
        stats = self.init_source_funnel(source)
        target = self.targets["grocery_store_crops"]
        coarse_map = self.tax["source_mappings"]["grocery_store_packaged"]["coarse_class_map"]

        print(f"\n[5/5] Mining {source} from GitHub `marcusklasson/GroceryStoreDataset` (target={target})...")
        base_raw = "https://raw.githubusercontent.com/marcusklasson/GroceryStoreDataset/master/dataset"
        try:
            r_cls = self.sess.get(f"{base_raw}/classes.csv", timeout=20)
            r_trn = self.sess.get(f"{base_raw}/train.txt", timeout=20)
            if r_cls.status_code != 200 or r_trn.status_code != 200:
                print("  [WARN] Could not fetch GroceryStoreDataset metadata")
                return
        except Exception as e:
            print(f"  [WARN] GroceryStoreDataset error: {e}")
            return

        # Map class_id -> (fine_name, coarse_name)
        id_to_meta: dict[int, tuple[str, str]] = {}
        for line in r_cls.text.splitlines()[1:]:
            cols = line.split(",")
            if len(cols) >= 4:
                id_to_meta[int(cols[1])] = (cols[0].strip(), cols[2].strip())

        cands: list[dict[str, Any]] = []
        coarse_counts: Counter[str] = Counter()
        per_coarse_cap = max(30, target // max(1, len(coarse_map)) + 20)

        for line in r_trn.text.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 2:
                continue
            rel_img = parts[0]
            cid = int(parts[1])
            stats["scanned"] += 1
            fine_name, coarse_name = id_to_meta.get(cid, ("Unknown", "Unknown"))
            mapping = coarse_map.get(coarse_name)
            if not mapping or not mapping.get("keep"):
                stats["filtered_out"] += 1
                continue
            if coarse_counts[coarse_name] >= per_coarse_cap:
                stats["filtered_out"] += 1
                continue
            stats["filtered_in"] += 1
            coarse_counts[coarse_name] += 1
            cands.append(
                {
                    "rec_id": f"gs_{slugify(fine_name)}_{Path(rel_img).stem}",
                    "url": f"{base_raw}/{rel_img}",
                    "original_label": f"{coarse_name}/{fine_name}",
                    "brand": fine_name,
                    "vn_category": mapping["vn_category"],
                    "vn_tier": mapping["vn_tier"],
                }
            )

        cands = cands[: int(target * 1.15)]

        def fetch(cand: dict[str, Any]) -> tuple[dict[str, Any], Image.Image | None]:
            return cand, self._download_image(cand["url"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            for cand, img in pool.map(fetch, cands):
                if stats["verified_saved"] >= target:
                    break
                stats["download_attempted"] += 1
                if img is None:
                    stats["download_failed"] += 1
                    continue
                self.save_crop_image(
                    img,
                    source=source,
                    rec_id=cand["rec_id"],
                    original_label=cand["original_label"],
                    brand=cand["brand"],
                    vn_category=cand["vn_category"],
                    vn_tier=cand["vn_tier"],
                    country="sweden_global_pkg",
                )

        print(f"  -> {source}: saved={stats['verified_saved']}, scanned={stats['scanned']}, filtered_out={stats['filtered_out']}")

    def write_manifests(self) -> None:
        with open(self.manifest_path, "w", encoding="utf-8") as f:
            for rec in self.records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        with open(self.funnel_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "total_verified_saved": len(self.records),
                    "total_bytes": sum(r["file_bytes"] for r in self.records),
                    "by_source": self.funnel,
                },
                f,
                indent=2,
            )

    def run(self) -> None:
        t0 = time.time()
        self.mine_openfoodfacts()
        self.mine_rpc()
        self.mine_sku110k()
        self.mine_freiburg()
        self.mine_grocery_store_packaged()
        self.write_manifests()
        dt = time.time() - t0
        total_mb = sum(r["file_bytes"] for r in self.records) / (1024 * 1024)
        print(f"\n=== DONE in {dt:.1f}s ===")
        print(f"Total verified images saved: {len(self.records)} ({total_mb:.1f} MB)")
        print(f"Manifest: {self.manifest_path}")
        print(f"Funnel:   {self.funnel_path}")


def generate_eda_charts(out_dir: Path, charts_dir: Path) -> dict[str, Any]:
    """Generate the 4 EDA PNG charts from manifest.jsonl and funnel_stats.json."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as patches
    import numpy as np
    import seaborn as sns

    sns.set_theme(style="whitegrid", context="notebook")
    charts_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = out_dir / "manifest.jsonl"
    funnel_path = out_dir / "funnel_stats.json"
    recs = [json.loads(l) for l in manifest_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    funnel_data = json.loads(funnel_path.read_text(encoding="utf-8"))
    by_source = funnel_data["by_source"]

    # ------------------------------------------------------------------
    # 1. world_filter_funnel.png
    # ------------------------------------------------------------------
    source_labels = {
        "openfoodfacts_global_sea": "OpenFoodFacts / Beauty / Products\n(Global VN Brands + SEA)",
        "freiburg_groceries": "Freiburg Groceries\n(Kaggle — 16/25 Packaged)",
        "grocery_store_packaged": "GroceryStoreDataset\n(GitHub — 5 Carton Classes)",
        "rpc_checkout_crops": "RPC Checkout Crops\n(HF finedet/rpc — Train)",
        "rpc_checkout_scenes": "RPC Checkout Scenes\n(HF finedet/rpc — Val Multi-Item)",
        "sku110k_shelves": "SKU-110K Retail Shelves\n(HF finedet/sku110k — Dense)",
    }
    ordered_srcs = list(source_labels.keys())
    labels = [source_labels[s] for s in ordered_srcs]
    scanned = [by_source.get(s, {}).get("scanned", 0) for s in ordered_srcs]
    filtered = [by_source.get(s, {}).get("filtered_in", 0) for s in ordered_srcs]
    saved = [by_source.get(s, {}).get("verified_saved", 0) for s in ordered_srcs]

    fig, ax = plt.subplots(figsize=(12.5, 6.5))
    y = np.arange(len(ordered_srcs))
    h = 0.25
    b1 = ax.barh(y + h, scanned, height=h, color="#94a3b8", label="Scanned (Global Records)")
    b2 = ax.barh(y, filtered, height=h, color="#3b82f6", label="VN-Market Filtered In")
    b3 = ax.barh(y - h, saved, height=h, color="#10b981", label="Downloaded & Quality-Verified")

    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=9.5)
    ax.invert_yaxis()
    ax.set_xscale("log")
    ax.set_xlabel("Record / Image Count (log scale)", fontsize=10.5, fontweight="bold")
    total_scanned = sum(scanned)
    total_filtered = sum(filtered)
    total_saved = sum(saved)
    ax.set_title(
        f"Global-to-Vietnam Market Filtering Funnel\n"
        f"Total Scanned: {total_scanned:,}  →  VN-Filtered: {total_filtered:,} ({100*total_filtered/max(1,total_scanned):.1f}%)  →  "
        f"Verified Saved: {total_saved:,} ({100*total_saved/max(1,total_filtered):.1f}% pass rate)",
        fontsize=12,
        fontweight="bold",
        pad=14,
    )
    ax.set_xlim(10, max(scanned) * 3.5)

    for bars, col in [(b1, "#475569"), (b2, "#1d4ed8"), (b3, "#047857")]:
        for bar in bars:
            w = bar.get_width()
            if w > 0:
                ax.text(w * 1.12, bar.get_y() + bar.get_height() / 2, f"{int(w):,}", va="center", fontsize=8.5, color=col, fontweight="bold")

    ax.legend(loc="lower right", frameon=True, fontsize=9.5)
    fig.tight_layout()
    fig.savefig(charts_dir / "world_filter_funnel.png", dpi=180)
    plt.close(fig)

    # ------------------------------------------------------------------
    # 2. world_vn_category_brand_dist.png
    # ------------------------------------------------------------------
    fig, axes = plt.subplots(1, 3, figsize=(18.5, 6.8), gridspec_kw={"width_ratios": [1.35, 1.15, 0.9]})

    # Panel A: Categories stacked by tier
    tier_order = ["exact_vn_brand", "vn_equivalent", "detector_scene"]
    tier_colors = {"exact_vn_brand": "#ef4444", "vn_equivalent": "#3b82f6", "detector_scene": "#10b981"}
    tier_names = {"exact_vn_brand": "Exact VN Brand", "vn_equivalent": "VN Packaging Equiv.", "detector_scene": "Detector Scene (BBox)"}
    cat_counts = Counter(r["vn_category"] for r in recs)
    cats_sorted = [c for c, _ in cat_counts.most_common()]
    cat_tier = {t: [sum(1 for r in recs if r["vn_category"] == c and r["vn_tier"] == t) for c in cats_sorted] for t in tier_order}

    y_cat = np.arange(len(cats_sorted))
    left = np.zeros(len(cats_sorted))
    for t in tier_order:
        vals = np.array(cat_tier[t])
        axes[0].barh(y_cat, vals, left=left, color=tier_colors[t], label=tier_names[t])
        left += vals
    for i, tot in enumerate(left):
        axes[0].text(tot + 6, i, f"{int(tot)}", va="center", fontsize=8.5, fontweight="bold")
    axes[0].set_yticks(y_cat)
    axes[0].set_yticklabels([c.replace("_", " ").title() for c in cats_sorted], fontsize=9)
    axes[0].invert_yaxis()
    axes[0].set_xlim(0, max(left) * 1.16)
    axes[0].set_xlabel("Verified Images", fontsize=10, fontweight="bold")
    axes[0].set_title("A. VN Tạp Hóa Category Breakdown by Tier", fontsize=11, fontweight="bold")
    axes[0].legend(loc="lower right", fontsize=8.5)

    # Panel B: Top 18 exact VN brands
    brand_counts = Counter(r["brand"] for r in recs if r["vn_tier"] == "exact_vn_brand").most_common(18)
    b_names = [b for b, _ in brand_counts]
    b_vals = [v for _, v in brand_counts]
    y_b = np.arange(len(b_names))
    axes[1].barh(y_b, b_vals, color="#f97316")
    for i, v in enumerate(b_vals):
        axes[1].text(v + 0.4, i, str(v), va="center", fontsize=8.5, fontweight="bold")
    axes[1].set_yticks(y_b)
    axes[1].set_yticklabels(b_names, fontsize=9)
    axes[1].invert_yaxis()
    axes[1].set_xlim(0, max(b_vals) * 1.18)
    axes[1].set_xlabel("Verified Images", fontsize=10, fontweight="bold")
    axes[1].set_title("B. Top 18 Global Brands Ubiquitous in VN", fontsize=11, fontweight="bold")

    # Panel C: Filter tier share donut
    tier_totals = [sum(1 for r in recs if r["vn_tier"] == t) for t in tier_order]
    wedges, texts, autotexts = axes[2].pie(
        tier_totals,
        labels=[f"{tier_names[t]}\n({v:,})" for t, v in zip(tier_order, tier_totals)],
        colors=[tier_colors[t] for t in tier_order],
        autopct="%1.1f%%",
        startangle=140,
        pctdistance=0.72,
        wedgeprops={"width": 0.48, "edgecolor": "white", "linewidth": 2},
        textprops={"fontsize": 9},
    )
    for at in autotexts:
        at.set_fontweight("bold")
        at.set_color("white")
    axes[2].set_title(f"C. Filter Tier Mix\n(Total: {len(recs):,} Images)", fontsize=11, fontweight="bold")

    fig.suptitle("VN-Market Filtered Global Dataset: Categories, Global Brands & Tiers", fontsize=13.5, fontweight="bold", y=1.01)
    fig.tight_layout()
    fig.savefig(charts_dir / "world_vn_category_brand_dist.png", dpi=180, bbox_inches="tight")
    plt.close(fig)

    # ------------------------------------------------------------------
    # 3. world_resolution_bbox_stats.png
    # ------------------------------------------------------------------
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))

    # Panel A: Width vs Height by source
    palette = sns.color_palette("tab10", len(ordered_srcs))
    short_names = {
        "openfoodfacts_global_sea": "OFF/OBF/OPF",
        "freiburg_groceries": "Freiburg",
        "grocery_store_packaged": "GroceryStore",
        "rpc_checkout_crops": "RPC Crops",
        "rpc_checkout_scenes": "RPC Scenes",
        "sku110k_shelves": "SKU-110K",
    }
    for s, col in zip(ordered_srcs, palette):
        sub = [r for r in recs if r["source"] == s]
        if sub:
            axes[0, 0].scatter(
                [r["width"] for r in sub],
                [r["height"] for r in sub],
                s=14,
                alpha=0.55,
                color=col,
                label=f"{short_names[s]} (n={len(sub)})",
            )
    axes[0, 0].set_xlabel("Width (px)", fontweight="bold")
    axes[0, 0].set_ylabel("Height (px)", fontweight="bold")
    axes[0, 0].set_title("A. Saved Image Resolution by Source (max 1280px cap)", fontweight="bold")
    axes[0, 0].legend(fontsize=8, loc="lower right", frameon=True)

    # Panel B: Aspect Ratio distribution
    ar_crops = [r["aspect_ratio"] for r in recs if not r["has_bbox"]]
    ar_scenes = [r["aspect_ratio"] for r in recs if r["has_bbox"]]
    bins_ar = np.linspace(0.2, 2.5, 36)
    axes[0, 1].hist(ar_crops, bins=bins_ar, alpha=0.65, color="#3b82f6", label=f"Embedder Crops (n={len(ar_crops)}, med={np.median(ar_crops):.2f})")
    axes[0, 1].hist(ar_scenes, bins=bins_ar, alpha=0.75, color="#10b981", label=f"Detector Scenes (n={len(ar_scenes)}, med={np.median(ar_scenes):.2f})")
    axes[0, 1].axvline(1.0, color="#334155", linestyle="--", linewidth=1.2, label="Square (1:1)")
    axes[0, 1].set_xlabel("Aspect Ratio (Width / Height)", fontweight="bold")
    axes[0, 1].set_ylabel("Image Count", fontweight="bold")
    axes[0, 1].set_title("B. Aspect Ratio Distribution (Crops vs Detector Scenes)", fontweight="bold")
    axes[0, 1].legend(fontsize=8.5)

    # Panel C: BBoxes per detector scene
    rpc_bbs = [r["num_bboxes"] for r in recs if r["source"] == "rpc_checkout_scenes"]
    sku_bbs = [r["num_bboxes"] for r in recs if r["source"] == "sku110k_shelves"]
    axes[1, 0].hist(rpc_bbs, bins=range(1, 15), alpha=0.8, color="#f59e0b", label=f"RPC Checkout (mean={np.mean(rpc_bbs):.1f}, total={sum(rpc_bbs):,})")
    ax_twin = axes[1, 0].twinx()
    ax_twin.hist(sku_bbs, bins=25, alpha=0.55, color="#8b5cf6", label=f"SKU-110K Shelves (mean={np.mean(sku_bbs):.1f}, total={sum(sku_bbs):,})")
    axes[1, 0].set_xlabel("Bounding Boxes per Scene", fontweight="bold")
    axes[1, 0].set_ylabel("RPC Scene Count", color="#b45309", fontweight="bold")
    ax_twin.set_ylabel("SKU-110K Scene Count", color="#6d28d9", fontweight="bold")
    axes[1, 0].set_title("C. Object Density per Detector Scene (RPC vs SKU-110K)", fontweight="bold")
    h1, l1 = axes[1, 0].get_legend_handles_labels()
    h2, l2 = ax_twin.get_legend_handles_labels()
    axes[1, 0].legend(h1 + h2, l1 + l2, fontsize=8.5, loc="upper right")

    # Panel D: Normalized BBox area (log10)
    rpc_areas = [a for r in recs if r["source"] == "rpc_checkout_scenes" for a in r["bbox_areas_norm"] if a > 0]
    sku_areas = [a for r in recs if r["source"] == "sku110k_shelves" for a in r["bbox_areas_norm"] if a > 0]
    axes[1, 1].hist(np.log10(sku_areas), bins=40, density=True, alpha=0.6, color="#8b5cf6", label=f"SKU-110K Shelves (med={100*np.median(sku_areas):.2f}% img area)")
    axes[1, 1].hist(np.log10(rpc_areas), bins=40, density=True, alpha=0.75, color="#f59e0b", label=f"RPC Checkout (med={100*np.median(rpc_areas):.2f}% img area)")
    axes[1, 1].set_xlabel("log10(Normalized BBox Area)", fontweight="bold")
    axes[1, 1].set_ylabel("Density", fontweight="bold")
    axes[1, 1].set_title("D. Relative Object Scale (Checkout Counter vs Dense Shelf)", fontweight="bold")
    axes[1, 1].legend(fontsize=8.5)

    fig.suptitle("Image Quality, Resolution & Bounding Box Geometry Statistics", fontsize=13.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(charts_dir / "world_resolution_bbox_stats.png", dpi=180, bbox_inches="tight")
    plt.close(fig)

    # ------------------------------------------------------------------
    # 4. world_filtered_samples_grid.png
    # ------------------------------------------------------------------
    row_specs = [
        ("OpenFoodFacts\n(Exact VN Brands)", [r for r in recs if r["source"] == "openfoodfacts_global_sea" and r["vn_tier"] == "exact_vn_brand"]),
        ("RPC Checkout\n(Asian Single Crops)", [r for r in recs if r["source"] == "rpc_checkout_crops"]),
        ("Freiburg & GroceryStore\n(Packaged Equiv.)", [r for r in recs if r["source"] in ("freiburg_groceries", "grocery_store_packaged")]),
        ("RPC Checkout Scenes\n(YOLO BBoxes)", [r for r in recs if r["source"] == "rpc_checkout_scenes"]),
        ("SKU-110K Shelves\n(YOLO BBoxes)", [r for r in recs if r["source"] == "sku110k_shelves"]),
    ]

    ncols = 5
    nrows = len(row_specs)
    fig, axes = plt.subplots(nrows, ncols, figsize=(16, 15.5))
    rng = np.random.default_rng(42)

    for r_idx, (row_title, pool) in enumerate(row_specs):
        # Pick diverse brands/categories across the row
        seen_b: set[str] = set()
        chosen: list[dict[str, Any]] = []
        indices = rng.permutation(len(pool))
        for i in indices:
            cand = pool[int(i)]
            key = cand["brand"] if r_idx < 3 else cand["id"]
            if key not in seen_b:
                seen_b.add(key)
                chosen.append(cand)
            if len(chosen) >= ncols:
                break
        while len(chosen) < ncols and pool:
            chosen.append(pool[len(chosen) % len(pool)])

        for c_idx in range(ncols):
            ax = axes[r_idx, c_idx]
            ax.set_xticks([])
            ax.set_yticks([])
            if c_idx == 0:
                ax.set_ylabel(row_title, fontsize=9.5, fontweight="bold", labelpad=8)
            rec = chosen[c_idx]
            img = Image.open(out_dir / rec["rel_path"]).convert("RGB")
            ax.imshow(img)
            w, h = img.size

            if rec["has_bbox"] and rec["label_path"]:
                lbl_lines = (out_dir / rec["label_path"]).read_text(encoding="utf-8").splitlines()
                box_color = "#22c55e" if rec["source"] == "rpc_checkout_scenes" else "#06b6d4"
                lw = 1.6 if rec["source"] == "rpc_checkout_scenes" else 0.75
                for ln in lbl_lines:
                    parts = ln.split()
                    if len(parts) == 5:
                        _, cx, cy, bw, bh = [float(x) for x in parts]
                        rx = (cx - bw / 2.0) * w
                        ry = (cy - bh / 2.0) * h
                        rect = patches.Rectangle((rx, ry), bw * w, bh * h, linewidth=lw, edgecolor=box_color, facecolor="none")
                        ax.add_patch(rect)
                caption = f"{rec['num_bboxes']} boxes | {w}×{h}"
            else:
                lbl = rec["brand"][:22]
                cat = rec["vn_category"].replace("_", " ")[:20]
                caption = f"{lbl}\n[{cat}]"
            ax.set_title(caption, fontsize=8.2, pad=3)

    fig.suptitle("Visual Contact Sheet: Real Extracted Samples Across All 5 Global Sources (with YOLO BBoxes)", fontsize=13.5, fontweight="bold", y=0.995)
    fig.tight_layout(rect=[0, 0, 1, 0.985])
    fig.savefig(charts_dir / "world_filtered_samples_grid.png", dpi=160, bbox_inches="tight")
    plt.close(fig)

    print(f"Generated 4 EDA charts in {charts_dir}")
    return {"total_records": len(recs), "charts_dir": str(charts_dir)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Mine and filter global retail datasets for VN tap hoa market.")
    parser.add_argument("--taxonomy", type=Path, default=TAXONOMY_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--charts-dir", type=Path, default=REPO_ROOT / "ml" / "reports" / "charts" / "world_filtered")
    parser.add_argument("--eda-only", action="store_true", help="Skip mining and only regenerate EDA charts from existing cache.")
    parser.add_argument("--off-brands", type=int, default=750)
    parser.add_argument("--off-sea", type=int, default=350)
    parser.add_argument("--rpc-crops", type=int, default=650)
    parser.add_argument("--rpc-scenes", type=int, default=350)
    parser.add_argument("--sku110k-scenes", type=int, default=350)
    parser.add_argument("--freiburg-crops", type=int, default=600)
    parser.add_argument("--grocery-store-crops", type=int, default=250)
    args = parser.parse_args()

    if not args.eda_only:
        targets = {
            "off_brands": args.off_brands,
            "off_sea": args.off_sea,
            "rpc_crops": args.rpc_crops,
            "rpc_scenes": args.rpc_scenes,
            "sku110k_scenes": args.sku110k_scenes,
            "freiburg_crops": args.freiburg_crops,
            "grocery_store_crops": args.grocery_store_crops,
        }
        pipeline = WorldVNMiningPipeline(args.taxonomy, args.out_dir, targets)
        pipeline.run()

    generate_eda_charts(args.out_dir, args.charts_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
