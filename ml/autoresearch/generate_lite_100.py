#!/usr/bin/env python3
"""Submit and resume the 100-scene Gemini Batch job."""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
import fcntl
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import random
import sys
import time

from PIL import Image, ImageDraw, ImageOps

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.scripts import compare_banana_vs_lite as v3

CACHE = Path.home() / ".cache/taphoa-ml"
ROOT = CACHE / "autoresearch_benchmark"
REFERENCES = CACHE / "references_100_v2"
BANANA = CACHE / "banana_gemini_v3"
STATS = Path(__file__).with_name("generation_stats.json")
MODEL = "gemini-3.1-flash-lite-image"
ANGLES = (45, 55, 65, 75)
PENDING = {"JOB_STATE_PENDING", "JOB_STATE_QUEUED", "JOB_STATE_RUNNING", "JOB_STATE_UPDATING"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    with temp.open("wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    temp.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_json(path, data):
    write_bytes(path, (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode())


def sku_split(catalog, references, v2_split):
    if v2_split.exists():
        data = read_json(v2_split)
        seen, unseen = set(data["seen_skus"]), set(data["openset_skus"])
    else:
        from ml.scripts.build_final_dataset import select_sku_splits

        real = Counter(r["sku_id"] for r in references if r["source"] != "procedural_fallback")
        skus = [dict(sku, real_count=real[sku["id"]]) for sku in catalog.values()]
        v2_seen, v2_unseen = select_sku_splits(skus, 15, 42)
        seen, unseen = ({sku["id"] for sku in group} for group in (v2_seen, v2_unseen))
    if (len(seen), len(unseen)) != (85, 15) or seen & unseen or seen | unseen != set(catalog):
        raise ValueError("Invalid V2 85/15 SKU split")
    real_skus = {r["sku_id"] for r in references if r["source"] != "procedural_fallback"}
    if unseen - real_skus:
        raise ValueError(f"Missing real references for unseen SKUs: {sorted(unseen - real_skus)}")
    return seen, unseen


def build_plan(seen, unseen, seed=42):
    rng = random.Random(seed)
    surfaces = tuple(v3.BG_MAP)
    combinations = list(itertools.product(surfaces, ANGLES))
    rng.shuffle(combinations)
    angles_by_surface = dict(zip(surfaces, (ANGLES[i % 4] for i in range(6)), strict=True))
    seen, unseen = sorted(seen), sorted(unseen)
    open_items = rng.sample(unseen, 5)
    baskets = set()
    scenes = []
    # With 20 scenes per size, omit one pair for four distinct surfaces and angles.
    for count in range(1, 6):
        omitted = {
            (surfaces[(count - 1 + i) % len(surfaces)], ANGLES[(count - 1 + i) % len(ANGLES)])
            for i in range(4)
        }
        if count == 5:
            # Spread the 20 omissions so the full plan is balanced across both strata.
            omitted = set(angles_by_surface.items()) - {
                (surfaces[i], angles_by_surface[surfaces[i]]) for i in (2, 3)
            }
        pairs = [pair for pair in combinations if pair not in omitted]
        rng.shuffle(pairs)
        for index, (surface, angle) in enumerate(pairs):
            open_items_for_scene = [open_items[count - 1]] if index == 0 else []
            while True:
                items = open_items_for_scene + rng.sample(seen, count - len(open_items_for_scene))
                basket = tuple(sorted(items))
                if basket not in baskets:
                    baskets.add(basket)
                    break
            rng.shuffle(items)
            scene_id = f"lite_{len(scenes) + 1:03d}"
            scenes.append({
                "scene_id": scene_id,
                "family_id": scene_id,
                "skus": items,
                "background": surface,
                "angle_deg": angle,
                "lighting": rng.choice(tuple(v3.LIGHT_MAP)),
                "occlusion": rng.choice(tuple(v3.OCCL_MAP)),
                "prompt_version": "v3",
            })
    return scenes


def reference_collage(scene, catalog, refs, references_root, *, include_fallback=False):
    columns = min(3, len(scene["skus"]))
    canvas = Image.new("RGB", (columns * 340, ((len(scene["skus"]) + 2) // 3) * 340), "#f5f5f5")
    draw = ImageDraw.Draw(canvas)
    for idx, sku_id in enumerate(scene["skus"]):
        y, x = (idx // 3) * 340, (idx % 3) * 340
        draw.rectangle((x, y, x + 339, y + 32), fill="#1c2028")
        draw.text((x + 8, y + 8), f"[{idx + 1}] {catalog[sku_id]['name_en'][:45]}", fill="white")
        selected = [ref for ref in refs[sku_id] if ref["source"] != "procedural_fallback"][:2]
        if not selected and include_fallback:
            selected = refs[sku_id][:1]
        if not selected:
            draw.multiline_text((x + 12, y + 105), f"AUTHENTIC VN RETAIL ITEM\n{catalog[sku_id]['name_vi']}\n"
                                "Render genuine store packaging.", fill="#232d41")
        for view, ref in enumerate(selected):
            raw = references_root / ref["raw_path"]
            with Image.open(raw if raw.exists() else references_root / ref["cutout_path"]) as image:
                rgb = ImageOps.exif_transpose(image).convert("RGBA")
            width = 330 // len(selected)
            rgb.thumbnail((width - 8, 296), Image.Resampling.LANCZOS)
            canvas.paste(rgb, (x + 5 + view * width + (width - rgb.width) // 2,
                               y + 36 + (300 - rgb.height) // 2), rgb)
    result = io.BytesIO()
    canvas.save(result, format="JPEG", quality=88, optimize=True)
    return result.getvalue()


def make_request(scene, catalog, refs, references_root):
    prompt = v3.build_v3_table_prompt(scene, catalog, refs)
    if len(scene["skus"]) == 1:
        prompt = prompt.replace(
            f"Mix standing upright and lying-flat items at casual angles. {v3.OCCL_MAP[scene['occlusion']]['prompt']}.",
            "Set the single product at a natural angle, fully visible and centered loosely on the counter.",
        )
    data = base64.b64encode(reference_collage(scene, catalog, refs, references_root)).decode("ascii")
    return {
        "key": scene["scene_id"],
        "request": {
            "contents": [{"role": "user", "parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": data}},
                {"text": prompt},
            ]}],
            "generation_config": {
                "response_modalities": ["IMAGE"],
                "image_config": {"aspect_ratio": "4:3", "image_size": "1K"},
            },
        },
    }


def current_state(job):
    return getattr(job.state, "value", job.state)


def finish_download(client, job, output):
    if current_state(job) not in {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"}:
        raise RuntimeError(f"{job.name} ended in {current_state(job)}. No replacement was submitted.")
    if not job.dest or not job.dest.file_name:
        raise RuntimeError(f"{job.name} has no output file")
    write_bytes(output, client.files.download(file=job.dest.file_name))


def ingest(path, lite, submitted):
    records = {}
    with path.open(encoding="utf-8") as results:
        for line in results:
            result = json.loads(line)
            key = result.get("key")
            if key not in submitted or key in records:
                raise ValueError(f"Unexpected or duplicate batch response key: {key!r}")
            response = result.get("response") or {}
            usage = v3.extract_usage(response)
            images = v3._response_images(response)
            record = {"usage": usage, "images_returned": len(images)}
            if images:
                with Image.open(io.BytesIO(v3._decode_image(images[0]))) as image:
                    image.load()
                    saved = io.BytesIO()
                    image.convert("RGB").save(saved, format="JPEG", quality=96, subsampling=0)
                image_path = lite / f"{key}.jpg"
                if not image_path.is_file():
                    write_bytes(image_path, saved.getvalue())
                record["image_sha256"] = hashlib.sha256(image_path.read_bytes()).hexdigest()
            else:
                record["status"] = result.get("error", result.get("status", "no image"))
            records[key] = record
    return records


def stats_for(state, records, missing):
    totals = Counter()
    modalities = defaultdict(Counter)
    accounting_exact = len(records) == len(state.get("submitted", []))
    for record in records.values():
        usage = record["usage"]
        accounting_exact &= bool(usage) and (
            not record["images_returned"] or "IMAGE" in usage.get("candidates_tokens_details", {})
        )
        for key, value in usage.items():
            if isinstance(value, dict):
                modalities[key].update(value)
            else:
                totals[key] += value
    return {
        "model": MODEL,
        "batch_job_name": state.get("job_name"),
        "batch_status": state.get("status"),
        "requested_scene_count": 100,
        "downloaded_scene_count": 100 - len(missing),
        "missing_scene_ids": sorted(missing),
        "pricing_source": v3.PRICING_SOURCE_URL,
        "batch_rates_usd_per_million": v3.PRICING_USD_PER_1M[MODEL]["batch"],
        "token_usage": {**totals, **modalities} if records else None,
        "usage_exact": accounting_exact and bool(records),
        "batch_50pct_usd": round(sum(v3._record_cost(r, MODEL)["batch"] for r in records.values()), 9)
        if records else None,
        "responses": records,
    }


def run(args):
    from google import genai
    from google.genai import errors, types

    catalog, _ = v3.load_catalog()
    references = read_json(args.references / "references_index.json")["references"]
    seen, unseen = sku_split(catalog, references, args.v2_sku_split)
    scenes = build_plan(seen, unseen)
    plan = {"seed": 42, "model": MODEL, "seen_skus": sorted(seen), "unseen_skus": sorted(unseen), "scenes": scenes}
    lite = args.root / "lite_100"
    plan_path = lite / "scene_plan.json"
    if plan_path.exists() and read_json(plan_path) != plan:
        raise RuntimeError(f"Scene plan differs from the saved batch plan: {plan_path}")
    write_json(plan_path, plan)
    expected = {scene["scene_id"] for scene in scenes}
    missing = {key for key in expected if not (lite / f"{key}.jpg").is_file()}
    state_path = args.root / "batch_state.json"
    output = args.root / "batch_output.jsonl"
    state = read_json(state_path) if state_path.exists() else {}
    plan_hash = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    if state and state["plan_sha256"] != plan_hash:
        raise RuntimeError(f"Batch state belongs to another plan: {state_path}")
    if output.exists():
        records = ingest(output, lite, set(state["submitted"]))
    elif not missing:
        records = read_json(args.stats)["responses"] if args.stats.exists() else {}
    else:
        v3._silence_http_loggers()
        client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        display = f"taphoa-autoresearch-lite-{plan_hash[:20]}"
        if not state.get("job_name"):
            jobs = [job for job in client.batches.list() if job.display_name == display]
            if len(jobs) > 1:
                raise RuntimeError(f"Multiple jobs match {display}; resolve manually")
            if jobs:
                state = {"plan_sha256": plan_hash, "submitted": state.get("submitted", sorted(expected)),
                         "job_name": jobs[0].name, "status": current_state(jobs[0])}
                write_json(state_path, state)
            elif state.get("status") == "SUBMISSION_UNKNOWN":
                raise RuntimeError(f"Previous create outcome is unknown for {display}; rerun to look up the job")
            else:
                refs = defaultdict(list)
                for reference in references:
                    refs[reference["sku_id"]].append(reference)
                requests = args.root / "batch_requests.jsonl"
                with requests.open("w", encoding="utf-8") as dest:
                    for scene in scenes:
                        if scene["scene_id"] in missing:
                            dest.write(json.dumps(make_request(scene, catalog, refs, args.references)) + "\n")
                uploaded = client.files.upload(file=requests, config={"mime_type": "jsonl", "display_name": display})
                state = {"plan_sha256": plan_hash, "submitted": sorted(missing), "status": "SUBMISSION_UNKNOWN"}
                write_json(state_path, state)
                try:
                    job = client.batches.create(model=MODEL, src=uploaded.name, config={"display_name": display})
                except errors.ClientError as exc:
                    if exc.code in {400, 401, 403, 404, 429}:
                        state.update(status="SUBMISSION_REJECTED", error_code=exc.code)
                        write_json(state_path, state)
                    raise
                state.update(job_name=job.name, status=current_state(job))
                write_json(state_path, state)
        deadline = time.monotonic() + args.wait_seconds
        while True:
            job = client.batches.get(name=state["job_name"])
            status = current_state(job)
            state["status"] = status
            write_json(state_path, state)
            print(f"{job.name} {status}", flush=True)
            if status not in PENDING:
                finish_download(client, job, output)
                records = ingest(output, lite, set(state["submitted"]))
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                write_json(args.stats, stats_for(state, {}, missing))
                return
            time.sleep(min(remaining, 20))
    missing = {key for key in expected if not (lite / f"{key}.jpg").is_file()}
    write_json(args.stats, stats_for(state, records, missing))
    print(f"{100 - len(missing)}/100 cached scenes")
    if missing:
        raise RuntimeError("Batch has missing images. Cached results and state were preserved.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--references", type=Path, default=REFERENCES)
    parser.add_argument("--v2-sku-split", type=Path, default=CACHE / "final_dataset_v2/sku_splits.json")
    parser.add_argument("--stats", type=Path, default=STATS)
    parser.add_argument("--wait-seconds", type=int, default=900)
    args = parser.parse_args()
    if args.wait_seconds < 0:
        parser.error("--wait-seconds must be nonnegative")
    args.root.mkdir(parents=True, exist_ok=True)
    with (args.root / ".batch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args)


if __name__ == "__main__":
    main()
