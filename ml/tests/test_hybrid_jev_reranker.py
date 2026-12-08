import io
import json
import math
import sys
from email.parser import BytesParser
from email.policy import default
from types import SimpleNamespace
from urllib.request import Request

import numpy as np
import pytest
from PIL import Image

from ml.autoresearch import eval_harness as eh
from ml.autoresearch import hybrid_jev_reranker as hybrid

NAMES = {sku: f"Tên {sku} / English {sku}" for sku in "abcdefgh"}
CANDIDATES = list("abcde")


@pytest.fixture(autouse=True)
def block_live_jev(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("live API attempted")

    monkeypatch.setattr(hybrid, "urlopen", fail)


def test_seeded_order_is_repeatable_and_independent_of_visual_rank():
    order = hybrid.shuffled_candidates(CANDIDATES)
    assert order == ["d", "b", "c", "e", "a"]
    assert order == hybrid.shuffled_candidates(CANDIDATES[::-1])
    assert CANDIDATES == list("abcde")


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_jev_letterbox_keeps_small_crop_and_composites_alpha(mode):
    color = (210, 25, 30)
    source = Image.new(mode, (40, 60), color if mode == "RGB" else (*color, 255))
    if mode == "RGBA":
        source.paste((0, 0, 0, 0), (0, 0, 40, 15))
    with Image.open(io.BytesIO(hybrid.letterbox_jpeg(source))) as upload:
        assert (upload.format, upload.mode, upload.size) == ("JPEG", "RGB", (384, 384))
        assert upload.getpixel((5, 190)) == (240, 240, 240)
        assert upload.getpixel((190, 190)) == pytest.approx(color, abs=2)
        if mode == "RGBA":
            assert upload.getpixel((190, 30)) == (240, 240, 240)


def multipart(request: Request):
    headers = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode()
    parts = list(
        BytesParser(policy=default).parsebytes(headers + request.data).iter_parts()
    )
    return [
        (part.get_param("name", header="content-disposition"), part) for part in parts
    ]


@pytest.mark.parametrize("with_packshots", [False, True])
def test_single_choice_request_has_blinded_bilingual_criteria(tmp_path, with_packshots):
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(hybrid.letterbox_jpeg(Image.new("RGB", (40, 60))))
    ref = tmp_path / "ref.jpg"
    ref.write_bytes(hybrid.letterbox_jpeg(Image.new("RGBA", (25, 90))))
    packshots = {"b": ref} if with_packshots else None
    built = hybrid.build_choice_request(
        "test-token",
        [(crop, CANDIDATES)],
        NAMES,
        packshots=packshots,
        abstain=with_packshots,
    )
    parts = multipart(built.request)
    assert built.request.full_url == "https://api.typesafe.ai/v1/systemone"
    assert built.request.get_header("Authorization") == "Bearer test-token"
    assert built.request.get_header("Typesafe-danger-zone-images") == "true"
    assert [name for name, _ in parts] == (
        ["request", "crop_0", "ref_0"] if with_packshots else ["request", "crop_0"]
    )
    payload = json.loads(parts[0][1].get_payload(decode=True))
    assert payload["model"] == "jev-latest"
    question = payload["questions"]["item_0"]
    assert question["type"] == "choice"
    assert "crop_0" in question["instructions"]
    assert built.options["item_0"] == dict(zip(["a", "b", "c", "d", "e"], "dbcea"))
    for key, sku in built.options["item_0"].items():
        assert NAMES[sku] in question["criteria"][key]
    assert ("insufficient_evidence" in question["criteria"]) is with_packshots
    if with_packshots:
        assert "ref_0" in question["criteria"]["b"]
    for _, part in parts[1:]:
        assert part.get_content_type() == "image/jpeg"
        assert Image.open(io.BytesIO(part.get_payload(decode=True))).size == (384, 384)
    assert (
        built.digest
        == hybrid.build_choice_request(
            "other-token",
            [(crop, CANDIDATES[::-1])],
            NAMES,
            packshots=packshots,
            abstain=with_packshots,
        ).digest
    )


def test_scene_batch_has_one_request_and_one_question_per_crop(tmp_path):
    crops = [tmp_path / f"crop{i}.jpg" for i in range(2)]
    for crop in crops:
        crop.write_bytes(hybrid.letterbox_jpeg(Image.new("RGB", (40, 60))))
    built = hybrid.build_choice_request(
        "test-token", [(crops[0], CANDIDATES), (crops[1], list("bcdef"))], NAMES
    )
    parts = multipart(built.request)
    assert [name for name, _ in parts] == ["request", "crop_0", "crop_1"]
    payload = json.loads(parts[0][1].get_payload(decode=True))
    assert list(payload["questions"]) == ["item_0", "item_1"]
    assert set(built.options["item_1"].values()) == set("bcdef")
    for i in range(2):
        assert f"crop_{i}" in payload["questions"][f"item_{i}"]["instructions"]


def test_gate_uses_strict_union():
    assert hybrid.should_call(0.07, 0.7, 0.08, 0.65)
    assert hybrid.should_call(0.09, 0.64, 0.08, 0.65)
    assert not hybrid.should_call(0.08, 0.65, 0.08, 0.65)


def test_fusion_blends_normalized_softmax_and_probabilities():
    prediction = {"ranked_skus": ["a", "b"], "scores": [0.8, 0.6]}
    jev = {"choice": "b", "probabilities": {"a": 0.1, "b": 0.9}}
    assert hybrid.fused_choice(prediction, jev, 0, 0.2) == "a"
    assert hybrid.fused_choice(prediction, jev, 0.5, 0.2) == "b"
    assert hybrid.fused_choice(prediction, jev, 1, 0.2) == "b"
    for choice in [None, "unexpected", "insufficient_evidence"]:
        abstain = jev | {"choice": choice}
        assert hybrid.fused_choice(prediction, abstain, 1, 0.2) == "a"
    assert hybrid.fused_choice(prediction, jev | {"probabilities": {}}, 1, 0.2) == "a"


def test_locked_visual_ranks_and_rejection_are_preserved():
    gallery = eh.Gallery(
        {"a": np.array([[1.0, 0.0], [0.0, 1.0]]), "b": np.array([[0.91, 0.41]])}
    )
    vectors = np.array([[1.0, 0.0], [-1.0, 0.0]])
    cfg = eh.DEFAULT_CONFIG | {"rerank_top_k": 2, "rerank_weight": 0.95}
    expected = gallery.rank(vectors, cfg)
    assert expected[0][0] == ["a", "b"]  # Candidate 'b' has the best centroid.
    crops = hybrid.visual_predictions(
        [[0, 0, 3, 4], [1, 1, 5, 5]],
        vectors,
        gallery,
        cfg | {"background_threshold": 0.8},
    )
    assert len(crops) == 1
    assert crops[0]["ranked_skus"] == expected[0][0]
    assert crops[0]["top1_sim"] == pytest.approx(expected[0][1])
    assert crops[0]["gap"] > 0


def test_mocked_pipeline_uses_exact_micro_metrics_and_scene_latency(
    tmp_path, monkeypatch
):
    def fail(*args, **kwargs):
        pytest.fail("live API attempted")

    monkeypatch.setattr(hybrid, "urlopen", fail)
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(hybrid.letterbox_jpeg(Image.new("RGB", (40, 60))))
    seen = []

    def mock_jev(request):
        payload = json.loads(multipart(request)[0][1].get_payload(decode=True))
        seen.append(tuple(payload["questions"]))
        return {
            "model": "jev-1.14.0",
            "answers": {
                key: {"choice": "a", "probabilities": {opt: 0.2 for opt in "abcde"}}
                for key in payload["questions"]
            },
        }, 10.0

    def prediction(box, candidates):
        return {
            "bbox": box,
            "ranked_skus": candidates,
            "scores": [0.8] * 5,
            "top1_sim": 0.8,
            "gap": 0.0,
            "crop": str(crop),
        }

    left, right = [0, 0, 20, 20], [25, 25, 45, 45]
    scenes = [
        {
            "scene_id": "one",
            "items": [{"bbox": left, "sku_id": "d"}, {"bbox": right, "sku_id": "e"}],
            "predictions": [
                prediction(left, CANDIDATES),
                prediction(right, list("eabcd")),
            ],
        },
        {
            "scene_id": "empty",
            "items": [{"bbox": left, "sku_id": "c"}],
            "predictions": [],
        },
    ]
    names = hybrid.ResponseCache(tmp_path / "names", mock_jev)
    batch = hybrid.ResponseCache(tmp_path / "batch", mock_jev)
    name_rows = [hybrid.observe(s, "names_top5", NAMES, "mock", names) for s in scenes]
    batch_rows = [
        hybrid.observe(s, "scene_batch", NAMES, "mock", batch) for s in scenes
    ]
    assert seen == [("item_0",), ("item_0",), ("item_0", "item_1")]
    baseline, _ = hybrid.score(scenes, "visual")
    per_crop, logs = hybrid.score(scenes, "names_top5", name_rows)
    batched, _ = hybrid.score(scenes, "scene_batch", batch_rows)
    official = eh.scene_metrics(
        scenes[0]["items"],
        [{"bbox": left, "ranked_skus": ["d"]}, {"bbox": right, "ranked_skus": ["d"]}],
    )
    assert official["end_to_end_f1"] == official["top1"] == 0.5
    assert baseline["end_to_end_f1"] == per_crop["end_to_end_f1"] == 0.4
    assert per_crop["top1"] == batched["top1"] == 0.5
    assert per_crop["shortlist_recall"] == 1
    assert (per_crop["fixed"], per_crop["broken"]) == (1, 1)
    assert per_crop["calls_per_basket"] == 1
    assert per_crop["added_scene_p50_ms"] == 10
    assert per_crop["added_scene_p95_ms"] == 19
    assert batched["calls_per_basket"] == 0.5
    assert batched["added_scene_p50_ms"] == 5
    assert batched["added_scene_p95_ms"] == 9.5
    assert [log["selected_sku"] for log in logs] == ["d", "d"]
    offline = hybrid.ResponseCache(tmp_path / "names", fail, offline=True)
    assert hybrid.observe(scenes[0], "names_top5", NAMES, "", offline) == name_rows[0]
    no_calls, _ = hybrid.score(scenes, "names_top5_gated", name_rows, gate=(-1, -1))
    assert no_calls["end_to_end_f1"] == baseline["end_to_end_f1"]
    assert no_calls["calls_per_basket"] == no_calls["added_scene_p95_ms"] == 0


def test_siglip_expansion_keeps_visual_head_and_excludes_novel_duplicates():
    assert hybrid.expand_shortlist(CANDIDATES, list("abfhcgd")) == list("abcdefhg")


def test_packshot_comparison_uses_identical_ambiguous_crops_and_abstention():
    boxes = [[0, 0, 10, 10], [12, 0, 22, 10], [24, 0, 34, 10]]
    scene = {
        "scene_id": "single",
        "items": [{"bbox": box, "sku_id": "a"} for box in boxes],
        "predictions": [
            {
                "bbox": box,
                "ranked_skus": list("abcde"),
                "scores": [0.8] * 5,
                "top1_sim": 0.8,
                "gap": gap,
            }
            for box, gap in zip(boxes, [0.02, 0.03, 0.1], strict=True)
        ],
    }
    names = {
        "answers": [{"choice": "b"}] * 3,
        "calls": [{"indices": [i], "elapsed_ms": 10} for i in range(3)],
    }
    pack = {
        "answers": [{"choice": "insufficient_evidence"}, None, None],
        "calls": [{"indices": [0], "elapsed_ms": 30}],
    }
    report, crops = hybrid.score(
        [scene], "packshot_top5_gated", [pack], names_observations=[names]
    )
    assert [p["selected_sku"] for p in crops] == ["a", "b", "a"]
    assert [p["used_packshots"] for p in crops] == [True, False, False]
    assert report["calls"] == 2
    assert report["packshot_calls"] == 1
    assert report["added_scene_p50_ms"] == 40
    assert report["ambiguous_comparison"] == {
        "matched": 2,
        "names_top1": 0,
        "packshots_top1": 0.5,
    }
    assert report["covered_comparison"] == {
        "matched": 1,
        "names_top1": 0,
        "packshots_top1": 1,
    }


def test_top8_can_recover_a_visual_shortlist_miss_and_charges_retrieval_latency():
    box = [0, 0, 10, 10]
    scene = {
        "scene_id": "single",
        "items": [{"bbox": box, "sku_id": "g"}],
        "predictions": [
            {
                "bbox": box,
                "ranked_skus": list("abcde"),
                "scores": [0.8] * 5,
                "top8": list("abcdefgh"),
                "top1_sim": 0.8,
                "gap": 0.0,
            }
        ],
        "text_retrieval_ms": 40,
    }
    rows = [
        {"answers": [{"choice": "g"}], "calls": [{"indices": [0], "elapsed_ms": 60}]}
    ]
    baseline, _ = hybrid.score([scene], "visual")
    report, _ = hybrid.score([scene], "names_top8_text", rows)
    assert baseline["shortlist_recall"] == baseline["end_to_end_f1"] == 0
    assert report["shortlist_k"] == 8
    assert report["shortlist_recall"] == report["end_to_end_f1"] == report["top1"] == 1
    assert report["fixed"] == report["calls"] == 1
    assert report["added_scene_p50_ms"] == report["added_scene_p95_ms"] == 100


def test_gallery_reuses_only_enrollment_with_identical_reference_inputs(
    tmp_path, monkeypatch
):
    def gallery(version, b):
        root = tmp_path / version
        root.mkdir()
        refs = []
        for sku, image in (("a", b"same"), ("b", b)):
            (root / sku).write_bytes(image)
            refs.append(
                {"sku_id": sku, "source": "manual", "raw_path": sku, "cutout_path": sku}
            )
        hybrid.write_json(root / "references_index.json", {"references": refs})
        return root, refs

    v2, v2_refs = gallery("v2", b"old pack")
    v3, v3_refs = gallery("v3", b"new pack")
    artifact = tmp_path / "onnx"
    artifact.touch()
    cache = hybrid.VisualCache(
        SimpleNamespace(
            config=None,
            detector=artifact,
            embedder=artifact,
            output=tmp_path,
            v2_gallery=v2,
        ),
        {"seen_skus": ["a", "b"]},
    )
    monkeypatch.setattr(cache, "sessions", lambda: (None, None))
    enrolled = []

    def mock_enroll(_session, root, skus, _cfg):
        enrolled.append(list(skus))
        refs = v2_refs if root == v2 else v3_refs
        return (
            {sku: np.array([1 if root == v2 else 2]) for sku in skus},
            hybrid.enrollment_digest(hybrid.enrolled_inputs(root, refs, skus)),
        )

    monkeypatch.setattr(eh, "_enroll", mock_enroll)
    v2_cache = cache.root / "galleries/v2" / hybrid.gallery_fingerprint(v2, v2_refs)
    cache.enroll(v2, v2_cache, "seen")
    refs, digest = cache.enroll(v3, cache.root / "galleries/v3", "seen")
    assert enrolled == [["a", "b"], ["b"]]
    assert (refs["a"].item(), refs["b"].item()) == (1, 2)
    assert digest == hybrid.enrollment_digest(
        hybrid.enrolled_inputs(v3, v3_refs, ["a", "b"])
    )


def test_ocr_tokens_idf_and_novel_top8():
    assert hybrid.ocr_tokens("Đậu phộng rang 75 G, 390mL / 500 ml; 6 cái (1,5 L)") == {
        "dau",
        "phong",
        "rang",
        "75g",
        "390ml",
        "500ml",
        "6cai",
        "1.5l",
    }
    catalog = hybrid.OcrCatalog(
        {
            "a": "Mì cay 75g",
            "b": "Mì cay 75g",
            "c": "Mì cay 90g",
            "d": "Mì cay 90g",
            "e": "Mì cay 100g",
            "f": "Mì gà 75g",
            "g": "Nước ngọt 390ml",
            "h": "Mì cay 500ml",
        }
    )
    ranks = catalog.rank("MÌ cay + 390 mL")
    assert ranks[0] == "g"  # One rare unit outranks two common words.
    assert catalog.rank("xyz 250ml") == []
    assert hybrid.hybrid_shortlist(CANDIDATES, ["a", *ranks], "aagffheb") == list(
        "abcdegfh"
    )
    assert hybrid.hybrid_shortlist(CANDIDATES, [], "aafeb") == list("abcdef")
    assert hybrid.hybrid_shortlist(CANDIDATES, [], "fghijkl") == list("abcdefgh")


@pytest.mark.parametrize(
    "size, expected", [((60, 90), (220, 330)), ((240, 230), (240, 230))]
)
def test_ocr_reads_original_crop_with_minimum_side(size, expected):
    def read(image):
        assert image.size == expected
        return "Đậu phộng 75 g"

    assert hybrid.ocr_hint(Image.new("RGB", size), read) == "75g dau phong"
    assert hybrid.ocr_hint(Image.new("RGB", size), None) == ""


@pytest.mark.parametrize("package", ["rapidocr_onnxruntime", "rapidocr", None])
def test_optional_rapidocr_adapter(monkeypatch, package):
    def recognize(image):
        assert image[0, 0].tolist() == [30, 20, 10]
        if package == "rapidocr_onnxruntime":
            return [(None, "75 g", 0.99)], 0.01
        return SimpleNamespace(txts=("75 g",))

    for module in ("rapidocr_onnxruntime", "rapidocr"):
        monkeypatch.setitem(sys.modules, module, None)
    if package:
        monkeypatch.setitem(
            sys.modules, package, SimpleNamespace(RapidOCR=lambda: recognize)
        )
        monkeypatch.setattr(hybrid, "version", lambda distribution: "test")
    backend, read = hybrid.load_ocr()
    if package:
        assert backend == f"{package.replace('_', '-')}:test"
        assert (
            hybrid.ocr_hint(Image.new("RGB", (220, 220), (10, 20, 30)), read) == "75g"
        )
    else:
        assert (backend, read) == ("none", None)


def test_dual_head_multipart_blinds_choice_and_includes_scene_context(tmp_path):
    source = Image.new("RGB", (100, 50), (210, 25, 30))
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(hybrid.letterbox_jpeg(source, 512))
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(hybrid.letterbox_jpeg(source))
    predictions = [
        {
            "crop": str(crop),
            "bbox": [25, 10, 75, 40],
            "ocr_hint": "75g mi",
            "top8": list("abcdefgh"),
        },
        {
            "crop": str(crop),
            "bbox": [0, 0, 100, 50],
            "ocr_hint": "",
            "top8": list("hgfedcba"),
        },
    ]
    scene = {
        "full_basket_photo": str(photo),
        "image_size": source.size,
        "predictions": predictions,
    }
    built = hybrid.build_dual_head_request("test-token", scene, NAMES)
    assert built.request.full_url == hybrid.JEV_URL
    assert built.request.get_method() == "POST"
    parts = multipart(built.request)
    assert [key for key, _ in parts] == [
        "request",
        "full_basket_photo",
        "crop_0",
        "crop_1",
    ]
    assert parts[0][1].get_content_type() == "application/json"
    payload = json.loads(parts[0][1].get_payload(decode=True))
    assert payload["model"] == hybrid.JEV_MODEL
    for (name, part), size in zip(parts[1:], [512, 384, 384], strict=True):
        assert payload["assets"][name] == {"type": "image", "part": name}
        assert part.get_content_type() == "image/jpeg"
        with Image.open(io.BytesIO(part.get_payload(decode=True))) as image:
            assert (image.format, image.mode, image.size) == (
                "JPEG",
                "RGB",
                (size, size),
            )
            assert image.getpixel((size // 2, 5)) == (240, 240, 240)
    assert payload["state"] == {
        "full_basket_photo": "full_basket_photo",
        "items": {
            "item_0": {
                "crop_image": "crop_0",
                "norm_bbox": [0.25, 0.2, 0.75, 0.8],
                "ocr_hint": "75g mi",
            },
            "item_1": {
                "crop_image": "crop_1",
                "norm_bbox": [0, 0, 1, 1],
                "ocr_hint": "",
            },
        },
    }
    assert list(payload["questions"]) == ["sku_0", "fg_0", "sku_1", "fg_1"]
    for i in range(2):
        sku = payload["questions"][f"sku_{i}"]
        fg = payload["questions"][f"fg_{i}"]
        assert sku["type"] == "choice"
        assert list(sku["criteria"]) == list("abcdefgh")
        assert list(sku["criteria"].values()) == [
            NAMES[k] for k in hybrid.shuffled_candidates(NAMES)
        ]
        assert list(sku["criteria"].values()) != list(NAMES.values())
        assert fg["type"] == "noul"
        assert "criteria" not in fg
        assert f"items.item_{i}.crop_image" in fg["instructions"]
        assert (
            "norm_bbox" in fg["instructions"]
            and "full_basket_photo" in fg["instructions"]
        )
        assert "duplicate" in fg["instructions"] and "background" in fg["instructions"]
    assert "test-token" not in repr(built)


def test_dual_head_relaxed_recovery_and_fusion_match_official_metrics(tmp_path):
    photo = tmp_path / "photo.jpg"
    crop = tmp_path / "crop.jpg"
    image = Image.new("RGB", (100, 50))
    photo.write_bytes(hybrid.letterbox_jpeg(image, 512))
    crop.write_bytes(hybrid.letterbox_jpeg(image))
    boxes = [[x, 0, x + 10, 10] for x in range(0, 100, 12)]
    conf_bg_fg = [
        (0.50, 0.48, 0.20),  # Base threshold: keep a despite Jev preferring b.
        (0.25, 0.35, 0.50),  # Both relaxed thresholds: recover OCR-only h.
        (0.90, 0.80, 0.19),  # Base background FP.
        (0.49, 0.80, 0.49),  # Confidence borderline, foreground too weak.
        (0.80, 0.47, 0.49),  # Background borderline, foreground too weak.
        (0.24, 0.90, 1.00),  # Below the confidence floor.
        (0.90, 0.34, 1.00),  # Below the similarity floor.
    ]
    items = [{"bbox": boxes[0], "sku_id": "a"}, {"bbox": boxes[1], "sku_id": "h"}]
    scene = {
        "scene_id": "basket",
        "items": items,
        "full_basket_photo": str(photo),
        "image_size": image.size,
        "text_retrieval_ms": 4.0,
        "ocr_ms": 6.0,
        "predictions": [
            {
                "bbox": box,
                "crop": str(crop),
                "ocr_hint": "",
                "top8": list("abcdefgh"),
                "ranked_skus": CANDIDATES,
                "scores": [0.58, 0.43, 0.41, 0.40, 0.39],
                "top8_scores": [0.58, 0.43, 0.41, 0.40, 0.39, 0.35, 0.33, 0.31],
                "top1_sim": bg,
                "gap": 0.15,
                "det_conf": conf,
            }
            for box, (conf, bg, _) in zip(boxes[:7], conf_bg_fg, strict=True)
        ],
    }
    sent = []

    def mock_jev(request):
        sent.append(request)
        questions = json.loads(multipart(request)[0][1].get_payload(decode=True))[
            "questions"
        ]
        answers = {}
        for i, (_, _, fg) in enumerate(conf_bg_fg[:5]):
            criteria = questions[f"sku_{i}"]["criteria"]
            preferred = next(
                k for k, v in criteria.items() if v == NAMES["b" if i == 0 else "h"]
            )
            answers[f"sku_{i}"] = {
                "choice": preferred,
                "probabilities": {
                    k: (0.60 if i == 0 else 0.99)
                    if k == preferred
                    else (0.40 if i == 0 and v == NAMES["a"] else 0)
                    for k, v in criteria.items()
                },
            }
            answers[f"fg_{i}"] = {"noul": fg}
        assert len(questions) == 10  # Proposals outside both paths never reach the API.
        return {"model": hybrid.EXPECTED_MODEL, "answers": answers}, 30.0

    mode = "dual_head_scene_batch"
    cache = hybrid.ResponseCache(tmp_path / "responses", mock_jev)
    observed = hybrid.observe(scene, mode, NAMES, "mock", cache)
    assert len(sent) == 1
    assert observed["answers"][1]["fg_noul"] == 0.50
    assert observed["answers"][5:] == [None, None]
    assert (
        hybrid.observe(
            scene, mode, NAMES, "", hybrid.ResponseCache(cache.root, offline=True)
        )
        == observed
    )
    summary, logs = hybrid.score([scene], mode, [observed])
    expected = eh.scene_metrics(
        items,
        [
            {"bbox": boxes[0], "ranked_skus": ["a"]},
            {"bbox": boxes[1], "ranked_skus": ["h"]},
        ],
    )
    assert {key: summary[key] for key in expected} == expected
    assert [row["selected_sku"] for row in logs] == [
        "a",
        "h",
        None,
        None,
        None,
        None,
        None,
    ]
    assert summary["shortlist_k"] == 8
    assert summary["shortlist_recall"] == summary["calls_per_basket"] == 1
    assert summary["added_scene_p95_ms"] == 40.0
    pure_jev, _ = hybrid.score([scene], mode, [observed], fusion=(1.0, 0.02))
    assert pure_jev["top1"] == pure_jev["end_to_end_f1"] == 0.5
    tightened, _ = hybrid.score(
        [scene], mode, [observed], dual_head=hybrid.DualHeadConfig(relaxed_fg_min=0.51)
    )
    assert tightened["predicted_items"] == 1
    assert tightened["exact_count_rate"] == 0

    empty = scene | {"predictions": [], "text_retrieval_ms": 0, "ocr_ms": 0}
    skipped = hybrid.observe(empty, mode, NAMES, "mock", cache)
    assert skipped == {"answers": [], "calls": []}
    empty_metrics, _ = hybrid.score([empty], mode, [skipped])
    assert empty_metrics["calls"] == empty_metrics["predicted_items"] == 0


@pytest.mark.parametrize(
    "foreground", [None, {}, {"noul": True}, {"noul": -0.1}, {"noul": float("nan")}]
)
def test_dual_head_rejects_missing_or_invalid_foreground(foreground):
    raw = {"model": hybrid.EXPECTED_MODEL, "answers": {"sku_0": {"choice": "a"}}}
    if foreground is not None:
        raw["answers"]["fg_0"] = foreground
    with pytest.raises(ValueError, match="foreground"):
        hybrid.decode_answers(raw, {"sku_0": {"a": "sku"}}, {"sku_0": "fg_0"})


def test_dual_head_cli_wires_relaxed_detector_ocr_and_cached_single_call(
    tmp_path, monkeypatch
):
    image = Image.new("RGB", (200, 200))
    box = [50, 50, 90, 100]
    rows = [
        {
            "scene_id": "basket",
            "items": [{"bbox": box, "sku_id": "h"}],
            "image_path": "test.jpg",
            "image_sha256": "mock",
        }
    ]
    gallery = tmp_path / "gallery"
    gallery.mkdir()
    hybrid.write_json(gallery / "references_index.json", {"references": []})
    catalog = tmp_path / "catalog.json"
    hybrid.write_json(
        catalog,
        {
            "skus": [
                {
                    "id": sku,
                    "name_vi": "Đậu phộng 75g" if sku == "h" else f"Tên {sku}",
                    "name_en": f"English {sku}",
                }
                for sku in NAMES
            ]
        },
    )
    artifact = tmp_path / "model.onnx"
    artifact.touch()
    cfg = tmp_path / "vision.json"
    hybrid.write_json(cfg, {"detector_conf": 0.50, "background_threshold": 0.48})
    manifest = {"seen_skus": list(NAMES)}
    monkeypatch.setattr(hybrid, "OUTPUT", tmp_path)
    monkeypatch.setattr(hybrid, "SIGLIP_SNAPSHOT", tmp_path / "absent")
    monkeypatch.setattr(eh, "verify_integrity", lambda **kwargs: manifest)
    monkeypatch.setattr(eh, "load_split", lambda *args: rows)
    monkeypatch.setattr(eh, "read_scene", lambda *args: image)

    class Detector:
        def get_inputs(self):
            return [
                SimpleNamespace(name="x", shape=[1, 3, 200, 200], type="tensor(float)")
            ]

        def run(self, *args):
            return [np.array([[[70, 75, 40, 50, 0.30], [160, 160, 20, 20, 0.20]]])]

    monkeypatch.setattr(hybrid.VisualCache, "sessions", lambda self: (Detector(), None))
    monkeypatch.setattr(eh, "_embed_boxes", lambda *args: (np.array([[1.0, 0.0]]), 2.0))
    monkeypatch.setattr(
        hybrid.VisualCache,
        "enroll",
        lambda *args: (
            {
                sku: np.array([[math.cos(angle), math.sin(angle)]])
                for sku, angle in zip(NAMES, np.arange(8) / 10 + 1.05, strict=True)
            },
            "test-gallery",
        ),
    )
    invocations = []

    def read_ocr(crop):
        assert min(crop.size) == 220
        invocations.append("ocr")
        return "Đậu phộng 75 g"

    def rank(crops, names):
        assert len(crops) == 1 and crops[0].size == (384, 384)
        invocations.append("text")
        return [list("abcdefg")], 3.0

    def send(request, **kwargs):
        payload = json.loads(multipart(request)[0][1].get_payload(decode=True))
        assert list(payload["questions"]) == ["sku_0", "fg_0"]
        item = payload["state"]["items"]["item_0"]
        assert item["norm_bbox"] == [0.25, 0.25, 0.45, 0.5]
        assert item["ocr_hint"] == "75g dau phong"
        criteria = payload["questions"]["sku_0"]["criteria"]
        key = next(
            k for k, value in criteria.items() if value == "Đậu phộng 75g / English h"
        )
        invocations.append("jev")
        return io.BytesIO(
            hybrid.json_bytes(
                {
                    "model": hybrid.EXPECTED_MODEL,
                    "answers": {
                        "sku_0": {
                            "choice": key,
                            "probabilities": {k: float(k == key) for k in criteria},
                        },
                        "fg_0": {"noul": 0.8},
                    },
                }
            )
        )

    monkeypatch.setattr(hybrid, "load_ocr", lambda: ("mock-ocr", read_ocr))
    monkeypatch.setattr(
        hybrid, "TextRetriever", lambda *args: SimpleNamespace(rank=rank)
    )
    monkeypatch.setattr(hybrid, "typesafe_key", lambda path: "mock-key")
    monkeypatch.setattr(hybrid, "urlopen", send)
    mode = "dual_head_scene_batch"
    argv = [
        "--mode",
        mode,
        "--gallery",
        "v2",
        "--v2-gallery",
        str(gallery),
        "--catalog",
        str(catalog),
        "--config",
        str(cfg),
        "--detector",
        str(artifact),
        "--embedder",
        str(artifact),
        "--output",
        str(tmp_path),
    ]
    assert hybrid.main(argv) == 0
    assert invocations == ["ocr", "text", "jev"]
    assert hybrid.main([*argv, "--offline"]) == 0
    assert invocations == ["ocr", "text", "jev"]
    [report] = tmp_path.glob(f"*{mode}*_results.json")
    metrics = hybrid.read_json(report)["groups"]["v2/val_dev"]["scores"][mode]
    assert (
        metrics["end_to_end_f1"]
        == metrics["exact_count_rate"]
        == metrics["calls_per_basket"]
        == 1
    )
