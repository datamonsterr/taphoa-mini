import hashlib
import io
import json
from collections import defaultdict

import pytest
from PIL import Image

from ml.autoresearch import generate_hard_round as generator
from ml.autoresearch import prepare_hard_round as prepare
from ml.autoresearch.generate_lite_100 import write_json


def products():
    return {
        f"sku{i}": {
            "name_en": f"Product {i}",
            "name_vi": f"Sản phẩm {i}",
            "packaging": "box",
            "lookalike_group": f"variant{i // 2}",
        }
        for i in range(10)
    }


def test_curriculum_ids_plans_and_prompt(tmp_path):
    catalog = products()
    rounds = [generator.build_plan(n, catalog, catalog) for n in range(2, 6)]
    assert sum(len(plan) for plan in rounds) == 400
    assert len({scene["family_id"] for plan in rounds for scene in plan}) == 400
    for n, plan in enumerate(rounds, 2):
        assert [scene["scene_id"] for scene in plan] == [
            f"lite_{i:03d}" for i in range((n - 1) * 100 + 1, n * 100 + 1)
        ]
        assert {len(scene["skus"]) for scene in plan} == {3, 4, 5, 6, 7}
        assert all(
            len({catalog[sku]["lookalike_group"] for sku in scene["skus"]})
            < len(scene["skus"])
            for scene in plan
        )
    parts = generator.make_request(rounds[0][0], catalog, defaultdict(list), tmp_path)[
        "request"
    ]["contents"][0]["parts"]
    prompt = next(part["text"] for part in parts if "text" in part)
    assert all(
        token in prompt
        for token in (
            "50%–60%",
            ">=40% visible extent",
            "brand/variant",
            "bags",
            "hands",
            "receipts",
            "banknotes",
        )
    )
    assert "MILD OCCLUSION" not in prompt


def test_dry_run_writes_plan_for_both_providers_without_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(generator.lite.v3, "load_catalog", lambda: (products(), []))
    manifest = tmp_path / "manifest.json"
    write_json(manifest, {"seen_skus": list(products())})
    for provider in ("openrouter", "gemini"):
        assert (
            generator.main(
                [
                    "--round",
                    "2",
                    "--provider",
                    provider,
                    "--dry-run",
                    "--root",
                    str(tmp_path / provider),
                    "--base-manifest",
                    str(manifest),
                ]
            )
            == 0
        )
        directory = tmp_path / provider / "lite_200"
        plan = json.loads((directory / "scene_plan.json").read_text())
        assert len(plan["scenes"]) == 100
        assert plan["cumulative_lite_scene_count"] == 200
        assert not list(directory.glob("*.jpg"))


def test_openrouter_retains_billed_decimal_and_usage(tmp_path):
    import base64

    buffer = io.BytesIO()
    Image.new("RGB", (16, 20)).save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode()
    response = (
        f'{{"id":"generation-id","usage":{{"prompt_tokens":72,"cost":0.0000123456789123456789}},'
        f'"choices":[{{"message":{{"images":[{{"image_url":{{"url":"data:image/png;base64,{encoded}"}}}}]}}}}]}}'
    )
    scene = generator.build_plan(2, products(), products())[0]
    payloads = []

    def send(payload):
        payloads.append(payload)
        return response

    records = generator.generate_openrouter(
        tmp_path,
        [scene],
        lambda _: {
            "request": {
                "contents": [
                    {
                        "parts": [
                            {"text": "prompt"},
                            {
                                "inline_data": {
                                    "mime_type": "image/jpeg",
                                    "data": "AAAA",
                                }
                            },
                        ]
                    }
                ]
            },
        },
        send,
    )
    scene_id = scene["scene_id"]
    assert payloads[0]["model"] == "google/gemini-3.1-flash-lite-image"
    assert (tmp_path / f"{scene_id}.jpg").exists()
    assert records[scene_id]["usage"]["prompt_tokens"] == 72
    assert (
        generator.openrouter_stats(records)["total_cost_usd"]
        == "0.0000123456789123456789"
    )
    assert generator.generate_openrouter(tmp_path, [scene], None, None) == records


def test_versioned_manifest_is_cumulative_keeps_legacy_and_locks_hash(
    tmp_path, monkeypatch
):
    root = tmp_path / "assets"
    base_path = tmp_path / "benchmark_manifest.json"
    base_path.write_bytes(b"locked base")
    base_lock = base_path.with_suffix(".sha256")
    base_lock.write_bytes(b"original lock")
    base_rows = {split: [] for split in prepare.eh.SPLITS}
    for i in range(1, 101):
        base_rows["val_dev"].append(
            {
                "source": "lite",
                "scene_id": f"lite_{i:03d}",
                "family_id": f"lite_{i:03d}",
                "items": [],
            }
        )
    base_rows["val_dev"].append(
        {
            "source": "banana",
            "scene_id": "banana_01",
            "family_id": "banana_01",
            "items": [],
        }
    )
    monkeypatch.setattr(
        prepare.eh,
        "verify_integrity",
        lambda path, root: {
            "schema_version": 1,
            "seen_skus": list(products()),
            "unseen_skus": ["unseen"],
        },
    )
    monkeypatch.setattr(
        prepare.eh, "load_split", lambda _root, _manifest, split, **_: base_rows[split]
    )
    for n in (2, 3):
        folder = root / f"lite_{n * 100}"
        rows = generator.build_plan(n, products(), products())
        write_json(folder / "scene_plan.json", {"benchmark_round": n, "scenes": rows})
        for scene in rows:
            scene_id = scene["scene_id"]
            image = folder / f"{scene_id}.jpg"
            number = int(scene_id.split("_")[1])
            Image.new("RGB", (32 + number % 10, 32 + number // 10)).save(image)
            write_json(
                folder / "annotations" / f"{scene_id}.json",
                {
                    "scene_id": scene_id,
                    "annotation_version": prepare.ANNOTATION_VERSION,
                    "image_sha256": prepare.eh.sha256_file(image),
                    "qa_flags": [
                        {
                            "reason": "below_visibility_threshold",
                            "sku_id": scene["skus"][1],
                            "visible_fraction": 0.15,
                        }
                    ],
                    "items": [
                        {
                            "sku_id": scene["skus"][0],
                            "bbox": [1, 2, 22, 27],
                            "visible_fraction": 0.42,
                        }
                    ],
                },
            )
    output = prepare.build_manifest(3, root, base_path, tmp_path)
    manifest = json.loads(output.read_text())
    assert output.name == "benchmark_manifest_r3.json"
    assert (
        output.with_suffix(".sha256").read_text().split()[0]
        == hashlib.sha256(output.read_bytes()).hexdigest()
    )
    assert manifest["cumulative_lite_scene_count"] == 300
    assert manifest["scene_count"] == 301
    assert manifest["visibility_bucket_histogram"]["40-60%"] == 200
    assert manifest["visibility_bucket_histogram"]["unknown"] == 0
    assert manifest["dropped_visibility_bucket_histogram"] == {"0-20%": 200}
    assert sum(len(meta["family_ids"]) for meta in manifest["splits"].values()) == 301
    assert (
        base_path.read_bytes() == b"locked base"
        and base_lock.read_bytes() == b"original lock"
    )
    assert prepare.visibility_bucket(0.2) == "20-40%"
    assert prepare.visibility_bucket(0.4) == "40-60%"
    assert prepare.visibility_bucket(0.6) == "40-60%"
    assert prepare.visibility_bucket(None) == "unknown"
    with pytest.raises(ValueError):
        prepare.visibility_bucket(1.1)
    duplicate = root / "lite_300/lite_201.jpg"
    duplicate.write_bytes((root / "lite_200/lite_101.jpg").read_bytes())
    annotation = root / "lite_300/annotations/lite_201.json"
    write_json(
        annotation,
        json.loads(annotation.read_text())
        | {"image_sha256": prepare.eh.sha256_file(duplicate)},
    )
    with pytest.raises(ValueError, match="Duplicate benchmark image"):
        prepare.build_manifest(3, root, base_path, tmp_path / "new_version")


def test_openrouter_known_rejection_can_retry_without_losing_cost_ledger(tmp_path):
    from urllib.error import HTTPError

    scene = generator.build_plan(2, products(), products())[0]
    calls = []

    def send(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise HTTPError(
                "https://openrouter.ai/api/v1/chat/completions",
                429,
                "Rate limit",
                None,
                None,
            )
        return '{"usage":{"cost":0,"prompt_tokens":12},"choices":[{"finish_reason":"stop"}]}'

    request = lambda _: {"request": {"contents": [{"parts": [{"text": "prompt"}]}]}}
    with pytest.raises(HTTPError):
        generator.generate_openrouter(tmp_path, [scene], request, send)
    records = generator.generate_openrouter(tmp_path, [scene], request, send)
    assert generator.openrouter_stats(records)["total_cost_usd"] == "0"
    assert len(calls) == 2


def test_gemini_batch_poll_then_resumes_from_cached_output(tmp_path, monkeypatch):
    import sys
    from types import ModuleType, SimpleNamespace

    batch_name = "batches/test"
    scene = generator.build_plan(2, products(), products())[0]
    key = scene["scene_id"]
    write_json(tmp_path / "scene_plan.json", {"scenes": [scene]})
    raw = base64_png()
    batch_output = json.dumps(
        {
            "key": key,
            "response": {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"inlineData": {"mimeType": "image/png", "data": raw}}
                            ]
                        }
                    }
                ],
            },
        }
    ).encode()
    files = SimpleNamespace(
        upload=lambda **kwargs: SimpleNamespace(name="files/abc"),
        download=lambda **kwargs: batch_output,
    )
    active = {"name": batch_name, "status": "JOB_STATE_RUNNING"}
    created = []

    def create(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(name=batch_name)

    batches = SimpleNamespace(
        list=list,
        create=create,
        get=lambda **kwargs: SimpleNamespace(
            name=batch_name,
            state=active["status"],
            dest=SimpleNamespace(file_name="files/done"),
        ),
    )
    google = ModuleType("google")

    class ClientError(Exception):
        pass

    google.genai = SimpleNamespace(
        Client=lambda **kwargs: SimpleNamespace(files=files, batches=batches),
        errors=SimpleNamespace(ClientError=ClientError),
    )
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")
    state, records = generator.generate_gemini(
        tmp_path, [scene], lambda _: {"key": key}, 0
    )
    assert state["status"] == "JOB_STATE_RUNNING" and records == {}
    active["status"] = "JOB_STATE_SUCCEEDED"
    state, records = generator.generate_gemini(tmp_path, [scene], None, 0)
    assert (
        state["status"] == "JOB_STATE_SUCCEEDED"
        and records[key]["images_returned"] == 1
    )
    assert generator.generate_gemini(tmp_path, [scene], None, 0) == (state, records)
    assert len(created) == 1 and created[0]["model"] == "gemini-3.1-flash-lite-image"
    write_json(tmp_path / "scene_plan.json", {"scenes": []})
    with pytest.raises(RuntimeError, match="another plan"):
        generator.generate_gemini(tmp_path, [scene], None, 0)


def base64_png():
    import base64

    buffer = io.BytesIO()
    Image.new("RGB", (16, 20)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()
