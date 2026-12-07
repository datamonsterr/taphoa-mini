#!/usr/bin/env python3
"""Plan or generate 100 new Nano Banana Lite scenes for curriculum round 2–5."""

from __future__ import annotations

import argparse
import base64
import fcntl
import io
import itertools
import json
import os
import random
import sys
import time
from collections import Counter, defaultdict
from decimal import Decimal, localcontext
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import generate_lite_100 as lite
from ml.autoresearch.generate_lite_100 import read_json, write_bytes, write_json

ROUNDS = range(2, 6)
ROUND_SIZE = 100
TARGET_OCCLUSION = (0.50, 0.60)
OPENROUTER_MODEL = f"google/{lite.MODEL}"
REJECTED_STATUS_CODES = {400, 401, 402, 403, 404, 429}


def round_directory(root, number):
    return root / f"lite_{number * ROUND_SIZE}"


def scene_ids(number):
    return [
        f"lite_{i:03d}"
        for i in range((number - 1) * ROUND_SIZE + 1, number * ROUND_SIZE + 1)
    ]


def build_layout(skus, lookalike_pair, rng):
    pairings = [tuple(sku for sku in skus if sku in lookalike_pair)]
    others = [sku for sku in skus if sku not in lookalike_pair]
    if len(others) >= 2:
        pairings.append(tuple(others[:2]))
        others = others[2:]
    groups = [*pairings, *((sku,) for sku in others)]
    anchors = list(itertools.product((10, 57), (6, 36, 66)))
    rng.shuffle(anchors)
    items = {}
    pairs = []

    def zone(x, y):
        return [value / 100 for value in (x, y, x + 24, y + 20)]

    for group, (x, y) in zip(groups, anchors):
        x += rng.randint(-2, 2)
        y += rng.randint(-2, 2)
        front, *back = group
        if back:
            (occluded,) = back
            items[occluded] = {"zone": zone(x, y), "depth": "back"}
            # Both axes retain 75% overlap, covering 56.25% of the back zone.
            x += rng.choice((-6, 6))
            y += 5
            pairs.append(
                {
                    "occluder_sku": front,
                    "occluded_sku": occluded,
                    "target_occlusion": list(TARGET_OCCLUSION),
                }
            )
        items[front] = {"zone": zone(x, y), "depth": "front"}
    return {
        "items": {sku: items[sku] for sku in skus},
        "occlusion_pairs": pairs,
    }


def build_plan(number, seen, catalog, seed=42):
    if number not in ROUNDS:
        raise ValueError("Expected curriculum round 2–5")
    rng = random.Random(seed + number)
    seen = sorted(seen)
    groups = defaultdict(list)
    for sku in seen:
        group = catalog[sku].get("lookalike_group")
        if group:
            groups[group].append(sku)
    pairs = [
        pair for group in groups.values() for pair in itertools.combinations(group, 2)
    ]
    if len(seen) < 7 or not pairs:
        raise ValueError(
            "At least seven seen SKUs and one seen look-alike pair are required"
        )
    surfaces = list(itertools.product(lite.v3.BG_MAP, lite.ANGLES))
    rng.shuffle(surfaces)
    scenes = []
    for index, scene_id in enumerate(scene_ids(number)):
        pair = rng.choice(pairs)
        count = 3 + index % 5
        skus = [*pair, *rng.sample([sku for sku in seen if sku not in pair], count - 2)]
        rng.shuffle(skus)
        background, angle = surfaces[index % len(surfaces)]
        scenes.append(
            {
                "scene_id": scene_id,
                "family_id": scene_id,
                "source": "lite",
                "benchmark_round": number,
                "skus": skus,
                "lookalike_pair": list(pair),
                "background": background,
                "angle_deg": angle,
                "lighting": rng.choice(tuple(lite.v3.LIGHT_MAP)),
                "target_occlusion": list(TARGET_OCCLUSION),
                "prompt_version": "layout_occlusion_v2",
                "layout": build_layout(skus, pair, random.Random(f"{seed}:{scene_id}")),
            }
        )
    return scenes


def make_request(scene, catalog, refs, references_root):
    layout = scene["layout"]
    zones = []
    for index, sku in enumerate(scene["skus"], 1):
        item = layout["items"][sku]
        coords = ",".join(f"{value:.2f}" for value in item["zone"])
        zones.append(f"[{index}] {sku} {item['depth']} [{coords}]")
    overlap = ", ".join(
        f"{pair['occluder_sku']}>{pair['occluded_sku']}"
        for pair in layout["occlusion_pairs"]
    )
    surface = lite.v3.BG_MAP[scene["background"]]["label"]
    lighting = scene["lighting"].replace("_", " ")
    prompt = "\n".join(
        [
            f"Realistic Vietnamese checkout photo on {surface}; {scene['angle_deg']}° above counter; {lighting}.",
            "One product per numbered reference. Zones [x1,y1,x2,y2] normalized from top-left:",
            *zones,
            f"Front>back covers 50%–60% of each back product: {overlap}.",
            "Keep >=40% visible extent and readable brand/variant cues. No extra products.",
            "Keep bags, hands, receipts and banknotes at frame edges.",
        ]
    )
    collage = lite.reference_collage(
        scene, catalog, refs, references_root, include_fallback=True
    )
    return {
        "key": scene["scene_id"],
        "request": {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(collage).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generation_config": {
                "response_modalities": ["IMAGE"],
                "image_config": {"aspect_ratio": "4:3", "image_size": "1K"},
            },
        },
    }


def openrouter_payload(request):
    parts = request["request"]["contents"][0]["parts"]
    content = [
        {"type": "text", "text": part["text"]} for part in parts if "text" in part
    ]
    for part in parts:
        if "inline_data" in part:
            data = part["inline_data"]
            url = f"data:{data['mime_type']};base64,{data['data']}"
            content.append({"type": "image_url", "image_url": {"url": url}})
    return {
        "model": OPENROUTER_MODEL,
        "modalities": ["image", "text"],
        "stream": False,
        "messages": [{"role": "user", "content": content}],
        "image_config": {"aspect_ratio": "4:3", "image_size": "1K"},
    }


def send_openrouter(payload):
    request = Request(
        "https://openrouter.ai/api/v1/chat/completions",
        method="POST",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=180) as response:
        return response.read().decode("utf-8")


def generate_openrouter(directory, scenes, request_for, send):
    records = {}
    for scene in scenes:
        key = scene["scene_id"]
        saved_response = directory / "responses" / f"{key}.json"
        submitted = saved_response.with_suffix(".submitted")
        if not saved_response.is_file():
            if submitted.exists():
                raise RuntimeError(
                    f"OpenRouter request outcome unknown for {key}. Check the provider history."
                )
            payload = openrouter_payload(request_for(scene))
            write_bytes(submitted, b"submitted\n")
            try:
                response = send(payload)
            except HTTPError as error:
                if error.code in REJECTED_STATUS_CODES:
                    submitted.unlink()
                raise
            write_bytes(saved_response, response.encode())
        response = json.loads(saved_response.read_text(), parse_float=Decimal)
        usage = json.loads(json.dumps(response.get("usage") or {}, default=str))
        choices = response.get("choices") or []
        images = choices[0].get("message", {}).get("images", []) if choices else []
        record = {
            "generation_id": response.get("id"),
            "usage": usage,
            "images_returned": len(images),
        }
        if images:
            prefix, sep, encoded = images[0]["image_url"]["url"].partition(",")
            if (
                not sep
                or not prefix.startswith("data:image/")
                or not prefix.endswith(";base64")
            ):
                raise ValueError(f"Expected an OpenRouter base64 image for {key}")
            image_path = directory / f"{key}.jpg"
            if not image_path.is_file():
                with Image.open(
                    io.BytesIO(base64.b64decode(encoded, validate=True))
                ) as image:
                    output = io.BytesIO()
                    image.convert("RGB").save(
                        output, format="JPEG", quality=96, subsampling=0
                    )
                write_bytes(image_path, output.getvalue())
            record["image_sha256"] = eh.sha256_file(image_path)
        else:
            record["status"] = (
                choices[0].get("finish_reason", "no image") if choices else "no image"
            )
        records[key] = record
    return records


def openrouter_stats(records):
    costs = [
        Decimal(record["usage"]["cost"])
        for record in records.values()
        if record["usage"].get("cost") is not None
    ]
    totals = Counter()
    for record in records.values():
        totals.update(
            {
                key: value
                for key, value in record["usage"].items()
                if key.endswith("_tokens") and type(value) is int
            }
        )
    with localcontext() as context:
        if costs:
            context.prec = max(
                28,
                max(cost.adjusted() for cost in costs)
                - min(cost.as_tuple().exponent for cost in costs)
                + len(str(len(costs)))
                + 2,
            )
        cost = str(sum(costs, Decimal(0))) if costs else None
    return {
        "token_usage": dict(totals),
        "total_cost_usd": cost,
        "cost_exact": bool(records) and len(costs) == len(records),
        "usage_exact": bool(records)
        and all(record["usage"] for record in records.values()),
        "responses": records,
    }


def generate_gemini(directory, scenes, request_for, wait_seconds):
    state_path = directory / "batch_state.json"
    output = directory / "batch_output.jsonl"
    scene_keys = [scene["scene_id"] for scene in scenes]
    state = read_json(state_path) if state_path.exists() else {}
    digest = eh.sha256_file(directory / "scene_plan.json")
    if state and state["plan_sha256"] != digest:
        raise RuntimeError(f"Batch state belongs to another plan: {state_path}")
    if output.exists():
        if state.get("submitted") != scene_keys:
            raise RuntimeError(
                f"Cached batch output has no matching submission state: {output}"
            )
        return state, lite.ingest(output, directory, set(scene_keys))

    try:
        from google import genai
    except ImportError as error:
        raise RuntimeError(
            "Install google-genai to submit Gemini Batch requests"
        ) from error

    lite.v3._silence_http_loggers()
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    display = f"taphoa-lite-hard-{digest[:20]}"
    if not state.get("job_name"):
        matches = [job for job in client.batches.list() if job.display_name == display]
        if len(matches) > 1:
            raise RuntimeError(f"Multiple Gemini jobs match {display}")
        if matches:
            job = matches[0]
        else:
            if state.get("status") == "SUBMISSION_UNKNOWN":
                raise RuntimeError(
                    f"Previous Gemini create outcome unknown for {display}. Check batch history."
                )
            requests = directory / "batch_requests.jsonl"
            with requests.open("w", encoding="utf-8") as handle:
                for scene in scenes:
                    handle.write(json.dumps(request_for(scene)) + "\n")
            uploaded = client.files.upload(
                file=requests, config={"mime_type": "jsonl", "display_name": display}
            )
            write_json(
                state_path, {"plan_sha256": digest, "status": "SUBMISSION_UNKNOWN"}
            )
            try:
                job = client.batches.create(
                    model=lite.MODEL,
                    src=uploaded.name,
                    config={"display_name": display},
                )
            except genai.errors.ClientError as error:
                if error.code in REJECTED_STATUS_CODES:
                    write_json(
                        state_path,
                        {"plan_sha256": digest, "status": "SUBMISSION_REJECTED"},
                    )
                raise
        state = {"plan_sha256": digest, "job_name": job.name, "submitted": scene_keys}
        write_json(state_path, state)

    deadline = time.monotonic() + wait_seconds
    while True:
        job = client.batches.get(name=state["job_name"])
        state["status"] = lite.current_state(job)
        write_json(state_path, state)
        if state["status"] not in lite.PENDING:
            lite.finish_download(client, job, output)
            return state, lite.ingest(output, directory, set(scene_keys))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return state, {}
        time.sleep(min(remaining, 20))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--round", type=int, choices=ROUNDS, required=True)
    parser.add_argument("--provider", choices=("gemini", "openrouter"), required=True)
    parser.add_argument("--root", type=Path, default=lite.ROOT)
    parser.add_argument("--base-manifest", type=Path, default=eh.MANIFEST)
    parser.add_argument("--references", type=Path, default=lite.REFERENCES)
    parser.add_argument("--wait-seconds", type=int, default=900)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write the scene plan without contacting a provider",
    )
    args = parser.parse_args(argv)
    if args.wait_seconds < 0:
        parser.error("--wait-seconds must be nonnegative")
    directory = round_directory(args.root, args.round)
    directory.mkdir(parents=True, exist_ok=True)
    catalog, _ = lite.v3.load_catalog()
    seen = read_json(args.base_manifest)["seen_skus"]
    scenes = build_plan(args.round, seen, catalog)
    plan = {
        "benchmark_round": args.round,
        "cumulative_lite_scene_count": args.round * ROUND_SIZE,
        "seen_skus": sorted(seen),
        "scenes": scenes,
    }
    with (directory / ".generation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan_path = directory / "scene_plan.json"
        if plan_path.exists() and read_json(plan_path) != plan:
            raise RuntimeError(f"Scene plan differs from existing plan: {plan_path}")
        write_json(plan_path, plan)
        print(
            f"Round {args.round}: {ROUND_SIZE} new scenes ({plan['cumulative_lite_scene_count']} total Lite scenes)"
        )
        if args.dry_run:
            return 0

        provider_path = directory / "provider.json"
        if (
            provider_path.exists()
            and read_json(provider_path)["provider"] != args.provider
        ):
            raise RuntimeError(
                f"Round generation already uses another provider: {provider_path}"
            )
        expected = set(scene_ids(args.round))
        if (
            args.provider == "openrouter"
            and not os.environ.get("OPENROUTER_API_KEY")
            and not all(
                (directory / "responses" / f"{key}.json").is_file() for key in expected
            )
        ):
            parser.error("OPENROUTER_API_KEY is required for uncached requests")
        if (
            args.provider == "gemini"
            and not (directory / "batch_output.jsonl").is_file()
        ) and not os.environ.get("GEMINI_API_KEY"):
            parser.error("GEMINI_API_KEY is required for an uncached Gemini batch")
        refs = defaultdict(list)
        for ref in read_json(args.references / "references_index.json")["references"]:
            refs[ref["sku_id"]].append(ref)
        write_json(provider_path, {"provider": args.provider})

        def request_for(scene):
            return make_request(scene, catalog, refs, args.references)

        state = {}
        if args.provider == "gemini":
            state, records = generate_gemini(
                directory, scenes, request_for, args.wait_seconds
            )
            missing = expected - {
                key for key, record in records.items() if record["images_returned"]
            }
            stats = lite.stats_for(state, records, missing)
        else:
            records = generate_openrouter(
                directory, scenes, request_for, send_openrouter
            )
            missing = expected - {
                key for key, record in records.items() if record["images_returned"]
            }
            stats = openrouter_stats(records) | {"model": OPENROUTER_MODEL}
        write_json(
            directory / "generation_stats.json",
            stats
            | {
                "provider": args.provider,
                "benchmark_round": args.round,
                "requested_scene_count": len(expected),
                "downloaded_scene_count": len(expected - missing),
                "missing_scene_ids": sorted(missing),
            },
        )
    print(f"{len(expected - missing)}/{len(expected)} images cached")
    return int(bool(missing) and state.get("status") not in lite.PENDING)


if __name__ == "__main__":
    raise SystemExit(main())
