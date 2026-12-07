"""Comprehensive contract & gating tests for ml/gate/ (#491).

Synthesizes valid and broken ONNX graphs on the fly via ``onnx.helper`` —
zero PyTorch, zero network access, zero secrets required.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import onnx
import pytest
import yaml
from onnx import TensorProto, helper, numpy_helper
from PIL import Image

from ml.gate.contract import (
    ContractVerificationError,
    DetectorContract,
    EmbedderContract,
    verify_detector_contract,
    verify_embedder_contract,
)
from ml.gate.evaluate_gate import (
    EXIT_CONTRACT_ERROR,
    EXIT_GATE_FAIL,
    EXIT_PASS,
    compute_roc_auc_numpy,
    main as gate_main,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Synthetic ONNX Model Builders
# ---------------------------------------------------------------------------


def _build_pooled_embedder_onnx(
    path: Path,
    dim: int = 768,
    side: int = 224,
    input_name: str = "pixel_values",
    output_name: str = "output",
    opset: int = 17,
    emit_nan: bool = False,
) -> Path:
    """Build [B, 3, side, side] -> [B, dim] colour-sensitive embedder ONNX."""
    rng = np.random.default_rng(42)
    # Orthogonal-ish projection from 3 RGB channels to `dim`
    w = rng.standard_normal((3, dim)).astype(np.float32)
    if emit_nan:
        w[0, 0] = np.nan
    b = np.full((1, dim), 0.05, dtype=np.float32)

    w_init = numpy_helper.from_array(w, name="W")
    b_init = numpy_helper.from_array(b, name="B")

    n_mean = helper.make_node(
        "ReduceMean", inputs=[input_name], outputs=["rgb_mean"], axes=[2, 3], keepdims=0
    )
    n_mm = helper.make_node("MatMul", inputs=["rgb_mean", "W"], outputs=["proj"])
    n_add = helper.make_node("Add", inputs=["proj", "B"], outputs=[output_name])

    inp = helper.make_tensor_value_info(input_name, TensorProto.FLOAT, ["B", 3, side, side])
    out = helper.make_tensor_value_info(output_name, TensorProto.FLOAT, ["B", dim])
    graph = helper.make_graph(
        [n_mean, n_mm, n_add],
        "synthetic_pooled_embedder",
        [inp],
        [out],
        initializer=[w_init, b_init],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
    model.ir_version = 9
    onnx.save(model, str(path))
    return path


def _build_cls_embedder_onnx(
    path: Path,
    dim: int = 384,
    side: int = 112,
    tokens: int = 65,
    input_name: str = "pixel_values",
    output_name: str = "last_hidden_state",
    opset: int = 17,
) -> Path:
    """Build [B, 3, side, side] -> [B, tokens, dim] CLS-token embedder ONNX."""
    rng = np.random.default_rng(7)
    w = rng.standard_normal((3, dim)).astype(np.float32)
    b = np.full((1, dim), 0.05, dtype=np.float32)

    w_init = numpy_helper.from_array(w, name="W")
    b_init = numpy_helper.from_array(b, name="B")
    axes_unsq = numpy_helper.from_array(np.array([1], dtype=np.int64), name="axes_unsq")
    repeats = numpy_helper.from_array(np.array([1, tokens, 1], dtype=np.int64), name="repeats")

    n_mean = helper.make_node(
        "ReduceMean", inputs=[input_name], outputs=["rgb_mean"], axes=[2, 3], keepdims=0
    )
    n_mm = helper.make_node("MatMul", inputs=["rgb_mean", "W"], outputs=["proj"])
    n_add = helper.make_node("Add", inputs=["proj", "B"], outputs=["vec"])
    n_unsq = helper.make_node("Unsqueeze", inputs=["vec", "axes_unsq"], outputs=["vec3d"])
    n_tile = helper.make_node("Tile", inputs=["vec3d", "repeats"], outputs=[output_name])

    inp = helper.make_tensor_value_info(input_name, TensorProto.FLOAT, ["B", 3, side, side])
    out = helper.make_tensor_value_info(output_name, TensorProto.FLOAT, ["B", tokens, dim])
    graph = helper.make_graph(
        [n_mean, n_mm, n_add, n_unsq, n_tile],
        "synthetic_cls_embedder",
        [inp],
        [out],
        initializer=[w_init, b_init, axes_unsq, repeats],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
    model.ir_version = 9
    onnx.save(model, str(path))
    return path


def _build_yolo_raw_detector_onnx(
    path: Path,
    imgsz: int = 640,
    num_anchors: int = 8400,
    box_cxcywh: tuple[float, float, float, float] = (320.0, 320.0, 256.0, 256.0),
    conf: float = 0.95,
    opset: int = 17,
) -> Path:
    """Build [1, 3, 640, 640] -> output0 [1, 5, 8400] YOLO raw detector ONNX."""
    raw = np.zeros((1, 5, num_anchors), dtype=np.float32)
    raw[0, 0, 0] = box_cxcywh[0]
    raw[0, 1, 0] = box_cxcywh[1]
    raw[0, 2, 0] = box_cxcywh[2]
    raw[0, 3, 0] = box_cxcywh[3]
    raw[0, 4, 0] = conf

    c_raw = numpy_helper.from_array(raw, name="C_raw")
    c_zero = numpy_helper.from_array(np.array([0.0], dtype=np.float32), name="C_zero")

    # Tie input to output via 0 * mean(images) + C_raw so graph has valid dataflow
    if opset >= 18:
        axes_all = numpy_helper.from_array(np.array([0, 1, 2, 3], dtype=np.int64), name="axes_all")
        n_mean = helper.make_node("ReduceMean", inputs=["images", "axes_all"], outputs=["m"], keepdims=0)
        inits = [c_raw, c_zero, axes_all]
    else:
        n_mean = helper.make_node("ReduceMean", inputs=["images"], outputs=["m"], axes=[0, 1, 2, 3], keepdims=0)
        inits = [c_raw, c_zero]
    n_mul = helper.make_node("Mul", inputs=["m", "C_zero"], outputs=["z"])
    n_add = helper.make_node("Add", inputs=["C_raw", "z"], outputs=["output0"])

    inp = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, imgsz, imgsz])
    out = helper.make_tensor_value_info("output0", TensorProto.FLOAT, [1, 5, num_anchors])
    graph = helper.make_graph(
        [n_mean, n_mul, n_add],
        "synthetic_yolo_raw",
        [inp],
        [out],
        initializer=inits,
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
    model.ir_version = 9
    onnx.save(model, str(path))
    return path


def _build_rtdetr_detector_onnx(
    path: Path,
    imgsz: int = 640,
    num_queries: int = 300,
    box_norm_cxcywh: tuple[float, float, float, float] = (0.5, 0.5, 0.4, 0.4),
    opset: int = 17,
) -> Path:
    """Build [1, 3, 640, 640] -> logits [1, 300, 1], boxes [1, 300, 4] RT-DETR ONNX."""
    logits = np.full((1, num_queries, 1), -6.0, dtype=np.float32)
    logits[0, 0, 0] = 6.0  # sigmoid(6.0) ~= 0.9975
    boxes = np.zeros((1, num_queries, 4), dtype=np.float32)
    boxes[0, 0, :] = np.array(box_norm_cxcywh, dtype=np.float32)

    c_logits = numpy_helper.from_array(logits, name="C_logits")
    c_boxes = numpy_helper.from_array(boxes, name="C_boxes")
    c_zero = numpy_helper.from_array(np.array([0.0], dtype=np.float32), name="C_zero")

    n_mean = helper.make_node("ReduceMean", inputs=["images"], outputs=["m"], axes=[0, 1, 2, 3], keepdims=0)
    n_mul = helper.make_node("Mul", inputs=["m", "C_zero"], outputs=["z"])
    n_add_l = helper.make_node("Add", inputs=["C_logits", "z"], outputs=["logits"])
    n_add_b = helper.make_node("Add", inputs=["C_boxes", "z"], outputs=["boxes"])

    inp = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, imgsz, imgsz])
    out_l = helper.make_tensor_value_info("logits", TensorProto.FLOAT, [1, num_queries, 1])
    out_b = helper.make_tensor_value_info("boxes", TensorProto.FLOAT, [1, num_queries, 4])
    graph = helper.make_graph(
        [n_mean, n_mul, n_add_l, n_add_b],
        "synthetic_rtdetr",
        [inp],
        [out_l, out_b],
        initializer=[c_logits, c_boxes, c_zero],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
    model.ir_version = 9
    onnx.save(model, str(path))
    return path


# ---------------------------------------------------------------------------
# Synthetic Dataset Fixture
# ---------------------------------------------------------------------------


def _save_solid_jpg(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (200, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="JPEG", quality=98)


@pytest.fixture()
def synthetic_dataset(tmp_path: Path) -> Path:
    ds = tmp_path / "dataset"

    # Detector splits (square 200x200 images with centered GT box cx=0.5, cy=0.5, w=0.4, h=0.4)
    for split in ("test", "openset_test"):
        for idx in range(4):
            img_p = ds / "detector" / "images" / split / f"vn_{split}_{idx:04d}.jpg"
            lbl_p = ds / "detector" / "labels" / split / f"vn_{split}_{idx:04d}.txt"
            _save_solid_jpg(img_p, (220, 40, 40), size=(200, 200))
            lbl_p.parent.mkdir(parents=True, exist_ok=True)
            lbl_p.write_text("0 0.5 0.5 0.4 0.4\n", encoding="utf-8")

    # Multiclass checkout test split for end-to-end evaluation
    seen_skus = [
        ("sku_red", (230, 30, 30), "group_a"),
        ("sku_green", (30, 230, 30), "group_a"),
        ("sku_blue", (30, 30, 230), "group_b"),
        ("sku_yellow", (230, 230, 30), "group_b"),
    ]
    mc_yaml = {
        "path": "multiclass",
        "names": {i: s[0] for i, s in enumerate(seen_skus)},
    }
    (ds / "detector" / "data_multiclass.yaml").write_text(
        yaml.safe_dump(mc_yaml), encoding="utf-8"
    )
    for idx, (sku_name, rgb, _grp) in enumerate(seen_skus):
        img_p = ds / "detector" / "multiclass" / "images" / "test" / f"vn_test_{idx:04d}.jpg"
        lbl_p = ds / "detector" / "multiclass" / "labels" / "test" / f"vn_test_{idx:04d}.txt"
        _save_solid_jpg(img_p, rgb, size=(200, 200))
        lbl_p.parent.mkdir(parents=True, exist_ok=True)
        lbl_p.write_text(f"{idx} 0.5 0.5 0.4 0.4\n", encoding="utf-8")

    # Embedder a1_seen
    seen_dir = ds / "embedder" / "a1_seen"
    seen_refs: list[dict[str, Any]] = []
    seen_queries: list[dict[str, Any]] = []
    for sku_name, rgb, grp in seen_skus:
        ref_rel = f"enroll/{sku_name}/00.jpg"
        _save_solid_jpg(seen_dir / ref_rel, rgb, size=(120, 120))
        seen_refs.append({"product_id": sku_name, "image": ref_rel, "lookalike_group": grp})
        for qi in range(2):
            q_rel = f"checkout/{sku_name}_{qi}.jpg"
            _save_solid_jpg(seen_dir / q_rel, rgb, size=(120, 120))
            seen_queries.append(
                {
                    "product_id": sku_name,
                    "image": q_rel,
                    "bbox": [10.0, 10.0, 100.0, 100.0],
                    "lookalike_group": grp,
                }
            )
    (seen_dir / "metadata.json").write_text(
        json.dumps({"references": seen_refs, "queries": seen_queries}, indent=2),
        encoding="utf-8",
    )

    # Embedder a1_openset (2 open-set SKUs + 2 unknown queries)
    os_dir = ds / "embedder" / "a1_openset"
    os_skus = [
        ("os_cyan", (20, 230, 230), "os_group"),
        ("os_magenta", (230, 20, 230), "os_group"),
    ]
    os_refs: list[dict[str, Any]] = []
    os_queries: list[dict[str, Any]] = []
    for sku_name, rgb, grp in os_skus:
        ref_rel = f"enroll/{sku_name}/00.jpg"
        _save_solid_jpg(os_dir / ref_rel, rgb, size=(120, 120))
        os_refs.append({"product_id": sku_name, "image": ref_rel, "lookalike_group": grp})
        q_rel = f"checkout/{sku_name}_0.jpg"
        _save_solid_jpg(os_dir / q_rel, rgb, size=(120, 120))
        os_queries.append({"product_id": sku_name, "image": q_rel, "lookalike_group": grp})

    # Unknown queries have very different colours (dark grey / white) so cosine sim < known
    unk_queries: list[dict[str, Any]] = []
    for ui, rgb in enumerate([(20, 20, 20), (240, 240, 240)]):
        u_rel = f"unknown_checkout/unk_{ui}.jpg"
        _save_solid_jpg(os_dir / u_rel, rgb, size=(120, 120))
        unk_queries.append({"product_id": "__unknown__", "image": u_rel})

    (os_dir / "openset_eval.json").write_text(
        json.dumps(
            {
                "references": os_refs,
                "queries": os_queries,
                "unknown_queries": unk_queries,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return ds


# ---------------------------------------------------------------------------
# Unit & Integration Tests
# ---------------------------------------------------------------------------


def test_yaml_configs_are_valid() -> None:
    for rel in (
        ".github/workflows/ml-accuracy-gate.yml",
        "ml/gate/registry.yaml",
        "ml/gate/thresholds.yaml",
    ):
        data = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert isinstance(data, dict) and len(data) > 0


def test_pure_numpy_roc_auc() -> None:
    assert compute_roc_auc_numpy(np.array([1, 1, 0, 0]), np.array([0.9, 0.8, 0.2, 0.1])) == pytest.approx(1.0)
    assert compute_roc_auc_numpy(np.array([1, 1, 0, 0]), np.array([0.1, 0.2, 0.8, 0.9])) == pytest.approx(0.0)
    assert compute_roc_auc_numpy(np.array([1, 0, 1, 0]), np.array([0.5, 0.5, 0.5, 0.5])) == pytest.approx(0.5)


def test_pooled_768_embedder_passes(tmp_path: Path, synthetic_dataset: Path) -> None:
    model_p = _build_pooled_embedder_onnx(tmp_path / "siglip_synth.onnx", dim=768, side=224)
    out_json = tmp_path / "report.json"
    out_md = tmp_path / "scorecard.md"

    rc = gate_main(
        [
            "--embedder",
            str(model_p),
            "--embedder-preset",
            "siglip2-b16-224",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    assert report["metrics"]["embedder"]["seen_top1"] == 1.0
    assert report["metrics"]["embedder"]["lookalike_top1"] == 1.0
    assert report["metrics"]["embedder"]["openset_top1"] == 1.0
    assert report["metrics"]["embedder"]["unknown_auroc"] >= 0.85
    assert "ML Accuracy Gate Scorecard" in out_md.read_text(encoding="utf-8")


def test_cls_384_embedder_passes(tmp_path: Path, synthetic_dataset: Path) -> None:
    model_p = _build_cls_embedder_onnx(tmp_path / "dino_synth.onnx", dim=384, side=112)
    out_json = tmp_path / "report_cls.json"

    rc = gate_main(
        [
            "--embedder",
            str(model_p),
            "--embedder-preset",
            "dinov2-vits14-112",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["metrics"]["embedder"]["seen_top1"] == 1.0
    assert report["contracts"]["embedder"]["verification"]["output_shapes_observed"]["last_hidden_state"] == [1, 65, 384]


def test_yolo_raw_detector_passes(tmp_path: Path, synthetic_dataset: Path) -> None:
    model_p = _build_yolo_raw_detector_onnx(tmp_path / "yolo_synth.onnx")
    out_json = tmp_path / "report_yolo.json"

    rc = gate_main(
        [
            "--detector",
            str(model_p),
            "--detector-preset",
            "yolo11-nc1-640",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["metrics"]["detector"]["checkout_map50"] == 1.0
    assert report["metrics"]["detector"]["checkout_recall"] == 1.0
    assert report["metrics"]["detector"]["openset_recall"] == 1.0
    assert report["metrics"]["detector"]["openset_precision"] == 1.0


def test_rtdetr_detector_passes(tmp_path: Path, synthetic_dataset: Path) -> None:
    model_p = _build_rtdetr_detector_onnx(tmp_path / "rtdetr_synth.onnx")
    out_json = tmp_path / "report_rtdetr.json"

    rc = gate_main(
        [
            "--detector",
            str(model_p),
            "--detector-preset",
            "rtdetr-nc1-640",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["metrics"]["detector"]["checkout_map50"] == 1.0
    assert report["metrics"]["detector"]["openset_recall"] == 1.0


def test_end_to_end_pipeline_passes(tmp_path: Path, synthetic_dataset: Path) -> None:
    det_p = _build_yolo_raw_detector_onnx(tmp_path / "yolo_e2e.onnx")
    emb_p = _build_pooled_embedder_onnx(tmp_path / "siglip_e2e.onnx", dim=768, side=224)
    out_json = tmp_path / "report_e2e.json"

    rc = gate_main(
        [
            "--detector",
            str(det_p),
            "--detector-preset",
            "yolo11-nc1-640",
            "--embedder",
            str(emb_p),
            "--embedder-preset",
            "siglip2-b16-224",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["mode"] == "end_to_end"
    assert report["metrics"]["end_to_end"]["checkout_f1"] == 1.0
    assert report["metrics"]["end_to_end"]["projected_5crop_scan_ms"] >= 0.0


def test_custom_contract_override_json(tmp_path: Path, synthetic_dataset: Path) -> None:
    model_p = _build_pooled_embedder_onnx(
        tmp_path / "custom_emb.onnx",
        dim=512,
        side=160,
        input_name="img_in",
        output_name="emb_out",
    )
    override = json.dumps(
        {
            "input_name": "img_in",
            "output_name": "emb_out",
            "pooling": "pooled",
            "dim": 512,
            "side": 160,
        }
    )
    rc = gate_main(
        [
            "--embedder",
            str(model_p),
            "--embedder-preset",
            "custom",
            "--contract-override-json",
            override,
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_PASS


def test_broken_contracts_exit_2(tmp_path: Path, synthetic_dataset: Path) -> None:
    # 1. Wrong output name
    bad_out = _build_pooled_embedder_onnx(tmp_path / "bad_out.onnx", output_name="wrong_name")
    assert (
        gate_main(
            [
                "--embedder",
                str(bad_out),
                "--embedder-preset",
                "siglip2-b16-224",
                "--dataset",
                str(synthetic_dataset),
                "--no-github-summary",
            ]
        )
        == EXIT_CONTRACT_ERROR
    )

    # 2. Wrong embedding dim (512 vs expected 768)
    bad_dim = _build_pooled_embedder_onnx(tmp_path / "bad_dim.onnx", dim=512)
    assert (
        gate_main(
            [
                "--embedder",
                str(bad_dim),
                "--embedder-preset",
                "siglip2-b16-224",
                "--dataset",
                str(synthetic_dataset),
                "--no-github-summary",
            ]
        )
        == EXIT_CONTRACT_ERROR
    )

    # 3. NaN output
    bad_nan = _build_pooled_embedder_onnx(tmp_path / "bad_nan.onnx", emit_nan=True)
    with pytest.raises(ContractVerificationError, match="NaN or Inf"):
        verify_embedder_contract(bad_nan, EmbedderContract(name="nan_test", uri=str(bad_nan)))
    assert (
        gate_main(
            [
                "--embedder",
                str(bad_nan),
                "--embedder-preset",
                "siglip2-b16-224",
                "--dataset",
                str(synthetic_dataset),
                "--no-github-summary",
            ]
        )
        == EXIT_CONTRACT_ERROR
    )

    # 4. Opset exceeds max_opset
    bad_opset = _build_yolo_raw_detector_onnx(tmp_path / "bad_opset.onnx", opset=18)
    with pytest.raises(ContractVerificationError, match="opset 18 exceeds"):
        verify_detector_contract(bad_opset, DetectorContract(name="opset_test", uri=str(bad_opset), max_opset=17))


def test_threshold_failure_exits_1(tmp_path: Path, synthetic_dataset: Path) -> None:
    # Detector outputting off-target box (IoU=0 with GT) -> checkout_map50=0.0 -> EXIT_GATE_FAIL (1)
    bad_box_det = _build_yolo_raw_detector_onnx(
        tmp_path / "bad_box_yolo.onnx",
        box_cxcywh=(30.0, 30.0, 20.0, 20.0),
    )
    out_json = tmp_path / "fail_threshold.json"
    rc = gate_main(
        [
            "--detector",
            str(bad_box_det),
            "--detector-preset",
            "yolo11-nc1-640",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_GATE_FAIL
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["status"] == "FAIL"
    assert report["metrics"]["detector"]["checkout_map50"] == 0.0


def test_baseline_regression_exits_1(tmp_path: Path, synthetic_dataset: Path) -> None:
    # Build detector that passes threshold (e.g. map50=1.0), then pass a baseline with 1.05
    # OR build a slightly imperfect threshold file + baseline 0.99 vs actual 0.95 -> regression > 1.0pp!
    det_p = _build_yolo_raw_detector_onnx(tmp_path / "reg_yolo.onnx")
    baseline_p = tmp_path / "baseline.json"
    # Simulate a baseline where checkout_map50 was 1.05 (5pp higher than actual 1.0)
    baseline_p.write_text(
        json.dumps({"detector": {"checkout_map50": 1.05}}),
        encoding="utf-8",
    )
    out_json = tmp_path / "fail_reg.json"
    rc = gate_main(
        [
            "--detector",
            str(det_p),
            "--detector-preset",
            "yolo11-nc1-640",
            "--dataset",
            str(synthetic_dataset),
            "--tier",
            "smoke",
            "--baseline-json",
            str(baseline_p),
            "--max-regression-pp",
            "1.0",
            "--output-json",
            str(out_json),
            "--no-github-summary",
        ]
    )
    assert rc == EXIT_GATE_FAIL
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["status"] == "FAIL"
    reg_checks = [c for c in report["checks"] if not c["regression_passed"]]
    assert len(reg_checks) == 1
    assert reg_checks[0]["metric"] == "checkout_map50"
