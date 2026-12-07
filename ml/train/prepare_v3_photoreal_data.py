#!/usr/bin/env python3
"""Prepare strict family-disjoint V3 photorealistic split & auto-cleaned train crops (#496).

1. Splits the 45 Banana source scene families (`banana_001..banana_045`) strictly by
   `family_id` (`seed=42`, stratified across all 6 table backgrounds):
     - 30 Train Families (30 raw + 60 phone-aug = 90 images)
     - 15 Strictly Held-Out Photorealistic Test Families (15 raw + 30 phone-aug = 45 images)
   Zero raw/augmented sibling leakage between train and held-out test.

2. For the 30 Train Families ONLY: runs `D2_v2_yolo11s_nc1` + `E7_v2_siglip2_dora_balanced`
   (downloaded from HuggingFace) with prompt-constrained 1-to-1 Hungarian matching
   against each scene's known `prompt_skus` (keeping boxes with cosine >= 0.35),
   rejecting stray shop-clutter / background-shelf detections.

3. Writes:
     - Clean photorealistic YOLO box labels (`yolo/images/`, `yolo/labels/`, `yolo/train_banana.txt`)
     - Clean photorealistic SKU crops (`crops/<sku_id>/...` + `photoreal_train_manifest.jsonl`,
       tagged with `is_seen_sku` so open-set SKUs can be strictly excluded from embedder training)
     - Held-out test metadata (`heldout_test/images/`, `heldout_test/manifest.json`)
     - `v3_photoreal_splits.json` (also uploaded to HF dataset repo under `v3_banana/`).
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import tarfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import torch
from huggingface_hub import HfApi, hf_hub_download
from PIL import Image
from scipy.optimize import linear_sum_assignment
from transformers import AutoModel
from ultralytics import YOLO

TRAIN_DIR = Path(__file__).resolve().parent
REPO_ROOT = TRAIN_DIR.parents[1]
if str(TRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(TRAIN_DIR))

from common import (  # noqa: E402
    SIGLIP2_MEAN,
    SIGLIP2_STD,
    crop_with_padding,
    index_augmentations,
    l2_normalize_rows,
    load_cropped_image,
    set_seed,
)
from run_embedder_experiments import Siglip2VisionWrapper, make_embed_fn  # noqa: E402

DATASET_REPO = "datamonsterr/taphoa-vn-100sku-dataset"
MODEL_REPO = "datamonsterr/taphoa-vn-recognition-models"


def unpack_banana_and_v2_refs(work_root: Path, dataset_repo: str = DATASET_REPO) -> tuple[Path, Path, dict[str, Any]]:
    """Download & extract v3_banana/banana_gemini_v3.tar.gz and V2 a1_seen/a1_openset + sku_splits."""
    banana_dir = work_root / "banana_raw"
    emb_dir = work_root / "embedder"
    if not (banana_dir / "scene_plan.json").exists():
        banana_dir.mkdir(parents=True, exist_ok=True)
        print(f"[v3-prep] Downloading v3_banana/banana_gemini_v3.tar.gz from {dataset_repo}...")
        tar_path = hf_hub_download(repo_id=dataset_repo, filename="v3_banana/banana_gemini_v3.tar.gz", repo_type="dataset")
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(banana_dir, filter="data")
    if not (emb_dir / "a1_seen" / "metadata.json").exists():
        work_root.mkdir(parents=True, exist_ok=True)
        print(f"[v3-prep] Downloading v2/embedder_v2.tar.gz from {dataset_repo}...")
        tar_path = hf_hub_download(repo_id=dataset_repo, filename="v2/embedder_v2.tar.gz", repo_type="dataset")
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(work_root, filter="data")

    splits_path = Path(hf_hub_download(repo_id=dataset_repo, filename="v2/sku_splits.json", repo_type="dataset"))
    sku_splits = json.loads(splits_path.read_text(encoding="utf-8"))
    return banana_dir, emb_dir, sku_splits


def stratified_family_split(
    scenes: list[dict[str, Any]],
    train_count: int = 30,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically split 45 families into 30 train / 15 held-out test stratified by background."""
    rng = random.Random(seed)
    by_bg: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in scenes:
        by_bg[s["background"]].append(s)

    total = len(scenes)
    train_scenes: list[dict[str, Any]] = []
    test_scenes: list[dict[str, Any]] = []

    # Compute integer quotas per background summing exactly to train_count
    bgs = sorted(by_bg.keys())
    quotas: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    assigned = 0
    for bg in bgs:
        exact = len(by_bg[bg]) * train_count / float(total)
        q = int(exact)
        quotas[bg] = q
        assigned += q
        remainders.append((exact - q, bg))
    remainders.sort(key=lambda x: (-x[0], x[1]))
    for i in range(train_count - assigned):
        quotas[remainders[i][1]] += 1

    for bg in bgs:
        group = sorted(by_bg[bg], key=lambda x: x["scene_id"])
        rng.shuffle(group)
        k = quotas[bg]
        train_scenes.extend(group[:k])
        test_scenes.extend(group[k:])

    train_scenes.sort(key=lambda x: x["scene_id"])
    test_scenes.sort(key=lambda x: x["scene_id"])
    return train_scenes, test_scenes


def build_100sku_gallery(
    emb_dir: Path,
    embed_fn,
    use_7view: bool = True,
    batch_size: int = 64,
) -> tuple[np.ndarray, list[str], np.ndarray]:
    """Build 100-SKU reference gallery from V2 a1_seen (85) + a1_openset (15)."""
    imgs: list[Image.Image] = []
    skus: list[str] = []

    for split_dir, meta_name in [
        (emb_dir / "a1_seen", "metadata.json"),
        (emb_dir / "a1_openset", "openset_eval.json"),
    ]:
        meta = json.loads((split_dir / meta_name).read_text(encoding="utf-8"))
        for ref in meta["references"]:
            im = load_cropped_image(split_dir, ref, pad=0.08)
            for _vname, vimg in index_augmentations(im, enabled=use_7view):
                imgs.append(vimg)
                skus.append(ref["product_id"])

    chunks = []
    for i in range(0, len(imgs), batch_size):
        chunks.append(l2_normalize_rows(embed_fn(imgs[i : i + batch_size])))
    embs = np.concatenate(chunks, axis=0)
    unique_skus = sorted(set(skus))
    sku_to_idx = {s: idx for idx, s in enumerate(unique_skus)}
    sku_indices = np.array([sku_to_idx[s] for s in skus], dtype=np.int64)
    return embs, unique_skus, sku_indices


def prepare_v3_photoreal_data(
    work_root: Path,
    out_dir: Path,
    dataset_repo: str = DATASET_REPO,
    model_repo: str = MODEL_REPO,
    cos_thresh: float = 0.35,
    det_conf: float = 0.20,
    seed: int = 42,
    skip_upload: bool = False,
) -> dict[str, Any]:
    t0 = time.time()
    set_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    banana_dir, emb_dir, sku_splits = unpack_banana_and_v2_refs(work_root, dataset_repo)
    seen_skus = set(sku_splits["seen_skus"])
    openset_skus = set(sku_splits["openset_skus"])

    catalog = json.loads((REPO_ROOT / "ml/data/catalog_100_vn_skus.json").read_text(encoding="utf-8"))
    sku_meta = {s["id"]: s for s in catalog["skus"]}

    scene_plan = json.loads((banana_dir / "scene_plan.json").read_text(encoding="utf-8"))
    scenes = scene_plan["scenes"]
    train_scenes, test_scenes = stratified_family_split(scenes, train_count=30, seed=seed)

    train_ids = [s["scene_id"] for s in train_scenes]
    test_ids = [s["scene_id"] for s in test_scenes]
    assert set(train_ids).isdisjoint(set(test_ids)), "Leakage between train and test families!"
    assert len(train_ids) == 30 and len(test_ids) == 15

    # Load testset_100 manifest for reference cross-checking
    ts100_path = Path(hf_hub_download(repo_id=dataset_repo, filename="v3_banana/banana_testset_100/manifest.json", repo_type="dataset"))
    ts100 = json.loads(ts100_path.read_text(encoding="utf-8"))
    ts100_ids = {im["image_id"] for im in ts100["images"]}

    # Load D2_v2 + E7_v2 from HF
    print("[v3-prep] Loading D2_v2_yolo11s_nc1 and E7_v2_siglip2_dora_balanced from HF...")
    d2_pt = Path(hf_hub_download(repo_id=model_repo, filename="experiments/D2_v2_yolo11s_nc1/best.pt", repo_type="model"))
    e7_pt = Path(hf_hub_download(repo_id=model_repo, filename="experiments/E7_v2_siglip2_dora_balanced/model_merged.pt", repo_type="model"))

    detector = YOLO(str(d2_pt))
    e7_model = Siglip2VisionWrapper(AutoModel.from_pretrained("google/siglip2-base-patch16-224").vision_model)
    e7_model.load_state_dict(torch.load(e7_pt, map_location="cpu", weights_only=True))
    e7_model = e7_model.to(device).eval()
    e7_fn = make_embed_fn(e7_model, 224, SIGLIP2_MEAN, SIGLIP2_STD, True, device)

    gallery_embs, unique_skus, gallery_sku_indices = build_100sku_gallery(emb_dir, e7_fn, use_7view=True)
    sku_to_gal_idx = {s: i for i, s in enumerate(unique_skus)}

    # Prepare output directories cleanly
    if out_dir.exists():
        shutil.rmtree(out_dir)
    yolo_img_dir = out_dir / "yolo" / "images"
    yolo_lbl_dir = out_dir / "yolo" / "labels"
    crops_dir = out_dir / "crops"
    heldout_img_dir = out_dir / "heldout_test" / "images"
    heldout_gt_crops_dir = out_dir / "heldout_test" / "clean_crops"
    for d in (yolo_img_dir, yolo_lbl_dir, crops_dir, heldout_img_dir, heldout_gt_crops_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Read raw manifest.jsonl for diagnostic comparison / held-out clean crop extraction
    raw_manifest = {}
    for line in (banana_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            raw_manifest[rec["scene_id"]] = rec

    def _run_prompt_constrained_matching(img_path: Path, prompt_skus: list[str]) -> tuple[int, int, list[dict[str, Any]]]:
        """Run D2_v2 + E7_v2 prompt-constrained Hungarian matching & reject clutter (< cos_thresh)."""
        im = Image.open(img_path).convert("RGB")
        w, h = im.size
        res = detector.predict(
            source=str(img_path),
            imgsz=640,
            conf=det_conf,
            iou=0.55,
            max_det=64,
            agnostic_nms=True,
            verbose=False,
        )[0]
        if res.boxes is None or len(res.boxes) == 0:
            return w, h, []

        xyxy = res.boxes.xyxy.cpu().numpy().astype(np.float32)
        confs = res.boxes.conf.cpu().numpy().astype(np.float32)

        crops = [
            crop_with_padding(im, [float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])], pad=0.08)
            for b in xyxy
        ]
        q_embs = l2_normalize_rows(e7_fn(crops))
        raw_sims = q_embs @ gallery_embs.T  # [N_det, N_gal]

        sku_sims = np.full((len(xyxy), len(unique_skus)), -2.0, dtype=np.float32)
        for si in range(len(unique_skus)):
            cols = np.where(gallery_sku_indices == si)[0]
            sku_sims[:, si] = raw_sims[:, cols].max(axis=1)

        # Constrained similarity matrix against the scene's prompt_skus
        prompt_cols = [sku_to_gal_idx[s] for s in prompt_skus]
        sub_sims = sku_sims[:, prompt_cols]  # [N_det, N_prompt]
        row_ind, col_ind = linear_sum_assignment(-sub_sims)

        top1_all_idx = np.argmax(sku_sims, axis=1)
        matched: list[dict[str, Any]] = []
        for r_i, c_i in zip(row_ind, col_ind):
            c_sim = float(sub_sims[r_i, c_i])
            u_sku = unique_skus[int(top1_all_idx[r_i])]
            u_sim = float(sku_sims[r_i, int(top1_all_idx[r_i])])
            assigned_sku = prompt_skus[int(c_i)]
            b = xyxy[r_i]
            cx = ((b[0] + b[2]) * 0.5) / w
            cy = ((b[1] + b[3]) * 0.5) / h
            bw = (b[2] - b[0]) / w
            bh = (b[3] - b[1]) / h
            if bw <= 0.01 or bh <= 0.01:
                continue
            d_conf = float(confs[r_i])
            # Strict threshold for SKU crop identity; inclusive foreground recovery for YOLO boxes
            is_clean_crop = (c_sim >= cos_thresh) or (u_sku in prompt_skus and u_sim >= cos_thresh)
            is_fg_box = is_clean_crop or (c_sim >= 0.22) or (d_conf >= 0.55 and (bw * bh) >= 0.018)
            if is_fg_box:
                best_sim = u_sim if (u_sku in prompt_skus and u_sim > c_sim and u_sku == assigned_sku) else c_sim
                matched.append({
                    "sku_id": assigned_sku,
                    "bbox_xyxy": [round(float(x), 2) for x in b],
                    "yolo_cxcywh": [round(float(cx), 6), round(float(cy), 6), round(float(bw), 6), round(float(bh), 6)],
                    "det_conf": round(d_conf, 4),
                    "constrained_sim": round(best_sim, 4),
                    "unconstrained_top1": u_sku,
                    "unconstrained_sim": round(u_sim, 4),
                    "is_clean_crop": is_clean_crop,
                    "crop": crops[r_i],
                })
        return w, h, matched

    # 1) Process ONLY the 30 Train Families (30 raw + 60 phone_aug = 90 images)
    print("[v3-prep] Running prompt-constrained matching on 30 TRAIN families (90 images)...")
    train_yolo_paths: list[str] = []
    manifest_rows: list[dict[str, Any]] = []
    raw_det_before = 0
    kept_boxes_after = 0
    kept_seen_crops = 0
    kept_openset_crops = 0
    per_scene_cleaning: list[dict[str, Any]] = []

    for sc in train_scenes:
        sid = sc["scene_id"]
        prompt_skus = sc["skus"]
        variants = [
            ("raw", sid, banana_dir / "raw" / f"{sid}.jpg"),
            ("phone_v1", f"{sid}_phone_v1", banana_dir / "augmented" / f"{sid}_phone_v1.jpg"),
            ("phone_v2", f"{sid}_phone_v2", banana_dir / "augmented" / f"{sid}_phone_v2.jpg"),
        ]
        for aug_name, img_id, src_img in variants:
            assert src_img.exists(), f"Missing {src_img}"
            # Count raw D2_v2 detections at conf=0.25 for logging clutter rejection
            res25 = detector.predict(source=str(src_img), imgsz=640, conf=0.25, iou=0.55, agnostic_nms=True, verbose=False)[0]
            n_det25 = int(len(res25.boxes)) if res25.boxes is not None else 0
            raw_det_before += n_det25

            _w, _h, matched = _run_prompt_constrained_matching(src_img, prompt_skus)
            kept_boxes_after += len(matched)

            dst_img = yolo_img_dir / f"{img_id}.jpg"
            shutil.copy2(src_img, dst_img)
            train_yolo_paths.append(str(dst_img.resolve()))

            lbl_lines = [
                f"0 {m['yolo_cxcywh'][0]:.6f} {m['yolo_cxcywh'][1]:.6f} {m['yolo_cxcywh'][2]:.6f} {m['yolo_cxcywh'][3]:.6f}"
                for m in matched
            ]
            (yolo_lbl_dir / f"{img_id}.txt").write_text("\n".join(lbl_lines) + ("\n" if lbl_lines else ""), encoding="utf-8")

            for idx, m in enumerate(matched):
                if not m.get("is_clean_crop", True):
                    continue
                sku = m["sku_id"]
                sku_crop_dir = crops_dir / sku
                sku_crop_dir.mkdir(parents=True, exist_ok=True)
                rel_crop = f"crops/{sku}/{img_id}_{idx:02d}.jpg"
                m["crop"].save(out_dir / rel_crop, quality=95)
                is_seen = sku in seen_skus
                if is_seen:
                    kept_seen_crops += 1
                else:
                    kept_openset_crops += 1
                meta = sku_meta.get(sku, {})
                manifest_rows.append({
                    "sku_id": sku,
                    "brand": meta.get("brand", ""),
                    "lookalike_group": meta.get("lookalike_group", ""),
                    "category": meta.get("category", ""),
                    "source": f"banana_v3_{aug_name}",
                    "tier": "banana_photoreal_train",
                    "weight": 1.0,
                    "rel_path": rel_crop,
                    "family_id": sid,
                    "augmentation": aug_name,
                    "is_seen_sku": is_seen,
                    "assigned_sim": m["constrained_sim"],
                    "det_conf": m["det_conf"],
                })

            per_scene_cleaning.append({
                "image_id": img_id,
                "family_id": sid,
                "augmentation": aug_name,
                "background": sc["background"],
                "prompted_count": len(prompt_skus),
                "d2_v2_conf25_boxes": n_det25,
                "kept_clean_boxes": len(matched),
                "rejected_clutter_boxes": max(0, n_det25 - len(matched)),
            })

    (out_dir / "yolo" / "train_banana.txt").write_text("\n".join(train_yolo_paths) + "\n", encoding="utf-8")
    (out_dir / "photoreal_train_manifest.jsonl").write_text(
        "\n".join(json.dumps(r) for r in manifest_rows) + "\n", encoding="utf-8"
    )

    # 2) Stage the 15 Strictly Held-Out Test Families (15 raw + 30 phone_aug = 45 images)
    print("[v3-prep] Staging 15 STRICTLY HELD-OUT TEST families (45 images, zero training overlap)...")
    heldout_images_meta: list[dict[str, Any]] = []
    heldout_clean_crops_meta: list[dict[str, Any]] = []
    for sc in test_scenes:
        sid = sc["scene_id"]
        prompt_skus = sc["skus"]
        variants = [
            ("raw", sid, banana_dir / "raw" / f"{sid}.jpg"),
            ("phone_v1", f"{sid}_phone_v1", banana_dir / "augmented" / f"{sid}_phone_v1.jpg"),
            ("phone_v2", f"{sid}_phone_v2", banana_dir / "augmented" / f"{sid}_phone_v2.jpg"),
        ]
        for aug_name, img_id, src_img in variants:
            dst_img = heldout_img_dir / f"{img_id}.jpg"
            shutil.copy2(src_img, dst_img)
            heldout_images_meta.append({
                "image_id": img_id,
                "family_id": sid,
                "augmentation": aug_name,
                "file": f"images/{img_id}.jpg",
                "background": sc["background"],
                "angle_deg": sc["angle_deg"],
                "lighting": sc["lighting"],
                "occlusion": sc["occlusion"],
                "prompt_skus": prompt_skus,
                "prompted_count": len(prompt_skus),
                "in_banana_testset_100": img_id in ts100_ids,
            })

            # Extract eval-only clean crops for held-out GT crop Top-1 diagnostic
            # (strictly never used in training!)
            _w, _h, matched = _run_prompt_constrained_matching(src_img, prompt_skus)
            for idx, m in enumerate(matched):
                if not m.get("is_clean_crop", True):
                    continue
                rel_crop = f"clean_crops/{img_id}_{idx:02d}.jpg"
                m["crop"].save(out_dir / "heldout_test" / rel_crop, quality=95)
                heldout_clean_crops_meta.append({
                    "image_id": img_id,
                    "family_id": sid,
                    "augmentation": aug_name,
                    "background": sc["background"],
                    "product_id": m["sku_id"],
                    "is_seen_sku": m["sku_id"] in seen_skus,
                    "file": rel_crop,
                    "bbox_xyxy": m["bbox_xyxy"],
                    "ref_sim_e7v2": m["constrained_sim"],
                })

    heldout_manifest = {
        "schema_version": 1,
        "seed": seed,
        "num_families": len(test_scenes),
        "num_images": len(heldout_images_meta),
        "num_prompt_items": sum(x["prompted_count"] for x in heldout_images_meta),
        "images": heldout_images_meta,
        "clean_eval_crops": heldout_clean_crops_meta,
    }
    (out_dir / "heldout_test" / "manifest.json").write_text(json.dumps(heldout_manifest, indent=2) + "\n", encoding="utf-8")

    # Background breakdown summary
    bg_split_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"train_families": 0, "test_families": 0})
    for s in train_scenes:
        bg_split_counts[s["background"]]["train_families"] += 1
    for s in test_scenes:
        bg_split_counts[s["background"]]["test_families"] += 1

    splits_payload = {
        "schema_version": 1,
        "issue": 496,
        "seed": seed,
        "split_rule": "Strict family-disjoint stratified across all 6 backgrounds (30 train / 15 held-out test families; zero raw/aug sibling leakage).",
        "detector_conf_for_extraction": det_conf,
        "prompt_match_cosine_threshold": cos_thresh,
        "counts": {
            "total_families": len(scenes),
            "train_families": len(train_scenes),
            "train_images": len(train_yolo_paths),
            "test_families": len(test_scenes),
            "test_images": len(heldout_images_meta),
            "test_images_in_banana_testset_100": sum(1 for x in heldout_images_meta if x["in_banana_testset_100"]),
            "train_prompted_items_total": sum(len(s["skus"]) * 3 for s in train_scenes),
            "train_d2v2_raw_boxes_conf25": raw_det_before,
            "train_kept_clean_boxes": kept_boxes_after,
            "train_rejected_clutter_boxes": max(0, raw_det_before - kept_boxes_after),
            "train_clean_seen_sku_crops": kept_seen_crops,
            "train_clean_openset_sku_crops_excluded_from_embedder": kept_openset_crops,
            "heldout_eval_clean_crops": len(heldout_clean_crops_meta),
        },
        "by_background": dict(sorted(bg_split_counts.items())),
        "train_family_ids": train_ids,
        "test_family_ids": test_ids,
        "train_scenes": train_scenes,
        "test_scenes": test_scenes,
        "per_image_train_cleaning": per_scene_cleaning,
        "elapsed_sec": round(time.time() - t0, 1),
    }

    splits_out = out_dir / "v3_photoreal_splits.json"
    splits_out.write_text(json.dumps(splits_payload, indent=2) + "\n", encoding="utf-8")
    print(
        f"[v3-prep] Done in {splits_payload['elapsed_sec']}s | Train: {len(train_ids)} families ({len(train_yolo_paths)} imgs), "
        f"kept {kept_boxes_after} clean boxes (rejected {max(0, raw_det_before - kept_boxes_after)} clutter boxes from {raw_det_before}), "
        f"{kept_seen_crops} seen-SKU crops | Held-out test: {len(test_ids)} families ({len(heldout_images_meta)} imgs)"
    )

    if not skip_upload:
        api = HfApi()
        api.upload_file(
            path_or_fileobj=str(splits_out),
            path_in_repo="v3_banana/v3_photoreal_splits.json",
            repo_id=dataset_repo,
            repo_type="dataset",
            commit_message="Upload strict family-disjoint V3 photorealistic splits & cleaning stats (#496)",
        )
        print(f"[v3-prep] Uploaded v3_banana/v3_photoreal_splits.json to {dataset_repo}")

    return splits_payload


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Prepare strict family-disjoint V3 photorealistic data (#496).")
    p.add_argument("--work-root", type=Path, default=Path("/content/taphoa_dataset_v3"))
    p.add_argument("--out-dir", type=Path, default=Path("/content/taphoa_v3_photoreal"))
    p.add_argument("--dataset-repo", type=str, default=DATASET_REPO)
    p.add_argument("--model-repo", type=str, default=MODEL_REPO)
    p.add_argument("--cos-thresh", type=float, default=0.35)
    p.add_argument("--det-conf", type=float, default=0.20)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--skip-upload", action="store_true")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    prepare_v3_photoreal_data(
        work_root=args.work_root,
        out_dir=args.out_dir,
        dataset_repo=args.dataset_repo,
        model_repo=args.model_repo,
        cos_thresh=args.cos_thresh,
        det_conf=args.det_conf,
        seed=args.seed,
        skip_upload=args.skip_upload,
    )
