import base64
import io
import json
import urllib.error
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import pytest
from PIL import Image

from ml.autoresearch import annotate_hard_round as annotator
from ml.autoresearch import generate_hard_round as generator
from ml.autoresearch import prepare_hard_round as prepare


@pytest.fixture
def catalog():
    return {
        f"sku{i}": {
            "name_en": f"Product {i}",
            "name_vi": f"Sản phẩm {i}",
            "packaging": "box",
            "lookalike_group": f"variant{i // 2}",
        }
        for i in range(8)
    }


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def unexpected_http(*args, **kwargs):
        pytest.fail("Unexpected provider HTTP request")

    monkeypatch.setattr(generator, "urlopen", unexpected_http)
    monkeypatch.setattr(generator, "generate_gemini", unexpected_http)
    monkeypatch.setattr(annotator, "urlopen", unexpected_http, raising=False)


def test_layout_targets_and_short_prompt(catalog, tmp_path):
    reference = tmp_path / "red.jpg"
    Image.new("RGB", (32, 32), "red").save(reference)
    refs = {
        sku: [
            {
                "source": "procedural_fallback" if sku == "sku0" else "camera",
                "raw_path": reference.name,
            }
        ]
        for sku in catalog
    }
    for number in range(2, 6):
        plan = generator.build_plan(number, catalog, catalog)
        assert plan == generator.build_plan(number, reversed(catalog), catalog)
        assert plan != generator.build_plan(number, catalog, catalog, seed=43)
        for scene in plan:
            layout = scene["layout"]
            assert scene["prompt_version"] == "layout_occlusion_v2"
            assert list(layout["items"]) == scene["skus"]
            for item in layout["items"].values():
                x1, y1, x2, y2 = item["zone"]
                assert 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1
                assert item["depth"] in {"front", "back"}
            pairs = layout["occlusion_pairs"]
            assert len(pairs) == (1 if len(scene["skus"]) == 3 else 2)
            assert set(scene["lookalike_pair"]) == {
                pairs[0]["occluder_sku"],
                pairs[0]["occluded_sku"],
            }
            targets = set()
            for pair in pairs:
                front, back = (
                    layout["items"][pair[key]]
                    for key in ("occluder_sku", "occluded_sku")
                )
                targets.add(pair["occluded_sku"])
                assert front["depth"] == "front" and back["depth"] == "back"
                assert pair["target_occlusion"] == [0.5, 0.6]
                fx1, fy1, fx2, fy2 = front["zone"]
                bx1, by1, bx2, by2 = back["zone"]
                overlap = (min(fx2, bx2) - max(fx1, bx1)) * (
                    min(fy2, by2) - max(fy1, by1)
                )
                assert 0.5 <= overlap / ((bx2 - bx1) * (by2 - by1)) <= 0.6
            assert len(targets) == len(pairs)
            request = generator.make_request(scene, catalog, refs, tmp_path)
            parts = request["request"]["contents"][0]["parts"]
            prompt = next(part["text"] for part in parts if "text" in part)
            assert len(prompt.split()) < 140
            assert f"{scene['angle_deg']}°" in prompt
            assert "50%–60%" in prompt
            assert all(sku in prompt for sku in scene["skus"])
            for pair in pairs:
                assert f"{pair['occluder_sku']}>{pair['occluded_sku']}" in prompt

    scene = next(scene for scene in plan if "sku0" in scene["skus"])
    request = generator.make_request(scene, catalog, refs, tmp_path)
    parts = request["request"]["contents"][0]["parts"]
    image = next(part["inline_data"] for part in parts if "inline_data" in part)
    assert image["mime_type"] == "image/jpeg"
    with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as collage:
        assert all(
            collage.getpixel((index % 3 * 340 + 170, index // 3 * 340 + 180))[0] > 230
            and collage.getpixel((index % 3 * 340 + 170, index // 3 * 340 + 180))[1]
            < 20
            for index in range(len(scene["skus"]))
        )
    content = generator.openrouter_payload(request)["messages"][0]["content"]
    assert [part["type"] for part in content] == ["text", "image_url"]


def test_dry_run_persists_identical_layouts_for_both_providers(
    catalog, tmp_path, monkeypatch
):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(generator.lite.v3, "load_catalog", lambda: (catalog, []))
    manifest = tmp_path / "base.json"
    generator.write_json(manifest, {"seen_skus": list(catalog)})
    for provider in ("gemini", "openrouter"):
        for _ in range(2):
            assert (
                generator.main(
                    [
                        "--provider",
                        provider,
                        "--round",
                        "2",
                        "--dry-run",
                        "--root",
                        str(tmp_path / provider),
                        "--base-manifest",
                        str(manifest),
                        "--references",
                        str(tmp_path / "absent"),
                    ]
                )
                == 0
            )
        folder = tmp_path / provider / "lite_200"
        assert sorted(p.name for p in folder.iterdir()) == [
            ".generation.lock",
            "scene_plan.json",
        ]
    first, second = sorted(tmp_path.glob("*/lite_200/scene_plan.json"))
    assert first.read_bytes() == second.read_bytes()
    assert all("layout" in scene for scene in generator.read_json(first)["scenes"])


def multipart(request):
    headers = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n"
    message = BytesParser(policy=default).parsebytes(headers.encode() + request.data)
    return {
        part.get_param("name", header="content-disposition"): (
            part.get_content_type(),
            part.get_payload(decode=True),
        )
        for part in message.iter_parts()
    }


def json_response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def jev_response(count):
    answers = {}
    for index in range(count):
        answers[f"present_{index}"] = {
            "type": "noul",
            "noul": 0.93 if not index else 0.2,
        }
        answers[f"box_{index}"] = {
            "type": "box",
            "confidence": 0.85,
            "box": {"left": -0.02, "top": 0.25, "right": 0.5, "bottom": 0.8},
        }
    return {"answers": answers}


def test_jev_multipart_order_and_fractional_geometry(tmp_path, monkeypatch):
    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (200, 100), "blue").save(photo)
    refs = {"skuB": tmp_path / "b.png", "skuA": tmp_path / "a.jpg"}
    Image.new("RGBA", (178, 304), "red").save(refs["skuB"])
    Image.new("RGB", (400, 300), "green").save(refs["skuA"])

    def post(request, *, timeout):
        assert request.full_url == "https://api.typesafe.ai/v1/systemone"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer typesafe-fixture"
        assert request.get_header("Typesafe-danger-zone-images") == "true"
        parts = multipart(request)
        assert list(parts) == ["request", "scene_file", "ref_file_0", "ref_file_1"]
        assert parts["request"][0] == "application/json"
        payload = json.loads(parts["request"][1])
        assert payload["model"] == "jev-latest"
        state = payload["state"]
        assert state["checkout_photo"] == "scene_img"
        assert list(state["reference_products"]) == list(refs)
        assets = payload["assets"]
        assert assets["scene_img"] == {"type": "image", "part": "scene_file"}
        assert parts["scene_file"][0] == "image/jpeg"
        with Image.open(io.BytesIO(parts["scene_file"][1])) as scene:
            assert scene.size == (512, 256)
        for i, (sku, ref) in enumerate(refs.items()):
            ref_file = f"ref_file_{i}"
            assert assets[state["reference_products"][sku]] == {
                "type": "image",
                "part": ref_file,
            }
            assert parts[ref_file][0] == "image/jpeg"
            with Image.open(io.BytesIO(parts[ref_file][1])) as normalized:
                assert normalized.mode == "RGB"
                if sku == "skuB":
                    assert normalized.size == (384, 384)
                    assert normalized.getpixel((0, 0)) == (240, 240, 240)
            for question, kind in (("present", "noul"), ("box", "box")):
                row = payload["questions"][f"{question}_{i}"]
                assert row["type"] == kind
                assert "checkout_photo" in row["instructions"]
                assert f"reference_products[{sku}]" in row["instructions"]
        return json_response(jev_response(len(refs)))

    monkeypatch.setattr(annotator, "urlopen", post)
    rows = annotator.jev_detect(photo, (200, 100), refs, "typesafe-fixture")
    assert rows == [
        annotator.JevItem("skuB", 0.93, 0.85, [0, 25, 100, 80]),
        annotator.JevItem("skuA", 0.2, 0.85, [0, 25, 100, 80]),
    ]


def test_http_retry_retries_transient_and_not_client_errors(monkeypatch):
    calls = []

    def flaky(request, *, timeout):
        calls.append(request)
        if len(calls) < 3:
            raise urllib.error.HTTPError(request.full_url, 503, "busy", {}, None)
        return "ok"

    monkeypatch.setattr(annotator, "urlopen", flaky)
    monkeypatch.setattr(annotator.time, "sleep", lambda _: None)
    req = annotator.Request("https://example.test")
    assert annotator.http_request(req, timeout=1) == "ok"
    assert len(calls) == 3

    calls.clear()

    def bad(request, *, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, 400, "bad", {}, None)

    monkeypatch.setattr(annotator, "urlopen", bad)
    with pytest.raises(urllib.error.HTTPError):
        annotator.http_request(req, timeout=1)
    assert len(calls) == 1


def test_resume_and_scene_filter_ignore_unselected_missing_images(
    tmp_path, monkeypatch, capsys
):
    scenes = [{"scene_id": sid, "skus": []} for sid in generator.scene_ids(2)]
    folder = tmp_path / "round"
    folder.mkdir()
    monkeypatch.setattr(annotator, "round_directory", lambda *_: folder)
    monkeypatch.setattr(
        annotator,
        "read_json",
        lambda path: (
            {"benchmark_round": 2, "scenes": scenes}
            if Path(path).name == "scene_plan.json"
            else json.loads(Path(path).read_text())
        ),
    )
    image_path = folder / f"{scenes[0]['scene_id']}.jpg"
    Image.new("RGB", (300, 300)).save(image_path)
    digest = annotator.eh.sha256_file(image_path)
    out_path = folder / "annotations" / f"{scenes[0]['scene_id']}.json"
    annotator.write_json(
        out_path,
        {
            "image_sha256": digest,
            "annotation_version": annotator.ANNOTATION_VERSION,
            "qa_flags": [],
        },
    )
    invoked = []
    monkeypatch.setattr(
        annotator,
        "florence_onnx_backend",
        lambda *_: (lambda *args: invoked.append(args), {"backend": "fixture"}),
    )
    assert (
        annotator.main(
            [
                "--round",
                "2",
                "--root",
                str(tmp_path),
                "--backend",
                "florence-onnx",
                "--resume",
                "--scene-ids",
                scenes[0]["scene_id"],
            ]
        )
        == 0
    )
    assert invoked == []
    assert "Annotated 1 scenes" in capsys.readouterr().out


def test_credentials_use_env_then_parse_file(tmp_path, monkeypatch):
    path = tmp_path / "fixture.env"
    path.write_text(
        'OTHER="ignore"\n'
        "export TYPESAFE_API_KEY = 'local-jev' # comment\n"
        'META_AI_API_KEY="local-sam"\n'
    )
    for key, fallback in (
        ("TYPESAFE_API_KEY", "local-jev"),
        ("META_AI_API_KEY", "local-sam"),
    ):
        monkeypatch.setenv(key, "exported-fixture")
        assert annotator.api_key(key, path) == "exported-fixture"
        monkeypatch.delenv(key)
        assert annotator.api_key(key, path) == fallback
        with pytest.raises(ValueError, match=key):
            annotator.api_key(key, tmp_path / "missing")
        monkeypatch.setenv(key, "fixture-value\ninvalid")
        with pytest.raises(ValueError, match=key) as exc:
            annotator.api_key(key, path)
        assert "fixture-value" not in str(exc.value)


def sam_token(box, *, confidence=0.85, size=(100, 100)):
    x1, y1, x2, y2 = box
    w, h = size
    return f"<|box;x1={x1};y1={y1};x2={x2};y2={y2};w={w};h={h};c={confidence}|>"


def sse(*events):
    return io.BytesIO(
        b"".join(
            b"data: " + json.dumps(event).encode() + b"\r\n\r\n" for event in events
        )
        + b"data: [DONE]\r\n\r\n"
    )


def test_sam_upload_and_sse_filters_boxes(tmp_path, monkeypatch):
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"scene bytes")
    called = []

    def post(request, *, timeout):
        called.append(request.full_url)
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer meta-fixture"
        if request.full_url.endswith("/files"):
            assert multipart(request) == {
                "purpose": ("text/plain", b"user_data"),
                "file": ("image/jpeg", photo.read_bytes()),
            }
            return json_response({"id": "file-123"})
        assert request.get_header("Accept") == "text/event-stream"
        payload = json.loads(request.data)
        assert payload["model"] == "sam-3.1"
        assert payload["stream"] is True and payload["metadata"] == {
            "mask_encoding": "lossless",
            "include_confidence": "true",
        }
        assert payload["input"] == [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "product"},
                    {"type": "input_image", "file_id": "file-123"},
                ],
            }
        ]
        return sse(
            {
                "type": "response.output_text.delta",
                "delta": sam_token([60, 60, 70, 70]),
            },
            {
                "type": "response.output_text.done",
                "text": "<0f>0"
                + sam_token([-4, 25, 40, 80], confidence="3e-1")
                + "<|mask;x=0;y=0;data=~123|>,1"
                + sam_token([55, 55, 72, 70], confidence=0.29)
                + sam_token([80, 70, 75, 90])
                + sam_token([60, 60, 80, 90], size=(0, 100)),
            },
        )

    monkeypatch.setattr(annotator, "urlopen", post)
    assert annotator.sam_detect(photo, (200, 100), "meta-fixture") == [
        annotator.Candidate([0, 25, 80, 80], 0.30, "sam")
    ]
    assert called == [
        "https://api.meta.ai/v1/files",
        "https://api.meta.ai/v1/responses",
    ]


def test_sam_no_matches_and_interrupted_stream():
    assert (
        annotator.parse_sam_stream(
            sse({"type": "response.completed", "response": {"output_text": ""}}),
            (100, 100),
        )
        == []
    )
    with pytest.raises(ValueError, match="incomplete"):
        annotator.parse_sam_stream(
            sse(
                {
                    "type": "response.output_text.delta",
                    "delta": sam_token([1, 1, 40, 40]),
                }
            ),
            (100, 100),
        )


def test_fusion_claims_snaps_and_flags_fallbacks():
    jev = [
        annotator.JevItem("weaker", 0.95, 0.52, [10, 10, 60, 90]),
        annotator.JevItem("stronger", 0.91, 0.90, [10, 10, 60, 90]),
        annotator.JevItem("missing", 0.44, 1.0, [5, 5, 60, 90]),
        annotator.JevItem("fallback", 0.45, 0.49, [10, 10, 60, 90]),
        annotator.JevItem("invalid", 0.99, 0.90, None),
        annotator.JevItem("too_hidden", 0.99, 1.0, [10, 10, 60, 90]),
    ]
    sam = [
        annotator.Candidate([11, 11, 58, 85], 0.72, "sam"),
        annotator.Candidate([20, 20, 54, 80], 0.60, "sam"),
        annotator.Candidate([2, 2, 98, 83], 0.96, "sam"),  # 77.76% of image area
    ]
    result = annotator.fuse_jev_sam(
        jev, sam, (100, 100), {"stronger": 0.41, "too_hidden": 0.2}
    )
    items = {row["sku_id"]: row for row in result["items"]}
    assert list(items) == ["stronger", "weaker", "fallback"]
    assert items["stronger"]["bbox"] == sam[0].bbox
    assert items["weaker"]["bbox"] == sam[1].bbox
    assert items["stronger"]["source"] == items["weaker"]["source"] == "jev+sam"
    assert items["stronger"]["sam_iou"] == pytest.approx(47 * 74 / 4000)
    assert items["weaker"]["sam_conf"] == 0.60
    assert items["stronger"]["visible_fraction"] == 0.41
    assert items["fallback"]["bbox"] == jev[3].bbox
    assert items["fallback"]["source"] == "jev"
    reasons = {(row["sku_id"], row["reason"]) for row in result["qa_flags"]}
    assert ("missing", "missing_planned_sku") in reasons
    assert ("invalid", "missing_planned_sku") in reasons
    assert ("fallback", "low_jev_sam_confidence") in reasons
    assert ("weaker", "visibility_unverified") in reasons
    assert ("too_hidden", "below_visibility_threshold") in reasons


@pytest.mark.parametrize("backend", ["jev-sam", "sam-jev-choice"])
def test_backends_to_prepare_manifest(catalog, tmp_path, monkeypatch, backend):
    root = tmp_path / "benchmark"
    refs = tmp_path / "references"
    refs.mkdir()
    reference_rows = []
    for sku in catalog:
        name = f"{sku}.jpg"
        Image.new("RGB", (15, 20)).save(refs / name)
        reference_rows.extend(
            [
                {
                    "sku_id": sku,
                    "raw_path": "missing.jpg",
                    "source": "procedural_fallback",
                },
                {"sku_id": sku, "raw_path": name, "source": "camera"},
            ]
        )
    generator.write_json(refs / "references_index.json", {"references": reference_rows})

    def post(request, *, timeout):
        if request.full_url == "https://api.typesafe.ai/v1/systemone":
            assert request.get_header("Authorization") == "Bearer jev-fixture"
            parts = multipart(request)
            payload = json.loads(parts["request"][1])
            if backend == "sam-jev-choice":
                skus = list(next(iter(payload["questions"].values()))["criteria"])
                skus.remove("none_background")
                return json_response(
                    {
                        "answers": {
                            key: {"choice": skus[index % len(skus)], "prob": 0.93}
                            for index, key in enumerate(payload["questions"])
                        }
                    }
                )
            skus = payload["state"]["reference_products"]
            for sku, key in skus.items():
                with Image.open(
                    io.BytesIO(parts[payload["assets"][key]["part"]][1])
                ) as image:
                    assert image.size == (384, 384)
                    assert image.mode == "RGB"
            return json_response(jev_response(len(skus)))
        assert request.get_header("Authorization") == "Bearer meta-fixture"
        if request.full_url == "https://api.meta.ai/v1/files":
            assert list(multipart(request)) == ["purpose", "file"]
            return json_response({"id": "fixture-file"})
        assert request.full_url == "https://api.meta.ai/v1/responses"
        if backend == "sam-jev-choice":
            return sse(
                {
                    "type": "response.output_text.done",
                    "text": "".join(
                        sam_token([1 + i * 10, 26, 8 + i * 10, 78], size=(100, 100))
                        for i in range(7)
                    ),
                }
            )
        return sse(
            {"type": "response.output_text.done", "text": sam_token([1, 26, 48, 78])}
        )

    monkeypatch.setattr(annotator, "urlopen", post)
    monkeypatch.setattr(annotator, "catalog_descriptions", lambda: {})
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for key_name, relative_path, value in (
        ("TYPESAFE_API_KEY", "typesafe/typesafe.env", "jev-fixture"),
        ("META_AI_API_KEY", "taphoa-ml/secrets.env", "meta-fixture"),
    ):
        monkeypatch.delenv(key_name, raising=False)
        secret_file = tmp_path / ".config" / relative_path
        secret_file.parent.mkdir(parents=True)
        secret_file.write_text(f"{key_name}={value}\n")

    base = {
        "schema_version": 1,
        "eval_harness_sha256": prepare.eh.sha256_file(Path(prepare.eh.__file__)),
        "seen_skus": sorted(catalog),
        "unseen_skus": ["unseen"],
        "splits": {},
    }
    for index, split in enumerate(prepare.eh.SPLITS):
        ids = generator.scene_ids(1)[25 * index : 25 * (index + 1)]
        path = f"splits/base-{split}.json"
        generator.write_json(
            root / path,
            [
                {
                    "source": "lite",
                    "scene_id": sid,
                    "family_id": sid,
                    "items": [],
                    "planned_skus": ["unseen"] if split == "unseen_index_test" else [],
                }
                for sid in ids
            ],
        )
        base["splits"][split] = {
            "path": path,
            "sha256": prepare.eh.sha256_file(root / path),
            "family_ids": ids,
            "item_count_histogram": {"0": len(ids)},
        }
    base_path = tmp_path / "base.json"
    generator.write_json(base_path, base)
    base_path.with_suffix(".sha256").write_text(prepare.eh.sha256_file(base_path))

    scenes = generator.build_plan(2, catalog, catalog)
    folder = generator.round_directory(root, 2)
    generator.write_json(
        folder / "scene_plan.json", {"benchmark_round": 2, "scenes": scenes}
    )
    for index, scene in enumerate(scenes):
        Image.new("RGB", (100 + index, 100)).save(folder / f"{scene['scene_id']}.jpg")
    first = scenes[0]
    key, sku = first["scene_id"], first["skus"][0]
    review = tmp_path / "visibility.json"
    generator.write_json(
        review,
        {
            key: {
                "image_sha256": prepare.eh.sha256_file(folder / f"{key}.jpg"),
                "fractions": {sku: 0.43},
            }
        },
    )
    assert (
        annotator.main(
            [
                "--round",
                "2",
                "--root",
                str(root),
                "--references",
                str(refs),
                "--backend",
                backend,
                "--visibility-review",
                str(review),
            ]
        )
        == 0
    )
    label = generator.read_json(folder / "annotations" / f"{key}.json")
    assert label["items"][0]["source"] == (
        "sam+jev_choice" if backend == "sam-jev-choice" else "jev+sam"
    )
    versioned_path = prepare.build_manifest(2, root, base_path, tmp_path)
    manifest = prepare.eh.verify_integrity(versioned_path, root)
    assert manifest["scene_count"] == 200
    rows = prepare.eh.load_split(root, manifest, "val_dev")
    row = next(row for row in rows if row["scene_id"] == key)
    if backend == "jev-sam":
        assert row["items"] == [
            {
                "sku_id": sku,
                "bbox": [1, 26, 48, 78],
                "visible_fraction": 0.43,
                "visibility_bucket": "40-60%",
            }
        ]
    else:
        assert len(row["items"]) == len(first["skus"])
        assert {item["sku_id"] for item in row["items"]} == set(first["skus"])
    assert sum(flag["reason"] == "missing_planned_sku" for flag in row["qa_flags"]) == (
        0 if backend == "sam-jev-choice" else 2
    )


def test_sam_jev_choice_assigns_crops_once_and_emits_manifest_items(
    tmp_path, monkeypatch
):
    photo = tmp_path / "scene.jpg"
    Image.new("RGB", (200, 120), "white").save(photo)
    refs = tmp_path / "references"
    refs.mkdir()
    planned = ["coca-cola-can-320ml", "pepsi-can-320ml", "unknown-sku"]
    descriptions = {
        "coca-cola-can-320ml": "Coca-Cola Coca-Cola Original Can 320ml",
        "pepsi-can-320ml": "Pepsi Pepsi Cola Can 320ml",
    }
    monkeypatch.setattr(annotator, "catalog_descriptions", lambda: descriptions)
    monkeypatch.setattr(annotator, "api_key", lambda *_: "fixture-key")
    boxes = [
        annotator.Candidate([10, 10, 50, 90], 0.9, "sam"),
        annotator.Candidate([60, 10, 100, 90], 0.8, "sam"),
        annotator.Candidate([0, 0, 190, 110], 0.99, "sam"),
    ]
    monkeypatch.setattr(annotator, "sam_detect", lambda *_: boxes)
    requests = []

    def post(request, *, timeout):
        requests.append(request)
        assert request.full_url == annotator.JEV_URL
        assert request.get_header("Typesafe-danger-zone-images") == "true"
        parts = multipart(request)
        assert list(parts) == ["request", "crop_0", "crop_1"]
        payload = json.loads(parts["request"][1])
        assert payload["model"] == annotator.JEV_MODEL
        assert list(payload["questions"]) == ["sku_0", "sku_1"]
        assert payload["state"]["items"]["item_0"]["crop_image"] == "crop_0"
        assert payload["assets"]["crop_0"] == {"type": "image", "part": "crop_0"}
        criteria = payload["questions"]["sku_0"]["criteria"]
        assert criteria == descriptions | {
            "unknown-sku": "unknown-sku",
            "none_background": "Not one of the listed products (background object, glass reflection, receipt, banknote, plastic bag, hand, or counter)",
        }
        for name in ("crop_0", "crop_1"):
            with Image.open(io.BytesIO(parts[name][1])) as crop:
                assert crop.size == (384, 384) and crop.mode == "RGB"
                assert crop.getpixel((0, 0)) == (240, 240, 240)
        return json_response(
            {
                "answers": {
                    "sku_0": {
                        "choice": planned[0],
                        "probabilities": {planned[0]: 0.91},
                    },
                    "sku_1": {
                        "choice": planned[0],
                        "probabilities": {planned[0]: 0.72},
                    },
                }
            }
        )

    monkeypatch.setattr(annotator, "urlopen", post)
    annotate, _ = annotator.sam_jev_choice_backend(refs, [{"skus": planned}])
    result = annotate(
        photo, Image.open(photo).convert("RGB"), {"skus": planned}, {planned[0]: 0.4}
    )
    assert len(requests) == 1
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item == {
        "sku_id": planned[0],
        "bbox": boxes[0].bbox,
        "present_prob": 0.91,
        "box_conf": 0.9,
        "sam_conf": 0.9,
        "sam_iou": 1.0,
        "source": "sam+jev_choice",
        "visible_fraction": 0.4,
    }
    reasons = {(flag.get("sku_id"), flag["reason"]) for flag in result["qa_flags"]}
    assert (planned[1], "missing_planned_sku") in reasons
    assert (planned[2], "missing_planned_sku") in reasons
    assert (planned[0], "visibility_unverified") not in reasons


def test_sam_jev_choice_uses_maximum_probability_one_to_one_assignment():
    boxes = [
        annotator.Candidate([0, 0, 20, 20], 0.9, "sam"),
        annotator.Candidate([20, 0, 40, 20], 0.8, "sam"),
    ]
    rows = [
        (boxes[0], "a", 0.8, {"a": 0.8, "b": 0.75, "none_background": 0.1}),
        (boxes[1], "a", 0.7, {"a": 0.7, "b": 0.69, "none_background": 0.05}),
    ]
    result = annotator.assign_choice_boxes(rows, ["a", "b"])
    assert {row["sku_id"]: row["bbox"] for row in result["items"]} == {
        "a": boxes[0].bbox,
        "b": boxes[1].bbox,
    }


def test_sam_jev_choice_filters_area_then_keeps_top_twelve(tmp_path, monkeypatch):
    image = Image.new("RGB", (400, 400), "white")
    boxes = [
        annotator.Candidate([index, 1, index + 10, 20], index / 20, "sam")
        for index in range(14)
    ]
    boxes.append(annotator.Candidate([0, 0, 400, 400], 1.0, "sam"))

    def post(request, *, timeout):
        parts = multipart(request)
        assert list(parts) == ["request", *[f"crop_{i}" for i in range(12)]]
        payload = json.loads(parts["request"][1])
        assert len(payload["questions"]) == 12
        assert list(payload["questions"]) == [f"sku_{i}" for i in range(12)]
        return json_response(
            {"answers": {f"sku_{i}": {"choice": "sku", "prob": 0.9} for i in range(12)}}
        )

    monkeypatch.setattr(annotator, "urlopen", post)
    rows = annotator.jev_choose_crops(image, boxes, ["sku"], "key", {})
    assert [row[0].confidence for row in rows] == sorted(
        (box.confidence for box in boxes[:-1]), reverse=True
    )[:12]
