"""Real-photo evaluation (ADR 0013): score synthetic-trained models on real phone photos.

eval_harness.py stays byte-identical so the Gemini-era benchmark lock remains valid; this
module reuses its detector, embedder, matching and config code. Use --unlock-test only
for the final check; every unlock is appended to a hash-chained log.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import platform
import random
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

if __package__ in {None, ""}:
    import eval_harness as eh
    from postproc_sweep import detect_all, select
    from synth_constants import composite_rgb
else:
    from . import eval_harness as eh
    from .postproc_sweep import detect_all, select
    from .synth_constants import composite_rgb

HERE = Path(__file__).resolve().parent
REAL_MANIFEST = HERE / "real_manifest.json"
REAL_ROOT = Path.home() / ".cache" / "taphoa-ml" / "real_benchmark"
UNLOCK_LOG = HERE / "real_test_unlocks.jsonl"
SCENE_SPLITS = ("real_dev", "real_test")
REAL_SPLITS = (*SCENE_SPLITS, "ref_session")
REF_VIEWS = ("front", "back", "angle45", "tilted")
FOCI = ("seen", "unseen", "all_incl_unseen")
PRIMARY = "real_dev_seen_f1"
BOOTSTRAP_N = 2000
BOOTSTRAP_SEED = 0
MIN_LATENCY_RUNS = 20
# Crop size = sqrt(box area / image area).
SIZE_BUCKETS = ((0.10, "small"), (0.20, "medium"), (float("inf"), "large"))
METADATA_BREAKDOWNS = ("phone", "lighting", "session_id")
GENESIS = "0" * 64


def harness_digests() -> dict[str, str]:
    return {path.name: eh.sha256_file(path) for path in (Path(eh.__file__), Path(__file__))}


# ---------------------------------------------------------------- manifest and integrity


def _read_split(root: Path, meta: dict[str, Any], name: str) -> list[dict[str, Any]]:
    raw = eh._relative_path(root, meta["path"]).read_bytes()
    eh._check_digest(hashlib.sha256(raw).hexdigest(), meta["sha256"], name)
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{name} must be a nonempty list")
    if {row["session_id"] for row in rows} != set(meta["sessions"]):
        raise ValueError(f"Session membership differs from manifest in {name}")
    return rows


def verify_real_integrity(manifest_path: Path = REAL_MANIFEST, root: Path = REAL_ROOT) -> dict[str, Any]:
    """Verify the lock, harness digests, session separation and reference coverage."""
    manifest_path, root = Path(manifest_path), Path(root)
    lock_path = manifest_path.with_suffix(".sha256")
    expected = lock_path.read_text(encoding="utf-8").split()
    if not expected or not re.fullmatch(r"[0-9a-f]{64}", expected[0]):
        raise ValueError(f"Invalid SHA-256 lock: {lock_path}")
    raw = manifest_path.read_bytes()
    eh._check_digest(hashlib.sha256(raw).hexdigest(), expected[0], manifest_path.name)
    manifest = json.loads(raw)
    if (
        manifest.get("schema_version") != 1 or manifest.get("kind") != "real_photo"
        or set(manifest.get("splits", {})) != set(REAL_SPLITS)
    ):
        raise ValueError("Unsupported real-photo manifest schema or missing splits")
    actual = harness_digests()
    if set(manifest["harness_sha256"]) != set(actual):
        raise ValueError("Manifest must lock eval_harness.py and real_eval.py")
    for name, digest in actual.items():
        eh._check_digest(digest, manifest["harness_sha256"][name], name)

    seen, unseen = set(manifest["seen_skus"]), set(manifest["unseen_skus"])
    if not seen or not unseen or seen & unseen:
        raise ValueError("Real-photo SKU groups must be nonempty and disjoint")
    ks = manifest["few_shot"]["ks"]
    if not ks or any(type(k) is not int or k <= 0 for k in ks) or ks != sorted(set(ks)):
        raise ValueError("few_shot.ks must be strictly increasing positive integers")
    for group, skus in manifest["lookalike_groups"].items():
        if len(skus) < 2 or set(skus) - (seen | unseen):
            raise ValueError(f"Invalid look-alike group: {group}")

    session_owner: dict[str, str] = {}
    image_owner: dict[str, str] = {}
    rows_by_split = {}
    for name in REAL_SPLITS:
        rows = rows_by_split[name] = _read_split(root, manifest["splits"][name], name)
        for session in {row["session_id"] for row in rows}:
            if session in session_owner:
                raise ValueError(f"Session {session} appears in {session_owner[session]} and {name}")
            session_owner[session] = name
        for row in rows:
            if row["image_sha256"] in image_owner:
                raise ValueError(f"Image {row['image_path']} is reused ({image_owner[row['image_sha256']]}, {name})")
            image_owner[row["image_sha256"]] = name
    for name in SCENE_SPLITS:
        rows = rows_by_split[name]
        if len({row["scene_id"] for row in rows}) != len(rows):
            raise ValueError(f"Duplicate scene IDs in {name}")
        for row in rows:
            if not row.get("phone") or {item["sku_id"] for item in row["items"]} - (seen | unseen):
                raise ValueError(f"Missing phone or unknown SKU in {row['scene_id']} ({name})")
    refs = rows_by_split["ref_session"]
    if len({(ref["sku_id"], ref["view"]) for ref in refs}) != len(refs) or any(
        ref["view"] not in REF_VIEWS for ref in refs
    ):
        raise ValueError(f"ref_session needs unique (sku_id, view) pairs with views from {REF_VIEWS}")
    counts = Counter(ref["sku_id"] for ref in refs)
    short = sorted(sku for sku in seen | unseen if counts[sku] < ks[-1])
    if short or set(counts) - (seen | unseen):
        raise ValueError(f"Every SKU needs at least {ks[-1]} references; short: {short[:5]}")
    return manifest


def write_manifest(
    root: Path, manifest_path: Path, *, scenes: dict[str, list], refs: list, seen: list[str],
    unseen: list[str], lookalike_groups: dict[str, list[str]], placeholder: bool,
    ks: tuple[int, ...] = (1, 2, 4), few_shot_seed: int = 0,
) -> dict[str, Any]:
    """Write split files, the manifest and its .sha256 lock, then verify them."""
    root, manifest_path = Path(root), Path(manifest_path)
    splits = {}
    for name, rows in (*scenes.items(), ("ref_session", refs)):
        path = root / "splits" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        splits[name] = {
            "path": path.relative_to(root).as_posix(), "sha256": eh.sha256_file(path),
            "sessions": sorted({row["session_id"] for row in rows}), "rows": len(rows),
        }
    manifest = {
        "schema_version": 1, "kind": "real_photo", "placeholder": placeholder,
        "harness_sha256": harness_digests(), "seen_skus": sorted(seen), "unseen_skus": sorted(unseen),
        "lookalike_groups": lookalike_groups, "few_shot": {"ks": list(ks), "seed": few_shot_seed},
        "splits": splits,
    }
    payload = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()
    manifest_path.write_bytes(payload)
    manifest_path.with_suffix(".sha256").write_text(
        f"{hashlib.sha256(payload).hexdigest()}  {manifest_path.name}\n", encoding="utf-8"
    )
    return verify_real_integrity(manifest_path, root)


def load_real_split(
    root: Path, manifest: dict[str, Any], name: str, *, unlock_test: bool = False
) -> list[dict[str, Any]]:
    if name == "real_test" and not unlock_test:
        raise ValueError("real_test is sealed; it requires --unlock-test")
    return _read_split(Path(root), manifest["splits"][name], name)


# ---------------------------------------------------------------- unlock log


def verify_unlock_log(path: Path) -> str:
    """Return the digest of the last entry; raise if any line was edited or removed."""
    previous = GENESIS
    if not Path(path).exists():
        return previous
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if json.loads(line).get("prev_sha256") != previous:
            raise ValueError(f"Unlock log hash chain broken at line {number} of {path}")
        previous = hashlib.sha256(line.encode()).hexdigest()
    return previous


def log_unlock(path: Path, entry: dict[str, Any]) -> int:
    """Append one unlock record and return the total number of unlocks."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        line = json.dumps({"prev_sha256": verify_unlock_log(path), **entry}, sort_keys=True)
        log.write(line + "\n")
        log.flush()
        os.fsync(log.fileno())
    return len(path.read_text(encoding="utf-8").splitlines())


# ---------------------------------------------------------------- statistics


def _f1(tp: Any, fp: Any, fn: Any) -> np.ndarray:
    tp, denominator = np.asarray(tp, float), 2 * np.asarray(tp, float) + fp + fn
    return np.divide(2 * tp, denominator, out=np.zeros_like(denominator, dtype=float), where=denominator > 0)


def _resample(n: int, n_boot: int, seed: int) -> np.ndarray:
    if n == 0:
        raise ValueError("Bootstrap needs at least one scene")
    return np.random.default_rng(seed).integers(0, n, size=(n_boot, n))


def bootstrap_f1(counts: Any, *, n_boot: int = BOOTSTRAP_N, seed: int = BOOTSTRAP_SEED) -> dict[str, Any]:
    """Micro F1 with a per-scene percentile bootstrap 95% CI. counts: (scenes, [tp, fp, fn])."""
    counts = np.asarray(counts, float).reshape(-1, 3)
    replicates = _f1(*counts[_resample(len(counts), n_boot, seed)].sum(axis=1).T)
    low, high = np.percentile(replicates, [2.5, 97.5])
    return {"f1": float(_f1(*counts.sum(axis=0))), "ci95": [float(low), float(high)]}


def paired_delta_f1(
    candidate: Any, reference: Any, *, n_boot: int = BOOTSTRAP_N, seed: int = BOOTSTRAP_SEED
) -> dict[str, Any]:
    """Candidate minus reference micro F1, resampling the same scenes for both."""
    candidate = np.asarray(candidate, float).reshape(-1, 3)
    reference = np.asarray(reference, float).reshape(-1, 3)
    if candidate.shape != reference.shape:
        raise ValueError("Paired bootstrap needs the same scenes for both runs")
    index = _resample(len(candidate), n_boot, seed)
    deltas = _f1(*candidate[index].sum(axis=1).T) - _f1(*reference[index].sum(axis=1).T)
    low, high = np.percentile(deltas, [2.5, 97.5])
    point = _f1(*candidate.sum(axis=0)) - _f1(*reference.sum(axis=0))
    return {"delta_f1": float(point), "ci95": [float(low), float(high)], "scenes": len(candidate), "n_boot": n_boot}


def scene_counts(report: dict[str, Any], split: str = "real_dev", focus: str = "seen") -> dict[str, list[int]]:
    return {
        row["scene_id"]: [row[focus][key] for key in ("tp", "fp", "fn")]
        for row in report["splits"][split]["per_scene"]
    }


def compare_reports(
    candidate: dict[str, Any], reference: dict[str, Any], *, split: str = "real_dev", focus: str = "seen",
    n_boot: int = BOOTSTRAP_N, seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Paired ΔF1 (candidate − reference) over the scenes both reports scored."""
    first, second = scene_counts(candidate, split, focus), scene_counts(reference, split, focus)
    if first.keys() != second.keys():
        raise ValueError("Reports scored different scenes; pair only runs on the same manifest")
    ids = sorted(first)
    return paired_delta_f1([first[i] for i in ids], [second[i] for i in ids], n_boot=n_boot, seed=seed)


def strip_unseen(value: Any) -> tuple[Any, Any]:
    """Split a report into (tuning-visible, unseen-only) parts by key name."""
    if isinstance(value, dict):
        kept, hidden = {}, {}
        for key, child in value.items():
            if "unseen" in key:
                hidden[key] = child
                continue
            kept[key], child_hidden = strip_unseen(child)
            if child_hidden:
                hidden[key] = child_hidden
        return kept, hidden or None
    if isinstance(value, list):
        pairs = [strip_unseen(child) for child in value]
        hidden = [part for _, part in pairs]
        return [part for part, _ in pairs], hidden if any(hidden) else None
    return value, None


# ---------------------------------------------------------------- pipeline


def _detect_for_real(detector: Any, image: Image.Image, cfg: dict[str, Any]):
    if cfg.get("joint_background_threshold") is None:
        return eh._detect(detector, image, cfg)[0], None
    boxes, scores, _ = detect_all(detector, image, cfg)
    kept = select(boxes, scores, cfg)
    return boxes[kept], scores[kept]


def predict(boxes: Any, embeddings: Any, gallery: eh.Gallery, cfg: dict[str, Any], *,
            detector_scores: Any = None) -> list[dict[str, Any]]:
    """Rank crops and apply the configured cosine and joint rejection thresholds."""
    if not len(boxes):
        return []
    threshold = cfg["background_threshold"]
    joint = cfg.get("joint_background_threshold")
    if joint is not None and (detector_scores is None or len(detector_scores) != len(boxes)):
        raise ValueError("Joint rejection requires one detector score per box (detector scores missing or misaligned)")
    return [
        {"bbox": box, "ranked_skus": ranked, "score": score}
        for index, (box, (ranked, score)) in enumerate(zip(boxes, gallery.rank(embeddings, cfg), strict=True))
        if (threshold is None or score >= threshold) and (joint is None or detector_scores[index] * score >= joint)
    ]


def _read_image(root: Path, row: dict[str, Any]) -> Image.Image:
    raw = eh._relative_path(root, row["image_path"]).read_bytes()
    eh._check_digest(hashlib.sha256(raw).hexdigest(), row["image_sha256"], row["image_path"])
    with Image.open(io.BytesIO(raw)) as image:
        rgb = composite_rgb(image)
    for item in row.get("items", []):
        x1, y1, x2, y2 = item["bbox"]
        if not (0 <= x1 < x2 <= rgb.width and 0 <= y1 < y2 <= rgb.height):
            raise ValueError(f"Invalid bounding box in {row['scene_id']}: {item['bbox']}")
    return rgb


def ref_subsets(
    refs: list[dict[str, Any]], skus: list[str], ks: list[int], seed: int
) -> dict[int, dict[str, list[int]]]:
    """Nested, seeded k-shot reference indices per SKU (k=1 ⊂ k=2 ⊂ k=4)."""
    by_sku: dict[str, list[int]] = defaultdict(list)
    for index, ref in enumerate(refs):
        by_sku[ref["sku_id"]].append(index)
    order = {}
    for sku in skus:
        ranked = sorted(by_sku[sku], key=lambda i: (REF_VIEWS.index(refs[i]["view"]), refs[i]["image_sha256"]))
        order[sku] = random.Random(f"{seed}:{sku}").sample(ranked, len(ranked))
    return {k: {sku: order[sku][:k] for sku in skus} for k in ks}


def _embed_refs(
    root: Path, refs: list[dict[str, Any]], indices: set[int], embedder: Any, cfg: dict[str, Any]
) -> dict[int, np.ndarray]:
    order, crops = sorted(indices), []
    for index in order:
        image = _read_image(root, refs[index])
        box = refs[index].get("bbox") or [0, 0, image.width, image.height]
        crops.extend(eh._crop(image, box, pad) for pad in cfg["crop_pads"])
    vectors, _ = eh._embed(embedder, crops, cfg)
    vectors = eh._normalize(vectors.reshape(len(order), len(cfg["crop_pads"]), -1).mean(axis=1))
    return dict(zip(order, vectors, strict=True))


def _tp_fp_fn(counts: Counter) -> dict[str, int]:
    tp = counts["recognized"]
    return {"tp": tp, "fp": counts["identity_predictions"] - tp, "fn": counts["identity_ground_truth"] - tp}


def _size_bucket(box: Any, image: Image.Image) -> str:
    x1, y1, x2, y2 = box
    relative = ((x2 - x1) * (y2 - y1) / (image.width * image.height)) ** 0.5
    return next(name for limit, name in SIZE_BUCKETS if relative < limit)


def score_scenes(
    cache: list[tuple[dict[str, Any], Image.Image, np.ndarray, np.ndarray | None, np.ndarray | None]],
    gallery: eh.Gallery, cfg: dict[str, Any], seen: set[str], unseen: set[str],
    lookalike_groups: dict[str, list[str]], *, n_boot: int, seed: int, breakdowns: bool = True,
) -> dict[str, Any]:
    """Per-scene TP/FP/FN, totals with bootstrap CIs and seen-SKU breakdowns."""
    focus_skus = {"seen": seen, "unseen": unseen, "all_incl_unseen": None}
    totals = {focus: Counter() for focus in FOCI}
    slices: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    per_scene = []
    for row, image, boxes, embeddings, detector_scores in cache:
        items = row["items"]
        predictions = predict(boxes, embeddings, gallery, cfg, detector_scores=detector_scores)
        entry = {"scene_id": row["scene_id"], "session_id": row["session_id"], "basket_size": len(items)}
        for focus in FOCI:
            counts = eh._scene_counts(items, predictions, focus_skus=focus_skus[focus])
            totals[focus].update(counts)
            entry[focus] = _tp_fp_fn(counts)
            if focus == "seen":
                seen_counts = counts
        per_scene.append(entry)
        if not breakdowns:
            continue
        slices["basket_size"][str(len(items))].update(seen_counts)
        for key in METADATA_BREAKDOWNS:
            if row.get(key):
                slices[key][str(row[key])].update(seen_counts)
        for _, bucket in SIZE_BUCKETS:
            bucket_items = [item for item in items if _size_bucket(item["bbox"], image) == bucket]
            bucket_predictions = [p for p in predictions if _size_bucket(p["bbox"], image) == bucket]
            if bucket_items or bucket_predictions:
                slices["crop_size"][bucket].update(
                    eh._scene_counts(bucket_items, bucket_predictions, focus_skus=seen)
                )
        for group, skus in lookalike_groups.items():
            if set(skus) & seen:
                slices["lookalike_group"][group].update(
                    eh._scene_counts(items, predictions, focus_skus=set(skus) & seen)
                )
    result: dict[str, Any] = {}
    for focus in FOCI:
        counts = [[scene[focus][key] for key in ("tp", "fp", "fn")] for scene in per_scene]
        result[focus] = eh._summarize(totals[focus]) | {
            "f1_ci95": bootstrap_f1(counts, n_boot=n_boot, seed=seed)["ci95"],
            **_tp_fp_fn(totals[focus]),
        }
    if breakdowns:
        result["breakdowns_seen"] = {
            name: {
                key: eh._summarize(counts) | _tp_fp_fn(counts) for key, counts in sorted(groups.items())
                if counts["identity_ground_truth"] or counts["identity_predictions"]
            }
            for name, groups in sorted(slices.items())
        }
    result["per_scene"] = per_scene
    return result


def model_provenance(path: Path) -> dict[str, Any]:
    """SHA-256 of the exact file plus the last commit touching it when Git tracks it."""
    path = Path(path).absolute()
    try:
        commit = subprocess.run(
            ["git", "log", "-1", "--format=%H", "--", path.name], cwd=path.parent,
            capture_output=True, text=True, check=True,
        ).stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        commit = None
    return {"path": str(path), "sha256": eh.sha256_file(path), "bytes": path.stat().st_size, "git_commit": commit}


def _git_head() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=HERE, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def measure_latency(
    image: Image.Image, detector: Any, embedder: Any, gallery: eh.Gallery, cfg: dict[str, Any], runs: int
) -> dict[str, Any]:
    """Wall-clock detect → crop/embed → rank → threshold on one decoded scene."""
    if runs < MIN_LATENCY_RUNS:
        raise ValueError(f"Latency needs at least {MIN_LATENCY_RUNS} runs")
    timings = []
    for _ in range(runs):
        start = time.perf_counter()
        boxes, scores = _detect_for_real(detector, image, cfg)
        embeddings = eh._embed_boxes(embedder, image, boxes, cfg)[0] if len(boxes) else None
        predict(boxes, embeddings, gallery, cfg, detector_scores=scores)
        timings.append((time.perf_counter() - start) * 1000)
    return {
        "median_ms": float(np.median(timings)), "p90_ms": float(np.percentile(timings, 90)),
        "runs": runs, "detections": len(boxes),
    }


def evaluate_real(
    detector_path: Path, embedder_path: Path, *, manifest_path: Path = REAL_MANIFEST,
    root: Path = REAL_ROOT, config_path: Path | None = None, unlock_test: bool = False,
    unlock_reason: str | None = None, unlock_log: Path = UNLOCK_LOG, compare_to: Path | None = None,
    n_boot: int = BOOTSTRAP_N, seed: int = BOOTSTRAP_SEED, latency_runs: int = MIN_LATENCY_RUNS,
    joint_background_threshold: float | None = None,
) -> dict[str, Any]:
    manifest = verify_real_integrity(manifest_path, root)
    cfg = eh.load_config(config_path)
    if joint_background_threshold is not None:
        if not 0 <= joint_background_threshold <= 1:
            raise ValueError("joint_background_threshold must be between 0 and 1")
        cfg["joint_background_threshold"] = joint_background_threshold
    if latency_runs < MIN_LATENCY_RUNS or n_boot < 100:
        raise ValueError(f"Use at least {MIN_LATENCY_RUNS} latency runs and 100 bootstrap samples")
    detector_info, embedder_info = model_provenance(detector_path), model_provenance(embedder_path)
    manifest_sha256 = eh.sha256_file(manifest_path)
    report: dict[str, Any] = {
        "mode": "real_photo", "placeholder": bool(manifest["placeholder"]),
        "real_manifest_sha256": manifest_sha256, "harness_sha256": harness_digests(),
        "detector": detector_info, "embedder": embedder_info,
        "detector_sha256": detector_info["sha256"], "embedder_sha256": embedder_info["sha256"],
        "git_head": _git_head(), "inference_config": cfg,
        "bootstrap": {"n": n_boot, "seed": seed, "unit": "scene", "ci": "percentile 95%"},
        "primary_metric": PRIMARY,
    }
    selected = ["real_dev"]
    if unlock_test:
        if not unlock_reason or not unlock_reason.strip():
            raise ValueError("--unlock-test requires --unlock-reason")
        report["real_test_unlock_count"] = log_unlock(unlock_log, {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "reason": unlock_reason.strip(), "real_manifest_sha256": manifest_sha256,
            "harness_sha256": report["harness_sha256"], "detector_sha256": detector_info["sha256"],
            "embedder_sha256": embedder_info["sha256"], "inference_config": cfg, "git_head": report["git_head"],
        })
        selected.append("real_test")
    splits = {name: load_real_split(root, manifest, name, unlock_test=unlock_test) for name in selected}
    refs = load_real_split(root, manifest, "ref_session")

    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = cfg["cpu_threads"]
    options.inter_op_num_threads = 1
    providers = ["CPUExecutionProvider"]
    detector = ort.InferenceSession(str(detector_path), sess_options=options, providers=providers)
    embedder = ort.InferenceSession(str(embedder_path), sess_options=options, providers=providers)
    warmup = Image.new("RGB", (640, 480), (128, 128, 128))
    eh._detect(detector, warmup, cfg)
    eh._embed(embedder, [warmup], cfg)
    report["runtime"] = {"onnxruntime": ort.__version__, "machine": platform.machine(), "provider": providers[0]}

    seen, unseen = set(manifest["seen_skus"]), set(manifest["unseen_skus"])
    ks = manifest["few_shot"]["ks"]
    subsets = ref_subsets(refs, sorted(seen | unseen), ks, manifest["few_shot"]["seed"])
    vectors = _embed_refs(root, refs, {i for chosen in subsets[ks[-1]].values() for i in chosen}, embedder, cfg)
    galleries, fingerprints = {}, {}
    for k, chosen in subsets.items():
        galleries[k] = eh.Gallery({sku: np.stack([vectors[i] for i in idx]) for sku, idx in chosen.items()})
        digest = hashlib.sha256()
        for sku, idx in sorted(chosen.items()):
            digest.update("".join(f"{sku}\0{refs[i]['image_sha256']}\n" for i in idx).encode())
        fingerprints[str(k)] = digest.hexdigest()
    report["gallery_sha256"] = fingerprints[str(ks[-1])]
    report["few_shot_gallery_sha256"] = fingerprints

    groups = manifest["lookalike_groups"]
    report["splits"] = {}
    for name, rows in splits.items():
        cache = []
        for row in rows:
            image = _read_image(root, row)
            boxes, scores = _detect_for_real(detector, image, cfg)
            embeddings = eh._embed_boxes(embedder, image, boxes, cfg)[0] if len(boxes) else None
            cache.append((row, image, boxes, embeddings, scores))
        report["splits"][name] = score_scenes(
            cache, galleries[ks[-1]], cfg, seen, unseen, groups, n_boot=n_boot, seed=seed
        )
        if name == "real_dev":
            report["few_shot"] = {}
            for k in ks:
                scored = score_scenes(
                    cache, galleries[k], cfg, seen, unseen, groups, n_boot=n_boot, seed=seed, breakdowns=False
                )
                report["few_shot"][f"k{k}"] = {
                    f"{focus}_{metric}": scored[focus][metric]
                    for focus in ("seen", "unseen") for metric in ("end_to_end_f1", "top1", "top5")
                }
            report["latency"] = measure_latency(
                cache[0][1], detector, embedder, galleries[ks[-1]], cfg, latency_runs
            ) | {"scene_id": rows[0]["scene_id"]}

    dev = report["splits"]["real_dev"]
    report.update(
        real_dev_seen_f1=dev["seen"]["end_to_end_f1"], real_dev_seen_f1_ci95=dev["seen"]["f1_ci95"],
        real_dev_unseen_f1=dev["unseen"]["end_to_end_f1"], seen_top1=dev["seen"]["top1"],
        seen_top5=dev["seen"]["top5"], latency_ms_median=report["latency"]["median_ms"],
        **{key: dev["seen"][key] for key in ("box_precision", "box_recall", "exact_count_rate", "count_mae")},
    )
    if compare_to is not None:
        reference = json.loads(Path(compare_to).read_text(encoding="utf-8"))
        report["paired_vs_reference"] = compare_reports(report, reference, n_boot=n_boot, seed=seed) | {
            "reference_metrics_sha256": eh.sha256_file(compare_to)
        }
    return report


def _print_summary(report: dict[str, Any]) -> None:
    out = sys.stderr
    if report.get("placeholder"):
        print("!! PLACEHOLDER real set: NOT real phone photos; numbers are meaningless !!", file=out)
    cols = ("end_to_end_f1", "box_precision", "box_recall", "exact_count_rate", "top1", "top5")
    print("split/focus".ljust(20) + "".join(col.rjust(17) for col in cols) + "   F1 95% CI", file=out)
    for name, split in report["splits"].items():
        for focus in FOCI:
            if focus in split:
                low, high = split[focus]["f1_ci95"]
                values = "".join(f"{split[focus][col]:17.4f}" for col in cols)
                print(f"{name}/{focus}".ljust(20) + values + f"   [{low:.4f}, {high:.4f}]", file=out)
    for k, row in report.get("few_shot", {}).items():
        print(f"few-shot {k}: " + "  ".join(f"{key}={value:.4f}" for key, value in row.items()), file=out)
    for name, slices in report["splits"]["real_dev"].get("breakdowns_seen", {}).items():
        cells = "  ".join(f"{key}={value['end_to_end_f1']:.3f}" for key, value in slices.items())
        print(f"seen F1 by {name}: {cells}", file=out)
    latency = report["latency"]
    print(f"latency: median {latency['median_ms']:.1f} ms, p90 {latency['p90_ms']:.1f} ms "
          f"over {latency['runs']} full-pipeline runs", file=out)
    if "paired_vs_reference" in report:
        paired = report["paired_vs_reference"]
        print(f"paired ΔF1 vs reference: {paired['delta_f1']:+.4f} CI {paired['ci95']}", file=out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detector", required=True, type=Path)
    parser.add_argument("--embedder", required=True, type=Path)
    parser.add_argument("--manifest", default=REAL_MANIFEST, type=Path)
    parser.add_argument("--real-root", default=REAL_ROOT, type=Path)
    parser.add_argument("--config", type=Path, help="JSON or YAML inference config")
    parser.add_argument("--joint-background-threshold", type=float,
                        help="Also reject when detector confidence times best centroid cosine is below this value")
    parser.add_argument("--compare-to", type=Path, help="metrics.json of the current best for paired ΔF1")
    parser.add_argument("--hide-unseen", action="store_true",
                        help="Move unseen-SKU metrics to <output>.unseen.json and keep them off stdout")
    parser.add_argument("--unlock-test", action="store_true")
    parser.add_argument("--unlock-reason", help="Required with --unlock-test; recorded in the unlock log")
    parser.add_argument("--unlock-log", default=UNLOCK_LOG, type=Path)
    parser.add_argument("--bootstrap", default=BOOTSTRAP_N, type=int)
    parser.add_argument("--seed", default=BOOTSTRAP_SEED, type=int)
    parser.add_argument("--latency-runs", default=MIN_LATENCY_RUNS, type=int)
    parser.add_argument("--output", type=Path, help="Write report JSON to this path")
    args = parser.parse_args(argv)
    try:
        report = evaluate_real(
            args.detector, args.embedder, manifest_path=args.manifest, root=args.real_root,
            config_path=args.config, unlock_test=args.unlock_test, unlock_reason=args.unlock_reason,
            unlock_log=args.unlock_log, compare_to=args.compare_to, n_boot=args.bootstrap,
            seed=args.seed, latency_runs=args.latency_runs,
            joint_background_threshold=args.joint_background_threshold,
        )
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    hidden = None
    if args.hide_unseen:
        report, hidden = strip_unseen(report)
        report["unseen_hidden"] = True
    rendered = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
        if hidden:
            args.output.with_suffix(".unseen.json").write_text(json.dumps(hidden, indent=2) + "\n", encoding="utf-8")
    else:
        print(rendered)
    _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
