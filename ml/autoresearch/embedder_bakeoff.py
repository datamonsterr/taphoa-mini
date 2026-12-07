"""Compare frozen backbones on verified photoreal_train crops only."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from types import SimpleNamespace

from ml.autoresearch import eval_harness as eh

CACHE = Path("/media/storage/cache/taphoa-ml/opus_w4_embedder_kd")
BACKBONES = {
    "siglip256": ("google/siglip2-base-patch16-256", 256),
    "siglip384": ("google/siglip2-base-patch16-384", 384),
    "dinov2base": ("facebook/dinov2-base", 224),
    "so400m": ("google/siglip2-so400m-patch14-384", 384),
}


def train_manifest(path):
    """Check the manifest and harness pins without opening any evaluation split."""
    raw = path.read_bytes()
    eh._check_digest(hashlib.sha256(raw).hexdigest(), path.with_suffix(".sha256").read_text().split()[0], path.name)
    manifest = json.loads(raw)
    eh._check_digest(eh.sha256_file(Path(eh.__file__)), manifest["eval_harness_sha256"], "eval_harness.py")
    seen, unseen = set(manifest["seen_skus"]), set(manifest["unseen_skus"])
    train = set(manifest["splits"]["photoreal_train"]["family_ids"])
    held = {family for name, split in manifest["splits"].items()
            if name != "photoreal_train" for family in split["family_ids"]}
    if not seen or not train or seen & unseen or train & held:
        raise ValueError("Empty or overlapping training SKU/family membership")
    return manifest


def clutter_boxes(image, boxes):
    """Pick deterministic object-free windows at product-like scales."""
    width, height = image.size
    used = list(boxes)
    result = []
    for i, (x1, y1, x2, y2) in enumerate(boxes):
        for scale in (1., .65, .40):
            w, h = round((x2 - x1) * scale), round((y2 - y1) * scale)
            if min(w, h) < 12:
                continue
            candidates = [(x, y, x + w, y + h) for y in range(0, height - h + 1, max(1, h // 2))
                          for x in range(0, width - w + 1, max(1, w // 2))]
            candidates = [box for box in candidates if all(
                box[2] <= a or box[0] >= c or box[3] <= b or box[1] >= d for a, b, c, d in used)]
            if candidates:
                box = candidates[(i * 17 + 7) % len(candidates)]
                result.append(box)
                used.append(box)
                break
    return result


def torch_session(model, side, device):
    import torch

    class Session:
        def get_inputs(self):
            return [SimpleNamespace(name="pixels", shape=[None, 3, side, side], type="tensor(float)")]

        @torch.inference_mode()
        def run(self, _output, inputs):
            active = next(model.parameters()).device
            if active != torch.device(device):
                model.to(device)
                if active.type == "cuda":
                    torch.cuda.empty_cache()
            pixels = torch.from_numpy(inputs["pixels"]).to(device)
            return [model(pixels).float().cpu().numpy()]

    return Session()


def open_backbone(name, device):
    from ml.autoresearch.embedder_distill import load_backbone

    _, side = BACKBONES[name]
    model = load_backbone(name, CACHE / "models" / name, attention="sdpa").eval()
    return torch_session(model, side, device), torch_session(model, side, "cpu")


def backbone_metrics(session, cpu_session, samples, root, gallery_root, skus, cfg):
    refs, fingerprint = eh._enroll(session, gallery_root, skus, cfg)
    gallery = eh.Gallery(refs)
    photo = {row["sku_id"] for row in json.loads((gallery_root / "references_index.json").read_text())["references"]
             if row["source"] != "procedural_fallback" and row["sku_id"] in refs
             and any(eh._relative_path(gallery_root, row[key]).is_file() for key in ("cutout_path", "raw_path"))}
    hits = []
    product, clutter = [], []
    crop_sample = None
    for row in samples:
        scene = eh.read_scene(root, row)
        if not row["items"]:
            continue
        boxes = [item["bbox"] for item in row["items"]]
        vectors, _ = eh._embed_boxes(session, scene, boxes, cfg)
        for item, (ranking, score) in zip(row["items"], gallery.rank(vectors, cfg), strict=True):
            sku = item["sku_id"]
            hits.append((sku, sku == ranking[0], sku in ranking[:5]))
            product.append(-score)
        if negatives := clutter_boxes(scene, boxes):
            vectors, _ = eh._embed_boxes(session, scene, negatives, cfg | {"crop_pads": [0.]})
            clutter.extend(-score for _, score in gallery.rank(vectors, cfg))
        if crop_sample is None:
            crop_sample = scene, (boxes * 5)[:5]
    if crop_sample is None or not clutter:
        raise ValueError("Bake-off requires product and clutter crops")
    eh._embed_boxes(cpu_session, *crop_sample, cfg)
    latency = median(eh._embed_boxes(cpu_session, *crop_sample, cfg)[1] for _ in range(5))

    def summarize(cohort):
        subset = [(first, top5) for sku, first, top5 in hits if sku in cohort]
        return {"skus": len(cohort), "crops": len(subset),
                "top1": sum(a for a, _ in subset) / len(subset) if subset else None,
                "top5": sum(b for _, b in subset) / len(subset) if subset else None}

    return {"gallery_sha256": fingerprint, "overall": summarize(set(refs)), "photo_ref": summarize(photo),
            "procedural_only": summarize(set(refs) - photo), "clutter_crops": len(clutter),
            "clutter_auroc": eh.unknown_auroc(product, clutter), "cpu_5crop_ms": latency}


def main(argv=None):
    import torch

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--manifest", type=Path, default=eh.MANIFEST)
    cli.add_argument("--benchmark-root", type=Path, default=eh.BENCHMARK_ROOT)
    cli.add_argument("--gallery", type=Path, default=eh.BENCHMARK_ROOT / "references")
    cli.add_argument("--output", type=Path, default=CACHE / "bakeoff.json")
    cli.add_argument("--device", default="cuda:0", choices=("cuda:0", "cpu"))
    cli.add_argument("--models", nargs="+", choices=BACKBONES, default=list(BACKBONES))
    args = cli.parse_args(argv)
    if not args.output.resolve().is_relative_to(CACHE):
        cli.error(f"Write bake-off output under {CACHE}")
    manifest = train_manifest(args.manifest)
    samples = eh.load_split(args.benchmark_root, manifest, "photoreal_train")
    report = {"split": "photoreal_train", "scenes": len(samples), "device": args.device, "models": []}
    torch.set_num_threads(eh.DEFAULT_CONFIG["cpu_threads"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for key in args.models:
        model_id, side = BACKBONES[key]
        session, cpu_session = open_backbone(key, args.device)
        cfg = eh.DEFAULT_CONFIG | {"embedder_size": side, "embedder_batch": 5}
        metrics = backbone_metrics(session, cpu_session, samples, args.benchmark_root, args.gallery,
                                   manifest["seen_skus"], cfg)
        model = {"key": key, "model": model_id, "size": side, **metrics}
        report["models"].append(model)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(model), flush=True)
        del session, cpu_session
        if args.device != "cpu":
            torch.cuda.empty_cache()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
