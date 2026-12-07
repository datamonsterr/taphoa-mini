#!/usr/bin/env python3
"""Assemble the unified best-fit 100-SKU Vietnamese tap hoa dataset (Wave 2 / Epic #481).

Produces a deterministic, leakage-free dataset in ml/.cache/final_dataset/
(backed by /home/dat/.cache/taphoa-ml/final_dataset/) following:
  - ml/reports/model_techniques_research.md (§4.1)
  - ml/reports/eda_world_filtered.md (§6)

Structure:
  final_dataset/
  ├── sku_splits.json                 # 85 Seen SKUs vs 15 Held-Out Open-Set SKUs
  ├── build_summary.json              # Full counts, bbox stats, source composition
  ├── detector/                       # YOLO format (class 0 = product) + multiclass D4
  │   ├── images/{train,val,test,openset_test}/
  │   ├── labels/{train,val,test,openset_test}/
  │   ├── multiclass/{images,labels}/{train,val,test}/
  │   ├── stage2_{train,val,test}.txt # VN synth + RPC only (drops SKU-110K)
  │   ├── data_stage1.yaml            # Full joint train: VN synth + RPC + SKU-110K
  │   ├── data_stage2.yaml            # Checkout-focused fine-tune: VN synth + RPC
  │   ├── data_openset_test.yaml      # Open-set recall eval on 15 unseen VN SKUs
  │   └── data_multiclass.yaml        # 85-class VN synthetic split (ablation D4)
  └── embedder/
      ├── crops/                      # Extracted training crops for 85 Seen SKUs
      ├── world_crops -> .../world_vn_filtered/embedder_crops
      ├── train_manifest.jsonl        # Weighted multi-tier training manifest
      ├── a1_seen/
      │   ├── manifest.json           # Strict embed_accuracy.rs compatible (85 Seen)
      │   └── metadata.json           # lookalike_group, split, category metadata
      └── a1_openset/
          ├── manifest.json           # Strict embed_accuracy.rs compatible (15 Open-Set)
          └── openset_eval.json       # Open-set + unknown_queries for AUROC eval
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import synthesize_dataset as synth  # noqa: E402

# Core Vietnamese look-alike families that MUST stay in the 85 Seen SKUs
# so hard-negative mining and look-alike evaluation cover the hardest pairs.
CORE_SEEN_LOOKALIKE_GROUPS = {
    "cocacola_cans",
    "pepsi_cans",
    "energy_drinks_can",
    "energy_drinks_bottle",
    "vinamilk_cartons",
    "th_true_milk_cartons",
    "haohao_noodles",
    "omachi_noodles",
    "fish_sauce_bottles",
    "chili_sauce_bottles",
    "soy_sauce_bottles",
    "c2_tea_bottles",
    "lays_chips",
    "oishi_snacks",
    "oreo_biscuits",
}


def _safe_symlink(src: Path, dst: Path, relative: bool = False) -> None:
    """Create a symlink dst -> src (replacing any existing file/link)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    target = os.path.relpath(src.resolve(), dst.parent.resolve()) if relative else str(src.resolve())
    os.symlink(target, dst)


def _norm_brand(brand: str) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in brand.lower()).split())


def select_sku_splits(
    skus_meta: list[dict[str, Any]],
    num_openset: int,
    seed: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically split SKUs into Seen (default 85) and Held-Out Open-Set (default 15).

    Stratifies Open-Set across categories, prefers SKUs with real reference photos,
    and preserves CORE_SEEN_LOOKALIKE_GROUPS inside the Seen split.
    """
    if num_openset <= 0 or num_openset >= len(skus_meta):
        raise ValueError(f"Invalid num_openset={num_openset} for {len(skus_meta)} total SKUs")

    rng = random.Random(seed)
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sku in skus_meta:
        by_cat[str(sku.get("category", "general"))].append(sku)

    categories = sorted(by_cat.keys())
    base_quota = num_openset // len(categories)
    rem = num_openset % len(categories)

    openset_ids: set[str] = set()
    for idx, cat in enumerate(categories):
        quota = base_quota + (1 if idx < rem else 0)
        cat_skus = list(by_cat[cat])
        rng.shuffle(cat_skus)

        # Rank candidates: prefer non-core lookalike groups AND SKUs with real images
        def _priority(s: dict[str, Any]) -> tuple[int, int, str]:
            in_core = 1 if str(s.get("lookalike_group", "")) in CORE_SEEN_LOOKALIKE_GROUPS else 0
            has_real = 0 if int(s.get("real_count", 0)) > 0 else 1
            return (in_core, has_real, str(s["id"]))

        cat_skus.sort(key=_priority)
        for s in cat_skus[:quota]:
            openset_ids.add(str(s["id"]))

    seen = [s for s in skus_meta if str(s["id"]) not in openset_ids]
    openset = [s for s in skus_meta if str(s["id"]) in openset_ids]
    assert len(seen) + len(openset) == len(skus_meta)
    assert len(openset) == num_openset
    return seen, openset


def _render_synthetic_scenes(
    *,
    split_name: str,
    prefix: str,
    num_scenes: int,
    skus_subset: list[dict[str, Any]],
    sku_to_mc_idx: dict[str, int] | None,
    cutout_cache: dict[str, list[Image.Image]],
    images_dir: Path,
    labels_dir: Path,
    mc_images_dir: Path | None,
    mc_labels_dir: Path | None,
    crop_out_dir: Path | None,
    max_crops_per_sku: int,
    min_items: int,
    max_items: int,
    img_w: int,
    img_h: int,
    max_iou: float,
    lookalike_prob: float,
    rng: np.random.Generator,
    py_rng: random.Random,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Generate synthetic VN checkout scenes and return (scene_records, crop_records)."""
    images_dir.mkdir(parents=True, exist_ok=True)
    labels_dir.mkdir(parents=True, exist_ok=True)
    if mc_images_dir is not None and mc_labels_dir is not None:
        mc_images_dir.mkdir(parents=True, exist_ok=True)
        mc_labels_dir.mkdir(parents=True, exist_ok=True)

    sku_ids = [s["id"] for s in skus_subset if s["id"] in cutout_cache]
    sku_info = {s["id"]: s for s in skus_subset}

    lookalike_groups: dict[str, list[str]] = defaultdict(list)
    for sid in sku_ids:
        grp = str(sku_info[sid].get("lookalike_group") or "")
        if grp:
            lookalike_groups[grp].append(sid)
    valid_groups = [g for g in lookalike_groups.values() if len(g) >= 2]

    sku_queue: list[str] = []

    def next_balanced_sku() -> str:
        nonlocal sku_queue
        if not sku_queue:
            sku_queue = list(sku_ids)
            py_rng.shuffle(sku_queue)
        return sku_queue.pop()

    scene_records: list[dict[str, Any]] = []
    crop_records: list[dict[str, Any]] = []
    crops_per_sku: Counter[str] = Counter()

    for idx in range(num_scenes):
        bg_type = synth.BG_TYPES[int(rng.integers(0, len(synth.BG_TYPES)))]
        bg_np, bg_used = synth.generate_background(bg_type, img_w, img_h, rng, [])
        canvas = Image.fromarray(bg_np, mode="RGB").convert("RGBA")

        n_items = int(rng.integers(min_items, max_items + 1))
        chosen_skus: list[str] = []
        is_lookalike_scene = False
        if valid_groups and n_items >= 2 and rng.random() < lookalike_prob:
            grp = valid_groups[int(rng.integers(0, len(valid_groups)))]
            k = min(len(grp), max(2, min(3, n_items)))
            chosen_skus.extend(py_rng.sample(grp, k))
            is_lookalike_scene = True
        while len(chosen_skus) < n_items:
            chosen_skus.append(next_balanced_sku())

        placed_boxes: list[tuple[int, int, int, int]] = []
        placed_items: list[dict[str, Any]] = []

        for sid in chosen_skus:
            cuts = cutout_cache.get(sid)
            if not cuts:
                continue
            cut = cuts[int(rng.integers(0, len(cuts)))]
            # Vary scale across small/medium/large checkout items
            target_h = int(rng.uniform(0.18, 0.44) * img_h)
            warped = synth.transform_cutout(cut, target_h=target_h, rng=rng)
            cw, ch = warped.size
            if cw >= img_w - 8 or ch >= img_h - 8:
                scale_down = min((img_w - 16) / max(1, cw), (img_h - 16) / max(1, ch))
                warped = warped.resize(
                    (max(20, int(cw * scale_down)), max(20, int(ch * scale_down))),
                    Image.Resampling.LANCZOS,
                )
                cw, ch = warped.size

            placed = False
            for _ in range(30):
                px = int(rng.integers(4, max(5, img_w - cw - 4)))
                py = int(rng.integers(4, max(5, img_h - ch - 4)))
                cand_box = (px, py, px + cw, py + ch)
                if all(
                    synth.compute_iou(cand_box, prev) <= max_iou
                    and synth.overlap_min_ratio(cand_box, prev) <= 0.25
                    for prev in placed_boxes
                ) and not synth.would_exceed_cumulative_occlusion(cand_box, placed_boxes, max_cum_ratio=0.35):
                    synth.paste_with_shadow(canvas, warped, px, py, rng)
                    placed_boxes.append(cand_box)
                    placed_items.append(
                        {
                            "sku_id": sid,
                            "bbox_xyxy": [px, py, px + cw, py + ch],
                            "bbox_xywh": [px, py, cw, ch],
                        }
                    )
                    placed = True
                    break
            if not placed and not placed_items:
                px = max(2, (img_w - cw) // 2)
                py = max(2, (img_h - ch) // 2)
                synth.paste_with_shadow(canvas, warped, px, py, rng)
                placed_boxes.append((px, py, px + cw, py + ch))
                placed_items.append(
                    {
                        "sku_id": sid,
                        "bbox_xyxy": [px, py, px + cw, py + ch],
                        "bbox_xywh": [px, py, cw, ch],
                    }
                )

        lighting = synth.LIGHTING_PRESETS[int(rng.integers(0, len(synth.LIGHTING_PRESETS)))]
        final_rgb_np, cam_stats = synth.apply_camera_conditions(np.asarray(canvas.convert("RGB")), lighting, rng)
        final_img = Image.fromarray(final_rgb_np, mode="RGB")

        stem = f"{prefix}_{idx:04d}"
        img_path = images_dir / f"{stem}.jpg"
        lbl_path = labels_dir / f"{stem}.txt"
        final_img.save(img_path, format="JPEG", quality=85)

        yolo_lines_ag: list[str] = []
        yolo_lines_mc: list[str] = []
        norm_areas: list[float] = []
        for item in placed_items:
            x, y, bw, bh = item["bbox_xywh"]
            cx = max(0.0, min(1.0, (x + bw / 2.0) / img_w))
            cy = max(0.0, min(1.0, (y + bh / 2.0) / img_h))
            nw = max(1e-4, min(1.0, bw / img_w))
            nh = max(1e-4, min(1.0, bh / img_h))
            yolo_lines_ag.append(f"0 {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")
            norm_areas.append(round(nw * nh, 6))
            if sku_to_mc_idx is not None and item["sku_id"] in sku_to_mc_idx:
                yolo_lines_mc.append(f"{sku_to_mc_idx[item['sku_id']]} {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}")

        lbl_path.write_text("\n".join(yolo_lines_ag) + ("\n" if yolo_lines_ag else ""), encoding="utf-8")

        if mc_images_dir is not None and mc_labels_dir is not None:
            _safe_symlink(img_path, mc_images_dir / f"{stem}.jpg", relative=True)
            (mc_labels_dir / f"{stem}.txt").write_text(
                "\n".join(yolo_lines_mc) + ("\n" if yolo_lines_mc else ""), encoding="utf-8"
            )

        # Optionally extract compact augmented crops for embedder training
        if crop_out_dir is not None:
            for item_i, item in enumerate(placed_items):
                sid = item["sku_id"]
                if crops_per_sku[sid] >= max_crops_per_sku:
                    continue
                crop_img = synth.crop_with_padding_rust_exact(final_img, [float(v) for v in item["bbox_xywh"]], 0.08)
                if max(crop_img.width, crop_img.height) > 320:
                    crop_img.thumbnail((320, 320), Image.Resampling.LANCZOS)
                c_dir = crop_out_dir / sid
                c_dir.mkdir(parents=True, exist_ok=True)
                c_path = c_dir / f"{stem}_{item_i:02d}.jpg"
                crop_img.save(c_path, format="JPEG", quality=85)
                crops_per_sku[sid] += 1
                info = sku_info[sid]
                crop_records.append(
                    {
                        "sku_id": sid,
                        "brand": info.get("brand", ""),
                        "lookalike_group": info.get("lookalike_group", ""),
                        "category": info.get("category", ""),
                        "source": "vn_synth_train_crop",
                        "tier": "vn_seen_synth",
                        "weight": 1.0,
                        "abs_path": str(c_path),
                    }
                )

        scene_records.append(
            {
                "stem": stem,
                "split": split_name,
                "source": "vn_synth",
                "image_path": str(img_path),
                "label_path": str(lbl_path),
                "width": img_w,
                "height": img_h,
                "num_bboxes": len(placed_items),
                "bbox_areas_norm": norm_areas,
                "bg_type": bg_used,
                "lighting": cam_stats["lighting"],
                "is_lookalike_scene": is_lookalike_scene,
                "items": placed_items,
            }
        )

    return scene_records, crop_records


def _symlink_world_detector_scenes(
    world_dir: Path,
    detector_dir: Path,
    rpc_counts: tuple[int, int, int],
    sku110k_counts: tuple[int, int, int],
    seed: int,
) -> dict[str, dict[str, list[str]]]:
    """Deterministically split and symlink RPC and SKU-110K scenes into detector/{images,labels}/{split}."""
    manifest_path = world_dir / "manifest.jsonl"
    if not manifest_path.exists():
        return {"rpc": {"train": [], "val": [], "test": []}, "sku110k": {"train": [], "val": [], "test": []}}

    rpc_recs: list[dict[str, Any]] = []
    sku110k_recs: list[dict[str, Any]] = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("vn_tier") != "detector_scene":
            continue
        img_p = world_dir / str(rec.get("rel_path", ""))
        lbl_p = world_dir / str(rec.get("label_path", ""))
        if not img_p.exists() or not lbl_p.exists():
            continue
        rec["_img"] = img_p
        rec["_lbl"] = lbl_p
        if rec.get("source") == "rpc_checkout_scenes":
            rpc_recs.append(rec)
        elif rec.get("source") == "sku110k_shelves":
            sku110k_recs.append(rec)

    rng = random.Random(seed + 101)
    rpc_recs.sort(key=lambda r: str(r["id"]))
    sku110k_recs.sort(key=lambda r: str(r["id"]))
    rng.shuffle(rpc_recs)
    rng.shuffle(sku110k_recs)

    linked: dict[str, dict[str, list[str]]] = {
        "rpc": {"train": [], "val": [], "test": []},
        "sku110k": {"train": [], "val": [], "test": []},
    }

    for tag, recs, counts in (
        ("rpc", rpc_recs, rpc_counts),
        ("sku110k", sku110k_recs, sku110k_counts),
    ):
        n_tr, n_va, n_te = counts
        slices = [
            ("train", recs[:n_tr]),
            ("val", recs[n_tr : n_tr + n_va]),
            ("test", recs[n_tr + n_va : n_tr + n_va + n_te]),
        ]
        for split, subset in slices:
            for rec in subset:
                stem = rec["_img"].stem
                dst_img = detector_dir / "images" / split / rec["_img"].name
                dst_lbl = detector_dir / "labels" / split / f"{stem}.txt"
                _safe_symlink(rec["_img"], dst_img, relative=False)
                _safe_symlink(rec["_lbl"], dst_lbl, relative=False)
                linked[tag][split].append(f"./images/{split}/{rec['_img'].name}")

    return linked


def _build_a1_benchmark(
    *,
    out_dir: Path,
    skus_subset: list[dict[str, Any]],
    refs_dir: Path,
    refs_by_sku: dict[str, list[dict[str, Any]]],
    query_scenes: list[dict[str, Any]],
    max_queries_per_sku: int,
    seed: int,
    unknown_queries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an A1 retrieval benchmark strictly compatible with apps/backend/scripts/embed-accuracy.sh."""
    out_dir.mkdir(parents=True, exist_ok=True)
    enroll_dir = out_dir / "enroll"
    checkout_dir = out_dir / "checkout"
    enroll_dir.mkdir(parents=True, exist_ok=True)
    checkout_dir.mkdir(parents=True, exist_ok=True)

    sku_info = {s["id"]: s for s in skus_subset}
    a1_references: list[dict[str, Any]] = []
    ref_meta: list[dict[str, Any]] = []
    seen_fps: set[str] = set()

    for sku in skus_subset:
        sid = sku["id"]
        sku_enroll_dir = enroll_dir / sid
        sku_enroll_dir.mkdir(parents=True, exist_ok=True)
        for idx, rec in enumerate(refs_by_sku.get(sid, [])):
            src_raw = refs_dir / rec["raw_path"]
            if not src_raw.exists():
                continue
            dst_raw = sku_enroll_dir / f"{idx:02d}.jpg"
            _safe_symlink(src_raw, dst_raw, relative=False)
            fp = synth.exact_pixel_sha256(Image.open(dst_raw))
            if fp in seen_fps:
                dst_raw.unlink(missing_ok=True)
                continue
            seen_fps.add(fp)
            rel_img = f"enroll/{sid}/{idx:02d}.jpg"
            a1_references.append({"product_id": sid, "image": rel_img})
            ref_meta.append(
                {
                    "product_id": sid,
                    "image": rel_img,
                    "brand": sku.get("brand", ""),
                    "category": sku.get("category", ""),
                    "lookalike_group": sku.get("lookalike_group", ""),
                    "source": rec.get("source", ""),
                }
            )

    enrolled_ids = {r["product_id"] for r in a1_references}
    rng = random.Random(seed + 77)
    scenes_shuffled = list(query_scenes)
    rng.shuffle(scenes_shuffled)

    a1_queries: list[dict[str, Any]] = []
    query_meta: list[dict[str, Any]] = []
    per_sku_q: Counter[str] = Counter()

    for sc in scenes_shuffled:
        src_img = Path(sc["image_path"])
        if not src_img.exists():
            continue
        dst_img = checkout_dir / src_img.name
        pil_scene = Image.open(src_img).convert("RGB")
        used_scene = False
        for item in sc["items"]:
            sid = item["sku_id"]
            if sid not in enrolled_ids or per_sku_q[sid] >= max_queries_per_sku:
                continue
            bbox = [float(v) for v in item["bbox_xywh"]]
            crop_rgb = synth.crop_with_padding_rust_exact(pil_scene, bbox, pad_frac=0.08)
            fp = synth.exact_pixel_sha256(crop_rgb)
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            if not used_scene:
                _safe_symlink(src_img, dst_img, relative=True)
                used_scene = True
            rel_img = f"checkout/{src_img.name}"
            a1_queries.append({"product_id": sid, "image": rel_img, "bbox": bbox})
            info = sku_info[sid]
            query_meta.append(
                {
                    "product_id": sid,
                    "image": rel_img,
                    "bbox": bbox,
                    "split": sc["split"],
                    "brand": info.get("brand", ""),
                    "category": info.get("category", ""),
                    "lookalike_group": info.get("lookalike_group", ""),
                }
            )
            per_sku_q[sid] += 1

    # Strict embed_accuracy.rs compatible manifest (deny_unknown_fields!)
    manifest = {"references": a1_references, "queries": a1_queries}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    meta_payload: dict[str, Any] = {
        "num_skus": len(enrolled_ids),
        "num_references": len(a1_references),
        "num_queries": len(a1_queries),
        "references": ref_meta,
        "queries": query_meta,
    }
    if unknown_queries is not None:
        meta_payload["num_unknown_queries"] = len(unknown_queries)
        meta_payload["unknown_queries"] = unknown_queries
        (out_dir / "openset_eval.json").write_text(
            json.dumps(meta_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    else:
        (out_dir / "metadata.json").write_text(
            json.dumps(meta_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    return {
        "num_skus": len(enrolled_ids),
        "num_references": len(a1_references),
        "num_queries": len(a1_queries),
        "num_unknown_queries": len(unknown_queries) if unknown_queries is not None else 0,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Assemble unified 100-SKU VN tap hoa final dataset.")
    p.add_argument("--catalog", type=Path, default=Path("ml/data/catalog_100_vn_skus.json"))
    p.add_argument("--references-dir", type=Path, default=Path("ml/.cache/references_100"))
    p.add_argument("--world-filtered-dir", type=Path, default=Path("ml/.cache/world_vn_filtered"))
    p.add_argument("--output-dir", type=Path, default=Path("/home/dat/.cache/taphoa-ml/final_dataset"))
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--num-openset-skus", type=int, default=15)
    p.add_argument("--vn-train-scenes", type=int, default=1000)
    p.add_argument("--vn-val-scenes", type=int, default=180)
    p.add_argument("--vn-test-scenes", type=int, default=180)
    p.add_argument("--vn-openset-scenes", type=int, default=150)
    p.add_argument("--hard-neg-train", type=int, default=150, help="Pure-background cluttered hard-negative train scenes.")
    p.add_argument(
        "--stage2-sku110k-ratio",
        type=float,
        default=0.12,
        help="Fraction of Stage 2 detector training scenes retained from SKU-110K dense shelves (0.10-0.15 prevents small-item forgetting).",
    )
    p.add_argument("--max-iou", type=float, default=0.25, help="Max pairwise IoU cap (<= 0.35 prevents heavy occlusion).")
    p.add_argument("--rpc-train", type=int, default=280)
    p.add_argument("--rpc-val", type=int, default=35)
    p.add_argument("--rpc-test", type=int, default=35)
    p.add_argument("--sku110k-train", type=int, default=200)
    p.add_argument("--sku110k-val", type=int, default=25)
    p.add_argument("--sku110k-test", type=int, default=25)
    p.add_argument("--img-width", type=int, default=800)
    p.add_argument("--img-height", type=int, default=600)
    p.add_argument("--min-items", type=int, default=1)
    p.add_argument("--max-items", type=int, default=8)
    p.add_argument("--max-crops-per-sku", type=int, default=16)
    p.add_argument("--max-a1-queries-per-sku", type=int, default=8)
    p.add_argument(
        "--pack-tar",
        type=Path,
        default=None,
        help="Optional path to create a self-contained dereferenced .tar.gz archive (uses tar -chzf).",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.time()

    refs_dir = args.references_dir.resolve()
    world_dir = args.world_filtered_dir.resolve()
    out_dir = args.output_dir.resolve()

    ref_index_path = refs_dir / "references_index.json"
    if not ref_index_path.exists():
        raise FileNotFoundError(f"Missing {ref_index_path}; run collect_vn_references.py first.")
    ref_index = json.loads(ref_index_path.read_text(encoding="utf-8"))
    skus_meta: list[dict[str, Any]] = [s for s in ref_index["skus"] if int(s.get("total_count", 0)) > 0]

    # 1. Deterministic 85 Seen / 15 Held-Out Open-Set SKU Split
    seen_skus, openset_skus = select_sku_splits(skus_meta, args.num_openset_skus, args.seed)
    seen_ids = {s["id"] for s in seen_skus}
    openset_ids = {s["id"] for s in openset_skus}
    assert seen_ids.isdisjoint(openset_ids)

    seen_brands = {_norm_brand(str(s.get("brand", ""))) for s in seen_skus if s.get("brand")}
    openset_only_brands = {
        _norm_brand(str(s.get("brand", "")))
        for s in openset_skus
        if s.get("brand") and _norm_brand(str(s.get("brand", ""))) not in seen_brands
    }

    # Clean output directory
    if out_dir.exists():
        for child in out_dir.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)

    sku_splits_payload = {
        "seed": args.seed,
        "total_skus": len(skus_meta),
        "seen_count": len(seen_skus),
        "openset_count": len(openset_skus),
        "seen_skus": [s["id"] for s in seen_skus],
        "openset_skus": [s["id"] for s in openset_skus],
        "seen_by_category": dict(Counter(s["category"] for s in seen_skus)),
        "openset_by_category": dict(Counter(s["category"] for s in openset_skus)),
        "skus": [
            {**s, "split": "seen" if s["id"] in seen_ids else "openset"}
            for s in skus_meta
        ],
    }
    (out_dir / "sku_splits.json").write_text(
        json.dumps(sku_splits_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # Preload cutouts & group references by SKU
    refs_by_sku: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in ref_index["references"]:
        refs_by_sku[rec["sku_id"]].append(rec)

    cutout_cache: dict[str, list[Image.Image]] = {}
    for sku in skus_meta:
        sid = sku["id"]
        imgs: list[Image.Image] = []
        for rec in refs_by_sku.get(sid, []):
            cp = refs_dir / rec["cutout_path"]
            if cp.exists():
                imgs.append(Image.open(cp).convert("RGBA"))
        if imgs:
            cutout_cache[sid] = imgs

    detector_dir = out_dir / "detector"
    embedder_dir = out_dir / "embedder"
    seen_mc_idx = {s["id"]: i for i, s in enumerate(seen_skus)}

    # 2. Generate Synthetic VN Checkout Scenes (strictly isolating Seen vs Open-Set SKUs)
    print(
        f"[final] Generating VN synthetic scenes: "
        f"train={args.vn_train_scenes}, val={args.vn_val_scenes}, "
        f"test={args.vn_test_scenes}, openset={args.vn_openset_scenes}..."
    )
    rng_tr = np.random.default_rng(args.seed + 1)
    rng_va = np.random.default_rng(args.seed + 2)
    rng_te = np.random.default_rng(args.seed + 3)
    rng_os = np.random.default_rng(args.seed + 4)

    vn_train_scenes, vn_train_crops = _render_synthetic_scenes(
        split_name="train",
        prefix="vn_train",
        num_scenes=args.vn_train_scenes,
        skus_subset=seen_skus,
        sku_to_mc_idx=seen_mc_idx,
        cutout_cache=cutout_cache,
        images_dir=detector_dir / "images" / "train",
        labels_dir=detector_dir / "labels" / "train",
        mc_images_dir=detector_dir / "multiclass" / "images" / "train",
        mc_labels_dir=detector_dir / "multiclass" / "labels" / "train",
        crop_out_dir=embedder_dir / "crops" / "vn_synth_train",
        max_crops_per_sku=args.max_crops_per_sku,
        min_items=args.min_items,
        max_items=args.max_items,
        img_w=args.img_width,
        img_h=args.img_height,
        max_iou=min(0.35, args.max_iou),
        lookalike_prob=0.35,
        rng=rng_tr,
        py_rng=random.Random(args.seed + 1),
    )
    vn_val_scenes, _ = _render_synthetic_scenes(
        split_name="val",
        prefix="vn_val",
        num_scenes=args.vn_val_scenes,
        skus_subset=seen_skus,
        sku_to_mc_idx=seen_mc_idx,
        cutout_cache=cutout_cache,
        images_dir=detector_dir / "images" / "val",
        labels_dir=detector_dir / "labels" / "val",
        mc_images_dir=detector_dir / "multiclass" / "images" / "val",
        mc_labels_dir=detector_dir / "multiclass" / "labels" / "val",
        crop_out_dir=None,
        max_crops_per_sku=0,
        min_items=args.min_items,
        max_items=args.max_items,
        img_w=args.img_width,
        img_h=args.img_height,
        max_iou=min(0.35, args.max_iou),
        lookalike_prob=0.40,
        rng=rng_va,
        py_rng=random.Random(args.seed + 2),
    )
    vn_test_scenes, _ = _render_synthetic_scenes(
        split_name="test",
        prefix="vn_test",
        num_scenes=args.vn_test_scenes,
        skus_subset=seen_skus,
        sku_to_mc_idx=seen_mc_idx,
        cutout_cache=cutout_cache,
        images_dir=detector_dir / "images" / "test",
        labels_dir=detector_dir / "labels" / "test",
        mc_images_dir=detector_dir / "multiclass" / "images" / "test",
        mc_labels_dir=detector_dir / "multiclass" / "labels" / "test",
        crop_out_dir=None,
        max_crops_per_sku=0,
        min_items=args.min_items,
        max_items=args.max_items,
        img_w=args.img_width,
        img_h=args.img_height,
        max_iou=min(0.35, args.max_iou),
        lookalike_prob=0.40,
        rng=rng_te,
        py_rng=random.Random(args.seed + 3),
    )
    vn_openset_scenes, _ = _render_synthetic_scenes(
        split_name="openset_test",
        prefix="vn_openset",
        num_scenes=args.vn_openset_scenes,
        skus_subset=openset_skus,
        sku_to_mc_idx=None,
        cutout_cache=cutout_cache,
        images_dir=detector_dir / "images" / "openset_test",
        labels_dir=detector_dir / "labels" / "openset_test",
        mc_images_dir=None,
        mc_labels_dir=None,
        crop_out_dir=None,
        max_crops_per_sku=0,
        min_items=args.min_items,
        max_items=min(6, args.max_items),
        img_w=args.img_width,
        img_h=args.img_height,
        max_iou=min(0.35, args.max_iou),
        lookalike_prob=0.30,
        rng=rng_os,
        py_rng=random.Random(args.seed + 4),
    )

    # 2b. Generate Pure-Background / Cluttered-Counter Hard-Negative Scenes (empty YOLO labels)
    hard_neg_paths: list[str] = []
    if args.hard_neg_train > 0:
        rng_hn = np.random.default_rng(args.seed + 505)
        hn_img_dir = detector_dir / "images" / "train"
        hn_lbl_dir = detector_dir / "labels" / "train"
        hn_img_dir.mkdir(parents=True, exist_ok=True)
        hn_lbl_dir.mkdir(parents=True, exist_ok=True)
        for hn_i in range(args.hard_neg_train):
            hn_rgb, _ = synth.generate_hard_negative_background(args.img_width, args.img_height, rng_hn)
            stem = f"vn_hardneg_{hn_i:04d}"
            img_p = hn_img_dir / f"{stem}.jpg"
            lbl_p = hn_lbl_dir / f"{stem}.txt"
            Image.fromarray(hn_rgb, mode="RGB").save(img_p, format="JPEG", quality=85)
            lbl_p.write_text("", encoding="utf-8")
            hard_neg_paths.append(f"./images/train/{stem}.jpg")

    # 3. Symlink Real RPC & SKU-110K Detector Scenes
    linked_world = _symlink_world_detector_scenes(
        world_dir=world_dir,
        detector_dir=detector_dir,
        rpc_counts=(args.rpc_train, args.rpc_val, args.rpc_test),
        sku110k_counts=(args.sku110k_train, args.sku110k_val, args.sku110k_test),
        seed=args.seed,
    )

    # Write Stage 2 split lists: VN synth + RPC + Hard-Negatives + 10-15% SKU-110K dense shelves
    s2_sku110k_train: list[str] = []
    if args.stage2_sku110k_ratio > 0 and linked_world["sku110k"]["train"]:
        non_sku_n = len(vn_train_scenes) + len(linked_world["rpc"]["train"]) + len(hard_neg_paths)
        r = min(0.5, max(0.0, args.stage2_sku110k_ratio))
        want_sku = max(1, int(round(non_sku_n * r / max(1e-6, 1.0 - r))))
        s2_sku110k_train = linked_world["sku110k"]["train"][: min(len(linked_world["sku110k"]["train"]), want_sku)]

    for split, vn_scenes in (("train", vn_train_scenes), ("val", vn_val_scenes), ("test", vn_test_scenes)):
        stage2_lines = [f"./images/{split}/{s['stem']}.jpg" for s in vn_scenes] + linked_world["rpc"][split]
        if split == "train":
            stage2_lines = stage2_lines + hard_neg_paths + s2_sku110k_train
        (detector_dir / f"stage2_{split}.txt").write_text("\n".join(stage2_lines) + "\n", encoding="utf-8")

    # Write relative-path YOLO YAML configs (portable across local & Colab!)
    (detector_dir / "data_stage1.yaml").write_text(
        yaml.safe_dump(
            {
                "path": ".",
                "train": "images/train",
                "val": "images/val",
                "test": "images/test",
                "nc": 1,
                "names": {0: "product"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (detector_dir / "data_stage2.yaml").write_text(
        yaml.safe_dump(
            {
                "path": ".",
                "train": "stage2_train.txt",
                "val": "stage2_val.txt",
                "test": "stage2_test.txt",
                "nc": 1,
                "names": {0: "product"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (detector_dir / "data_openset_test.yaml").write_text(
        yaml.safe_dump(
            {
                "path": ".",
                "val": "images/openset_test",
                "test": "images/openset_test",
                "nc": 1,
                "names": {0: "product"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (detector_dir / "data_multiclass.yaml").write_text(
        yaml.safe_dump(
            {
                "path": "multiclass",
                "train": "images/train",
                "val": "images/val",
                "test": "images/test",
                "nc": len(seen_skus),
                "names": {i: s["id"] for i, s in enumerate(seen_skus)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # 4. Assemble Embedder Training Manifest (85 Seen SKUs + world_vn_filtered)
    embedder_dir.mkdir(parents=True, exist_ok=True)
    train_manifest_rows: list[dict[str, Any]] = []

    # 4a. Clean references for 85 Seen SKUs (weight 1.0, symlinked)
    vn_refs_dir = embedder_dir / "crops" / "vn_refs"
    for sku in seen_skus:
        sid = sku["id"]
        for idx, rec in enumerate(refs_by_sku.get(sid, [])):
            src_raw = refs_dir / rec["raw_path"]
            if not src_raw.exists():
                continue
            dst_raw = vn_refs_dir / sid / f"{idx:02d}.jpg"
            _safe_symlink(src_raw, dst_raw, relative=False)
            train_manifest_rows.append(
                {
                    "sku_id": sid,
                    "brand": sku.get("brand", ""),
                    "lookalike_group": sku.get("lookalike_group", ""),
                    "category": sku.get("category", ""),
                    "source": rec.get("source", "vn_ref"),
                    "tier": "vn_seen_ref",
                    "weight": 1.0,
                    "rel_path": str(dst_raw.relative_to(embedder_dir)),
                }
            )

    # 4b. Multi-angle augmented crops from vn_train scenes (weight 1.0)
    for crop in vn_train_crops:
        c_path = Path(crop["abs_path"])
        train_manifest_rows.append(
            {
                "sku_id": crop["sku_id"],
                "brand": crop["brand"],
                "lookalike_group": crop["lookalike_group"],
                "category": crop["category"],
                "source": crop["source"],
                "tier": crop["tier"],
                "weight": 1.0,
                "rel_path": str(c_path.relative_to(embedder_dir)),
            }
        )

    # 4c. Symlink world_vn_filtered/embedder_crops and add exact_vn_brand (0.6) & vn_equivalent (0.3)
    world_crops_src = world_dir / "embedder_crops"
    world_manifest_path = world_dir / "manifest.jsonl"
    world_vn_equiv_for_unknown: list[dict[str, Any]] = []
    excluded_openset_brand_crops = 0
    if world_crops_src.exists() and world_manifest_path.exists():
        _safe_symlink(world_crops_src, embedder_dir / "world_crops", relative=False)
        for line in world_manifest_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            tier = rec.get("vn_tier")
            if tier not in ("exact_vn_brand", "vn_equivalent"):
                continue
            rel = str(rec.get("rel_path", ""))
            if not rel.startswith("embedder_crops/"):
                continue
            if not (world_dir / rel).exists():
                continue
            brand_norm = _norm_brand(str(rec.get("brand", "")))
            if brand_norm and brand_norm in openset_only_brands:
                excluded_openset_brand_crops += 1
                continue
            mapped_rel = "world_crops/" + rel[len("embedder_crops/") :]
            weight = 0.6 if tier == "exact_vn_brand" else 0.3
            pseudo_sku = f"world::{tier}::{brand_norm or rec.get('vn_category', 'misc')}"
            train_manifest_rows.append(
                {
                    "sku_id": pseudo_sku,
                    "brand": rec.get("brand", ""),
                    "lookalike_group": rec.get("vn_category", ""),
                    "category": rec.get("vn_category", ""),
                    "source": rec.get("source", "world_vn_filtered"),
                    "tier": tier,
                    "weight": weight,
                    "rel_path": mapped_rel,
                }
            )
            if tier == "vn_equivalent":
                world_vn_equiv_for_unknown.append(
                    {
                        "source_sku_id": pseudo_sku,
                        "image": "../" + mapped_rel,
                        "bbox": None,
                        "origin": rec.get("source", "world_vn_filtered"),
                    }
                )

    (embedder_dir / "train_manifest.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in train_manifest_rows) + "\n",
        encoding="utf-8",
    )

    # 5. Build A1 Seen Retrieval Benchmark (85 Seen SKUs)
    a1_seen_stats = _build_a1_benchmark(
        out_dir=embedder_dir / "a1_seen",
        skus_subset=seen_skus,
        refs_dir=refs_dir,
        refs_by_sku=refs_by_sku,
        query_scenes=vn_val_scenes + vn_test_scenes,
        max_queries_per_sku=args.max_a1_queries_per_sku,
        seed=args.seed,
        unknown_queries=None,
    )

    # 6. Build A1 Open-Set Benchmark (15 Held-Out Unseen SKUs + unknown_queries for AUROC)
    rng_unk = random.Random(args.seed + 303)
    unknown_queries: list[dict[str, Any]] = []
    # 75 non-enrolled crops from seen-SKU test scenes (strictly NOT in the 15-SKU openset gallery)
    unk_checkout_dir = embedder_dir / "a1_openset" / "unknown_checkout"
    unk_checkout_dir.mkdir(parents=True, exist_ok=True)
    test_shuffled = list(vn_test_scenes)
    rng_unk.shuffle(test_shuffled)
    for sc in test_shuffled:
        if len(unknown_queries) >= 75:
            break
        src_img = Path(sc["image_path"])
        if not src_img.exists() or not sc["items"]:
            continue
        dst_img = unk_checkout_dir / src_img.name
        _safe_symlink(src_img, dst_img, relative=True)
        item = sc["items"][0]
        unknown_queries.append(
            {
                "product_id": "__unknown__",
                "true_origin_sku": item["sku_id"],
                "image": f"unknown_checkout/{src_img.name}",
                "bbox": [float(v) for v in item["bbox_xywh"]],
                "origin": "vn_seen_test_non_enrolled",
            }
        )
    # Plus up to 75 world_vn_filtered vn_equivalent crops (non-enrolled products)
    rng_unk.shuffle(world_vn_equiv_for_unknown)
    for wq in world_vn_equiv_for_unknown[:75]:
        unknown_queries.append(
            {
                "product_id": "__unknown__",
                "true_origin_sku": wq["source_sku_id"],
                "image": wq["image"],
                "bbox": None,
                "origin": wq["origin"],
            }
        )

    a1_openset_stats = _build_a1_benchmark(
        out_dir=embedder_dir / "a1_openset",
        skus_subset=openset_skus,
        refs_dir=refs_dir,
        refs_by_sku=refs_by_sku,
        query_scenes=vn_openset_scenes,
        max_queries_per_sku=args.max_a1_queries_per_sku,
        seed=args.seed + 10,
        unknown_queries=unknown_queries,
    )

    # 7. Write Build Summary
    tier_counts = Counter(r["tier"] for r in train_manifest_rows)
    summary = {
        "seed": args.seed,
        "elapsed_seconds": round(time.time() - t0, 2),
        "sku_splits": {
            "total": len(skus_meta),
            "seen": len(seen_skus),
            "openset": len(openset_skus),
        },
        "detector": {
            "train": {
                "vn_synth": len(vn_train_scenes),
                "hard_neg": len(hard_neg_paths),
                "rpc": len(linked_world["rpc"]["train"]),
                "sku110k": len(linked_world["sku110k"]["train"]),
                "total": len(vn_train_scenes)
                + len(hard_neg_paths)
                + len(linked_world["rpc"]["train"])
                + len(linked_world["sku110k"]["train"]),
            },
            "val": {
                "vn_synth": len(vn_val_scenes),
                "rpc": len(linked_world["rpc"]["val"]),
                "sku110k": len(linked_world["sku110k"]["val"]),
                "total": len(vn_val_scenes)
                + len(linked_world["rpc"]["val"])
                + len(linked_world["sku110k"]["val"]),
            },
            "test": {
                "vn_synth": len(vn_test_scenes),
                "rpc": len(linked_world["rpc"]["test"]),
                "sku110k": len(linked_world["sku110k"]["test"]),
                "total": len(vn_test_scenes)
                + len(linked_world["rpc"]["test"])
                + len(linked_world["sku110k"]["test"]),
            },
            "openset_test": {
                "vn_synth_unseen_15": len(vn_openset_scenes),
                "total": len(vn_openset_scenes),
            },
            "stage2_train_total": len(vn_train_scenes)
            + len(linked_world["rpc"]["train"])
            + len(hard_neg_paths)
            + len(s2_sku110k_train),
            "stage2_hard_neg": len(hard_neg_paths),
            "stage2_sku110k": len(s2_sku110k_train),
            "multiclass_nc": len(seen_skus),
        },
        "embedder": {
            "train_manifest_total": len(train_manifest_rows),
            "train_by_tier": dict(tier_counts),
            "excluded_openset_brand_crops": excluded_openset_brand_crops,
            "a1_seen": a1_seen_stats,
            "a1_openset": a1_openset_stats,
        },
    }
    (out_dir / "build_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    if args.pack_tar is not None:
        args.pack_tar.parent.mkdir(parents=True, exist_ok=True)
        print(f"[final] Packing self-contained dereferenced archive -> {args.pack_tar}")
        subprocess.run(
            ["tar", "-chzf", str(args.pack_tar), "-C", str(out_dir.parent), out_dir.name],
            check=True,
        )

    print(
        f"[final] Done in {summary['elapsed_seconds']}s -> {out_dir}\n"
        f"  Detector: train={summary['detector']['train']['total']} "
        f"(stage2={summary['detector']['stage2_train_total']}), "
        f"val={summary['detector']['val']['total']}, "
        f"test={summary['detector']['test']['total']}, "
        f"openset={summary['detector']['openset_test']['total']}\n"
        f"  Embedder: train_manifest={summary['embedder']['train_manifest_total']} {dict(tier_counts)}\n"
        f"  A1 Seen:  {a1_seen_stats}\n"
        f"  A1 Open:  {a1_openset_stats}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
