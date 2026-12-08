import io
import json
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
