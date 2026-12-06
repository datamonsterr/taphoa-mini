#!/usr/bin/env python3
"""Multi-source retail/grocery dataset discovery and download script.

Discovers retail, shelf detection, checkout, and Vietnamese packaged-goods datasets
across HuggingFace Hub, GitHub, and the OpenFoodFacts Vietnam API, and downloads
reproducible representative splits/samples into gitignored `ml/.cache/hf_open/`.

Usage:
    ml/.venv/bin/python ml/scripts/fetch_hf_open_datasets.py --all
    ml/.venv/bin/python ml/scripts/fetch_hf_open_datasets.py --datasets sku110k,rpc,openfoodfacts_vn
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import requests
from datasets import load_dataset
from huggingface_hub import HfApi, hf_hub_download
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_DIR = REPO_ROOT / "ml" / ".cache" / "hf_open"
OFF_USER_AGENT = "TaphoaMini-ML-EDA/1.0 (https://github.com/datamonsterr/taphoa-mini)"

HF_SEARCH_QUERIES = [
    ("grocery", "task_categories:object-detection"),
    ("retail", "task_categories:object-detection"),
    ("shelf", "task_categories:object-detection"),
    ("sku110k", None),
    ("retail-product-checkout", None),
    ("grocery", "modality:image"),
    ("supermarket", "modality:image"),
    ("openfoodfacts", "modality:image"),
    ("vietnam", "modality:image"),
]

VN_TAPHOA_BRAND_QUERIES = [
    "vinamilk",
    "th true milk",
    "hao hao",
    "acecook",
    "omachi",
    "chin-su",
    "nam ngu",
    "sting",
    "milo",
    "oishi",
    "coca-cola",
    "pepsi",
    "trung nguyen",
    "nescafe",
    "red bull",
    "lavie",
    "aquafina",
    "choco pie",
    "cosy",
    "knorr",
]


def save_resized_jpeg(img: Image.Image, dest: Path, max_side: int = 1024) -> None:
    """Save a PIL image as RGB JPEG capped at max_side for compact local caching."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    rgb = img.convert("RGB")
    if max(rgb.size) > max_side:
        rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    rgb.save(dest, format="JPEG", quality=88)


def discover_hf_catalog(cache_dir: Path) -> Path:
    """Query HuggingFace Hub for retail/grocery/shelf/VN vision datasets."""
    print("[discover] Querying HuggingFace Hub...")
    api = HfApi()
    seen: dict[str, dict[str, Any]] = {}
    for query, flt in HF_SEARCH_QUERIES:
        kwargs: dict[str, Any] = {"search": query, "sort": "downloads", "limit": 12}
        if flt:
            kwargs["filter"] = flt
        try:
            for ds in api.list_datasets(**kwargs):
                if ds.id in seen:
                    continue
                tags = list(ds.tags or [])
                licenses = [t.split(":", 1)[1] for t in tags if t.startswith("license:")]
                tasks = [t.split(":", 1)[1] for t in tags if t.startswith("task_categories:")]
                sizes = [t.split(":", 1)[1] for t in tags if t.startswith("size_categories:")]
                modalities = [t.split(":", 1)[1] for t in tags if t.startswith("modality:")]
                seen[ds.id] = {
                    "id": ds.id,
                    "downloads": ds.downloads or 0,
                    "likes": ds.likes or 0,
                    "gated": bool(ds.gated),
                    "licenses": licenses,
                    "tasks": tasks,
                    "size_categories": sizes,
                    "modalities": modalities,
                    "matched_query": f"{query} ({flt or 'any'})",
                }
        except Exception as exc:
            print(f"  [warn] HF query {query!r} failed: {exc}")

    out_path = cache_dir / "discovery_catalog.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    catalog = sorted(seen.values(), key=lambda x: x["downloads"], reverse=True)
    out_path.write_text(json.dumps({"count": len(catalog), "datasets": catalog}, indent=2))
    print(f"[discover] Saved {len(catalog)} HF datasets to {out_path}")
    return out_path


def fetch_sku110k(cache_dir: Path, max_samples: int = 300, save_images: int = 24, force: bool = False) -> None:
    """Stream representative validation split from finedet/sku110k."""
    out_dir = cache_dir / "sku110k"
    ann_path = out_dir / "annotations.json"
    if ann_path.exists() and not force:
        print(f"[sku110k] Already cached at {out_dir}; skipping.")
        return

    print(f"[sku110k] Streaming up to {max_samples} validation images from finedet/sku110k...")
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("README.md", "categories.csv"):
        try:
            local = hf_hub_download("finedet/sku110k", fname, repo_type="dataset")
            shutil.copy2(local, out_dir / fname)
        except Exception as exc:
            print(f"  [warn] Could not fetch {fname}: {exc}")

    ds = load_dataset("finedet/sku110k", split="validation", streaming=True)
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(ds):
        if idx >= max_samples:
            break
        img: Image.Image = row["image"]
        w = int(row.get("width") or img.width)
        h = int(row.get("height") or img.height)
        objects = row.get("objects") or {}
        bboxes = objects.get("bbox") or []
        cats = objects.get("category") or [0] * len(bboxes)

        sample_rel = None
        if idx < save_images:
            sample_rel = f"samples/sku110k_{idx:04d}.jpg"
            save_resized_jpeg(img, out_dir / sample_rel, max_side=1024)

        records.append({
            "index": idx,
            "width": w,
            "height": h,
            "num_bboxes": len(bboxes),
            "bboxes": [[round(float(c), 2) for c in b] for b in bboxes],
            "categories": [int(c) for c in cats],
            "sample_image": sample_rel,
        })
        if (idx + 1) % 50 == 0:
            print(f"  [sku110k] processed {idx + 1} images...")

    payload = {
        "source": "https://huggingface.co/datasets/finedet/sku110k",
        "license": "CC-BY-NC-2.0",
        "split": "validation",
        "total_full_dataset_images": 11762,
        "sampled_images": len(records),
        "records": records,
    }
    ann_path.write_text(json.dumps(payload))
    print(f"[sku110k] Saved {len(records)} annotated records to {ann_path}")


def fetch_rpc(cache_dir: Path, max_samples: int = 400, save_images: int = 24, force: bool = False) -> None:
    """Stream representative validation split from finedet/rpc (Retail Product Checkout)."""
    out_dir = cache_dir / "rpc"
    ann_path = out_dir / "annotations.json"
    if ann_path.exists() and not force:
        print(f"[rpc] Already cached at {out_dir}; skipping.")
        return

    print(f"[rpc] Streaming up to {max_samples} validation images from finedet/rpc...")
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("README.md", "categories.csv"):
        try:
            local = hf_hub_download("finedet/rpc", fname, repo_type="dataset")
            shutil.copy2(local, out_dir / fname)
        except Exception as exc:
            print(f"  [warn] Could not fetch {fname}: {exc}")

    ds = load_dataset("finedet/rpc", split="validation", streaming=True)
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(ds):
        if idx >= max_samples:
            break
        img: Image.Image = row["image"]
        w = int(row.get("width") or img.width)
        h = int(row.get("height") or img.height)
        objects = row.get("objects") or {}
        bboxes = objects.get("bbox") or []
        cats = objects.get("category") or []

        sample_rel = None
        if idx < save_images:
            sample_rel = f"samples/rpc_{idx:04d}.jpg"
            save_resized_jpeg(img, out_dir / sample_rel, max_side=1024)

        records.append({
            "index": idx,
            "width": w,
            "height": h,
            "num_bboxes": len(bboxes),
            "bboxes": [[round(float(c), 2) for c in b] for b in bboxes],
            "categories": [int(c) for c in cats],
            "sample_image": sample_rel,
        })
        if (idx + 1) % 100 == 0:
            print(f"  [rpc] processed {idx + 1} images...")

    payload = {
        "source": "https://huggingface.co/datasets/finedet/rpc",
        "license": "CC-BY-NC-SA-4.0",
        "split": "validation",
        "total_full_dataset_images": 30000,
        "sampled_images": len(records),
        "records": records,
    }
    ann_path.write_text(json.dumps(payload))
    print(f"[rpc] Saved {len(records)} annotated records to {ann_path}")


def fetch_norwegian_grocery(cache_dir: Path, save_shelf_images: int = 16, save_ref_images: int = 16, force: bool = False) -> None:
    """Download full COCO annotations + metadata + sample shelf & multi-view ref images from valiantlynxz/norwegian-grocery."""
    out_dir = cache_dir / "norwegian_grocery"
    ann_dest = out_dir / "annotations.json"
    if ann_dest.exists() and not force:
        print(f"[norwegian_grocery] Already cached at {out_dir}; skipping.")
        return

    print("[norwegian_grocery] Downloading COCO annotations, metadata, and sample images...")
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_id = "valiantlynxz/norwegian-grocery"

    for remote, local_name in (
        ("train/annotations.json", "annotations.json"),
        ("NM_NGD_product_images/metadata.json", "product_metadata.json"),
        ("README.md", "README.md"),
    ):
        try:
            p = hf_hub_download(repo_id, remote, repo_type="dataset")
            shutil.copy2(p, out_dir / local_name)
        except Exception as exc:
            print(f"  [warn] Could not fetch {remote}: {exc}")

    # Sample shelf images
    ann = json.loads(ann_dest.read_text())
    images = ann.get("images", [])
    step = max(1, len(images) // save_shelf_images)
    shelf_downloaded = 0
    for img_meta in images[::step][:save_shelf_images]:
        fname = img_meta["file_name"]
        try:
            p = hf_hub_download(repo_id, f"train/images/{fname}", repo_type="dataset")
            with Image.open(p) as im:
                save_resized_jpeg(im, out_dir / "samples_shelf" / Path(fname).name, max_side=1024)
            shelf_downloaded += 1
        except Exception as exc:
            print(f"  [warn] shelf image {fname} failed: {exc}")

    # Sample multi-view product reference images
    api = HfApi()
    info = api.dataset_info(repo_id)
    ref_fronts = [
        s.rfilename for s in (info.siblings or [])
        if s.rfilename.startswith("NM_NGD_product_images/") and s.rfilename.endswith("/front.jpg")
    ]
    ref_dir = out_dir / "samples_ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref_downloaded = 0
    for remote in ref_fronts[:save_ref_images]:
        sku_code = Path(remote).parent.name
        try:
            p = hf_hub_download(repo_id, remote, repo_type="dataset")
            shutil.copy2(p, ref_dir / f"{sku_code}_front.jpg")
            ref_downloaded += 1
        except Exception as exc:
            print(f"  [warn] ref image {remote} failed: {exc}")

    print(f"[norwegian_grocery] Cached full COCO ({len(images)} imgs, {len(ann.get('annotations', []))} bboxes), "
          f"{shelf_downloaded} shelf samples, {ref_downloaded} ref samples.")


def fetch_grocery_store(cache_dir: Path, force: bool = False) -> None:
    """Shallow-clone marcusklasson/GroceryStoreDataset (MIT license, ~118 MB)."""
    out_dir = cache_dir / "grocery_store"
    if (out_dir / "dataset" / "classes.csv").exists() and not force:
        print(f"[grocery_store] Already cached at {out_dir}; skipping.")
        return

    if out_dir.exists():
        shutil.rmtree(out_dir)

    print("[grocery_store] Cloning marcusklasson/GroceryStoreDataset (shallow, MIT license)...")
    subprocess.run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "https://github.com/marcusklasson/GroceryStoreDataset.git",
            str(out_dir),
        ],
        check=True,
    )
    # Remove .git to save space in cache
    git_dir = out_dir / ".git"
    if git_dir.exists():
        shutil.rmtree(git_dir)
    print(f"[grocery_store] Cached at {out_dir}")


def _off_get_json(session: requests.Session, url: str, params: dict[str, Any], retries: int = 5) -> dict[str, Any]:
    for attempt in range(retries):
        try:
            resp = session.get(url, params=params, timeout=25)
            if resp.status_code in (429, 502, 503, 504):
                wait = 4.0 * (attempt + 1)
                print(f"  [backoff] HTTP {resp.status_code} on {url}, sleeping {wait:.0f}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                raise
            if attempt == retries - 1:
                raise
            time.sleep(3.0 * (attempt + 1))
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(3.0 * (attempt + 1))
    return {}


def fetch_openfoodfacts_vn(cache_dir: Path, max_pages: int = 10, max_images: int = 80, force: bool = False) -> None:
    """Fetch Vietnam catalog metadata & sample product front images from OpenFoodFacts VN API."""
    out_dir = cache_dir / "openfoodfacts_vn"
    catalog_path = out_dir / "vn_products.json"
    if catalog_path.exists() and not force:
        print(f"[openfoodfacts_vn] Already cached at {out_dir}; skipping.")
        return

    out_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update({"User-Agent": OFF_USER_AGENT})

    base_url = "https://vn.openfoodfacts.org/api/v2/search"
    fields = "code,product_name,product_name_vi,brands,categories_tags,countries_tags,image_front_url,image_front_small_url,image_url,quantity"

    print("[openfoodfacts_vn] Paginating vn.openfoodfacts.org (countries_tags_en=vietnam, up to 10 unauthenticated pages)...")
    products: list[dict[str, Any]] = []
    total_count = 0
    for page in range(1, max_pages + 1):
        try:
            data = _off_get_json(
                session,
                base_url,
                {
                    "countries_tags_en": "vietnam",
                    "page_size": 100,
                    "page": page,
                    "fields": fields,
                },
            )
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                print(f"  [info] Stopped pagination at page {page} (unauthenticated API cap).")
                break
            print(f"  [warn] Page {page} failed ({exc}); stopping pagination with {len(products)} products.")
            break
        if page == 1:
            total_count = int(data.get("count", 0))
        batch = data.get("products") or []
        if not batch:
            break
        products.extend(batch)
        if len(products) >= total_count:
            break
        time.sleep(1.2)

    # Probe coverage for top 20 iconic Vietnamese tạp hóa brands on world.openfoodfacts.org
    print("[openfoodfacts_vn] Probing top 20 VN tạp hóa brands on OpenFoodFacts...")
    brand_coverage: list[dict[str, Any]] = []
    for brand in VN_TAPHOA_BRAND_QUERIES:
        try:
            res = _off_get_json(
                session,
                "https://world.openfoodfacts.org/api/v2/search",
                {
                    "brands_tags": brand.replace(" ", "-"),
                    "page_size": 20,
                    "fields": "code,product_name,brands,image_front_url,countries_tags",
                },
            )
            prods = res.get("products") or []
            if int(res.get("count", 0)) == 0:
                res = _off_get_json(
                    session,
                    "https://world.openfoodfacts.org/cgi/search.pl",
                    {
                        "search_terms": brand,
                        "search_simple": 1,
                        "action": "process",
                        "json": 1,
                        "page_size": 20,
                        "fields": "code,product_name,brands,image_front_url,countries_tags",
                    },
                )
                prods = res.get("products") or []
            with_img = sum(1 for p in prods if p.get("image_front_url"))
            vn_barcode = sum(1 for p in prods if str(p.get("code", "")).startswith("893"))
            brand_coverage.append({
                "brand_query": brand,
                "total_hits": int(res.get("count", 0)),
                "top20_with_front_img": with_img,
                "top20_gs1_893_vn": vn_barcode,
                "sample_front_url": next((p.get("image_front_url") for p in prods if p.get("image_front_url")), None),
            })
        except Exception as exc:
            brand_coverage.append({"brand_query": brand, "error": str(exc)})
        time.sleep(1.2)

    # Download sample front images (prioritizing GS1 893 Vietnam-manufactured SKUs)
    print(f"[openfoodfacts_vn] Downloading up to {max_images} sample VN product images...")
    img_dir = out_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)

    candidates = [p for p in products if p.get("image_front_url")]
    candidates.sort(key=lambda p: (0 if str(p.get("code", "")).startswith("893") else 1))

    downloaded_images: list[dict[str, Any]] = []
    for prod in candidates:
        if len(downloaded_images) >= max_images:
            break
        code = str(prod.get("code") or "").strip()
        url = prod.get("image_front_url")
        if not code or not url:
            continue
        dest = img_dir / f"{code}.jpg"
        try:
            r = session.get(url, timeout=15)
            r.raise_for_status()
            dest.write_bytes(r.content)
            with Image.open(dest) as im:
                w, h = im.size
            downloaded_images.append({
                "code": code,
                "is_gs1_893": code.startswith("893"),
                "product_name": prod.get("product_name_vi") or prod.get("product_name") or "",
                "brands": prod.get("brands") or "",
                "categories_tags": prod.get("categories_tags") or [],
                "width": w,
                "height": h,
                "file": f"images/{code}.jpg",
            })
        except Exception:
            if dest.exists():
                dest.unlink()
        time.sleep(0.15)

    payload = {
        "source": "https://vn.openfoodfacts.org/api/v2/search",
        "license": "ODbL-1.0 (data) / CC-BY-SA-3.0 (images)",
        "total_vn_tagged_count": total_count,
        "fetched_products_count": len(products),
        "products": products,
        "vn_brand_coverage": brand_coverage,
        "downloaded_images": downloaded_images,
    }
    catalog_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"[openfoodfacts_vn] Saved {len(products)} VN products, {len(brand_coverage)} brand probes, "
          f"{len(downloaded_images)} downloaded front images.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch HuggingFace and open retail datasets for EDA.")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--all", action="store_true", help="Run discovery and fetch all 5 datasets.")
    parser.add_argument("--discover", action="store_true", help="Run HuggingFace Hub discovery catalog.")
    parser.add_argument(
        "--datasets",
        type=str,
        default="",
        help="Comma-separated subset: sku110k,rpc,norwegian_grocery,grocery_store,openfoodfacts_vn",
    )
    parser.add_argument("--force", action="store_true", help="Re-download even if cached.")
    args = parser.parse_args()

    cache_dir: Path = args.cache_dir
    cache_dir.mkdir(parents=True, exist_ok=True)

    selected = set(d.strip() for d in args.datasets.split(",") if d.strip())
    if args.all or (not args.discover and not selected):
        args.discover = True
        selected = {"sku110k", "rpc", "norwegian_grocery", "grocery_store", "openfoodfacts_vn"}

    if args.discover:
        discover_hf_catalog(cache_dir)

    dispatch = {
        "sku110k": lambda: fetch_sku110k(cache_dir, force=args.force),
        "rpc": lambda: fetch_rpc(cache_dir, force=args.force),
        "norwegian_grocery": lambda: fetch_norwegian_grocery(cache_dir, force=args.force),
        "grocery_store": lambda: fetch_grocery_store(cache_dir, force=args.force),
        "openfoodfacts_vn": lambda: fetch_openfoodfacts_vn(cache_dir, force=args.force),
    }

    for name in ("sku110k", "rpc", "norwegian_grocery", "grocery_store", "openfoodfacts_vn"):
        if name in selected:
            dispatch[name]()

    # Print final cache footprint
    total_bytes = sum(p.stat().st_size for p in cache_dir.rglob("*") if p.is_file())
    print(f"\n[done] Total cache size in {cache_dir}: {total_bytes / (1024 * 1024):.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
