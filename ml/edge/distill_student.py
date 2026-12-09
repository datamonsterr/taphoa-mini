"""Distill the SO400M-384 champion embedder into a ViT-B/16 student (issue #502, W1).

Inputs: ``kd_data.py`` views + cached teacher vectors. Student = SigLIP2-B/16 vision tower
(MAP head, 768-D) with an L2-normalized output. Training-only head ``proj`` maps 768 -> 1152.
Loss = (1 - cos(proj(s), t)) + w_rel * KL(row-softmax(t t^T / tau) || row-softmax(s s^T / tau))
       + w_mse * MSE(s s^T, t t^T), diagonal excluded. No labels and no eval images are used.

    PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python
    $PY ml/edge/distill_student.py train --run /media/storage/cache/taphoa-ml/edge_w1/student_b16_224
    $PY ml/edge/distill_student.py export --run ... --onnx .../embedder.onnx
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from pathlib import Path

os.environ.setdefault("USE_HUB_KERNELS", "NO")  # hub kernels do not support Pascal (sm_61)

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from torch import nn
from torch.utils.data import DataLoader, Dataset

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ml" / "autoresearch"))
import eval_harness as eh

KD = Path("/media/storage/cache/taphoa-ml/edge_w1/kd")
BASES = {
    "siglip2-b16-224": "google/siglip2-base-patch16-224",
    "siglip2-b16-256": "google/siglip2-base-patch16-256",
    "siglip2-b32-256": "google/siglip2-base-patch32-256",
    "s256-b16": "/media/storage/cache/taphoa-ml/edge_w1/init_s256",  # siglip256_phase3_lookalike_v2 (from ONNX)
    "g5-b16": "/media/storage/cache/taphoa-ml/edge_w1/init_g5",  # task-tuned G5 (DoRA merged), native 384
}


def letterbox_tensor(image: Image.Image, side: int) -> np.ndarray:
    """Exactly the eval_harness embedder preprocessing (letterbox, fill 128, bicubic, mean=std=0.5)."""
    boxed, _, _ = eh._resize_canvas(image.convert("RGB"), side, side, (128, 128, 128), Image.Resampling.BICUBIC)
    pixels = np.asarray(boxed, dtype=np.float32) / 255
    return ((pixels - 0.5) / 0.5).transpose(2, 0, 1)


def student_augment(image: Image.Image) -> Image.Image:
    """Mild, label-preserving view noise on the student side only (teacher target stays the clean view)."""
    from PIL import ImageEnhance, ImageFilter

    w, h = image.size
    dx, dy = w * random.uniform(-0.04, 0.04), h * random.uniform(-0.04, 0.04)
    image = image.crop((max(0, dx), max(0, dy), min(w, w + dx), min(h, h + dy)))
    for enhancer in (ImageEnhance.Brightness, ImageEnhance.Contrast, ImageEnhance.Color):
        if random.random() < 0.5:
            image = enhancer(image).enhance(random.uniform(0.85, 1.15))
    if random.random() < 0.15:
        image = image.filter(ImageFilter.GaussianBlur(random.uniform(0.3, 1.0)))
    if random.random() < 0.2:
        scale = random.uniform(0.5, 0.8)
        image = image.resize((max(8, round(image.width * scale)), max(8, round(image.height * scale)))).resize(image.size)
    return image


class Views(Dataset):
    def __init__(self, rows: list[dict], teacher: np.ndarray, side: int, train: bool, labels: dict[str, int] | None = None):
        self.rows, self.teacher, self.side, self.train = rows, teacher, side, train
        self.labels = labels or {}
        self.augment = False

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(KD / row["path"]) as image:
            image = image.convert("RGB")
        if self.train and self.augment:
            image = student_augment(image)
        tensor = letterbox_tensor(image, self.side)
        label = self.labels.get(row["sku"], -1) if row["sku"] else -1
        return torch.from_numpy(tensor), torch.from_numpy(self.teacher[row["i"]].astype(np.float32)), label


class Student(nn.Module):
    def __init__(self, base: str, side: int | None = None):
        super().__init__()
        from transformers import SiglipVisionModel

        self.vision = SiglipVisionModel.from_pretrained(base)
        emb = self.vision.embeddings
        if side and side != emb.image_size:
            # Bake bicubic-resized position embeddings for a fixed non-native side (static ONNX graph).
            grid, new = int(emb.num_positions**0.5), side // emb.patch_size
            weight = emb.position_embedding.weight.data.reshape(1, grid, grid, -1).permute(0, 3, 1, 2)
            weight = F.interpolate(weight, size=(new, new), mode="bicubic", align_corners=False)
            emb.position_embedding = nn.Embedding(new * new, emb.embed_dim)
            emb.position_embedding.weight.data = weight.permute(0, 2, 3, 1).reshape(new * new, -1).contiguous()
            emb.position_ids = torch.arange(new * new).expand((1, -1))
            emb.image_size = self.vision.config.image_size = side
            emb.num_patches = emb.num_positions = new * new

    def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
        return F.normalize(self.vision(pixel_values=pixel_values).pooler_output, dim=-1)


def resize_positions(state: dict, model: Student) -> dict:
    """Bicubic-resize a checkpoint's baked position grid to the model's side (e.g. 192 -> 224 fine-tune)."""
    key = "vision.vision_model.embeddings.position_embedding.weight"
    key = key if key in state else "vision.embeddings.position_embedding.weight"
    target = model.state_dict()
    if key not in state or state[key].shape == target[key].shape:
        return state
    old, new = int(state[key].shape[0] ** 0.5), int(target[key].shape[0] ** 0.5)
    grid = state[key].reshape(1, old, old, -1).permute(0, 3, 1, 2)
    grid = F.interpolate(grid, size=(new, new), mode="bicubic", align_corners=False)
    state = dict(state, **{key: grid.permute(0, 2, 3, 1).reshape(new * new, -1).contiguous()})
    for name in [k for k in state if k.endswith("position_ids")]:
        state[name] = target[name]
    return state


def kd_loss(student, projected, teacher, tau: float, w_rel: float, w_mse: float):
    teacher = F.normalize(teacher, dim=-1)
    cos = 1 - (F.normalize(projected, dim=-1) * teacher).sum(-1).mean()
    mask = ~torch.eye(len(student), dtype=torch.bool, device=student.device)
    s_sim, t_sim = student @ student.T, teacher @ teacher.T
    s_log = F.log_softmax((s_sim / tau).masked_fill(~mask, -1e4), dim=1)
    t_prob = F.softmax((t_sim / tau).masked_fill(~mask, -1e4), dim=1)
    rel = F.kl_div(s_log, t_prob, reduction="batchmean")
    mse = F.mse_loss(s_sim[mask], t_sim[mask])
    return cos + w_rel * rel + w_mse * mse, {"cos": cos.item(), "rel": rel.item(), "mse": mse.item()}


@torch.no_grad()
def val_dev_gt_top1(model: Student, side: int, device: str) -> dict:
    """Dev proxy: GT-box crop Top-1/Top-5 on R1 val_dev against the Gallery v3 seen centroids."""
    manifest = eh.verify_integrity(eh.MANIFEST, eh.BENCHMARK_ROOT)
    rows = eh.load_split(eh.BENCHMARK_ROOT, manifest, "val_dev")
    gallery_root = Path.home() / ".cache" / "taphoa-ml" / "references_100_v3"
    index = json.loads((gallery_root / "references_index.json").read_text())
    seen = sorted(manifest["seen_skus"])
    refs: dict[str, list] = {sku: [] for sku in seen}
    for row in index["references"]:
        if row["sku_id"] in refs and len(refs[row["sku_id"]]) < 4:
            path = gallery_root / row["cutout_path"]
            if not path.is_file():
                path = gallery_root / row["raw_path"]
            if path.is_file():
                with Image.open(path) as image:
                    bg = Image.new("RGBA", image.size, (240, 240, 240, 255))
                    bg.alpha_composite(image.convert("RGBA"))
                    refs[row["sku_id"]].append(bg.convert("RGB"))

    def embed(images):
        out = []
        for start in range(0, len(images), 32):
            batch = torch.from_numpy(np.stack([letterbox_tensor(im, side) for im in images[start:start + 32]]))
            out.append(model(batch.to(device)).float().cpu())
        return torch.cat(out)

    centroids = F.normalize(torch.stack([embed(refs[sku]).mean(0) for sku in seen]), dim=-1)
    crops, labels = [], []
    for row in rows:
        scene = eh.read_scene(eh.BENCHMARK_ROOT, row)
        for item in row["items"]:
            crops.append(eh._crop(scene, item["bbox"], 0.0))
            labels.append(seen.index(item["sku_id"]) if item["sku_id"] in seen else -1)
    sims = embed(crops) @ centroids.T
    order = sims.argsort(dim=1, descending=True)
    labels_t = torch.tensor(labels)
    known = labels_t >= 0
    top1 = (order[:, 0] == labels_t)[known].float().mean().item()
    top5 = (order[:, :5] == labels_t[:, None]).any(1)[known].float().mean().item()
    return {"gt_top1": round(top1, 4), "gt_top5": round(top5, 4), "crops": int(known.sum())}


@torch.no_grad()
def val_dev_gt_top1_asym(model, proj, side: int, device: str, t_centroids: torch.Tensor, skus: list[str]) -> dict:
    """Dev proxy for asymmetric retrieval: student(proj) queries vs teacher Gallery v3 centroids."""
    manifest = eh.verify_integrity(eh.MANIFEST, eh.BENCHMARK_ROOT)
    crops, labels = [], []
    for row in eh.load_split(eh.BENCHMARK_ROOT, manifest, "val_dev"):
        scene = eh.read_scene(eh.BENCHMARK_ROOT, row)
        for item in row["items"]:
            crops.append(eh._crop(scene, item["bbox"], 0.0))
            labels.append(skus.index(item["sku_id"]) if item["sku_id"] in skus else -1)
    out = []
    for start in range(0, len(crops), 32):
        batch = torch.from_numpy(np.stack([letterbox_tensor(im, side) for im in crops[start:start + 32]])).to(device)
        out.append(F.normalize(proj(model(batch)), dim=-1))
    order = (torch.cat(out) @ t_centroids.T).argsort(dim=1, descending=True).cpu()
    labels_t = torch.tensor(labels)
    known = labels_t >= 0
    return {"gt_top1": round((order[:, 0] == labels_t)[known].float().mean().item(), 4),
            "gt_top5": round((order[:, :5] == labels_t[:, None]).any(1)[known].float().mean().item(), 4)}


def train(args: argparse.Namespace) -> None:
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    run = args.run
    run.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(line) | {"i": i} for i, line in enumerate((KD / "views.jsonl").read_text().splitlines())]
    teacher = np.load(KD / "teacher_so400m.npy")
    if args.extra:
        extra = [json.loads(line) | {"i": len(rows) + i} for i, line in enumerate((KD / "views_extra.jsonl").read_text().splitlines())]
        rows += extra
        teacher = np.concatenate([teacher, np.load(KD / "teacher_so400m_extra.npy")])
    if args.limit:
        rows = rows[: args.limit]
    random.shuffle(rows)
    holdout = rows[: len(rows) // 40]
    train_rows = rows[len(rows) // 40:]
    # Upweight canonical gallery views: they are what enrollment sees at serving time.
    train_rows += [r for r in train_rows if r["source"].startswith("gallery")] * args.gallery_repeat
    device = "cuda"
    model = Student(BASES[args.base], args.side).to(device)
    init = torch.load(args.init, map_location="cpu", weights_only=False) if args.init else None
    if init:
        model.load_state_dict(resize_positions(init["model"], model))
    # Gallery anchors: <= 4 canonical Gallery v3 views per seen SKU (what enrollment embeds).
    anchors: dict[str, list[dict]] = {}
    for row in sorted(rows, key=lambda r: r["i"]):
        if row["source"] == "gallery_canonical" and len(anchors.setdefault(row["sku"], [])) < 4:
            anchors[row["sku"]].append(row)
    skus = sorted(anchors)
    labels = {sku: k for k, sku in enumerate(skus)}
    t_centroids = F.normalize(torch.stack([
        torch.from_numpy(np.asarray(teacher[[r["i"] for r in anchors[sku]]], dtype=np.float32)).mean(0) for sku in skus
    ]), dim=-1).to(device)
    bank_images, bank_owner = [], []
    for k, sku in enumerate(skus):
        for row in anchors[sku]:
            with Image.open(KD / row["path"]) as image:
                bank_images.append(letterbox_tensor(image, args.side))
            bank_owner.append(k)
    bank_images = torch.from_numpy(np.stack(bank_images)).to(device)
    bank_owner = torch.tensor(bank_owner, device=device)

    def student_centroids() -> torch.Tensor:
        with torch.no_grad():
            vectors = torch.cat([model(bank_images[i:i + 64]) for i in range(0, len(bank_images), 64)])
        sums = torch.zeros(len(skus), vectors.shape[1], device=device).index_add_(0, bank_owner, vectors)
        return F.normalize(sums, dim=-1)
    if args.grad_ckpt:
        model.vision.gradient_checkpointing_enable()
    proj = nn.Linear(768, 1152, bias=False).to(device)
    if init and "proj" in init:
        proj.load_state_dict(init["proj"])
    train_set = Views(train_rows, teacher, args.side, True, labels)
    train_set.augment = args.augment
    loader = DataLoader(train_set, batch_size=args.batch, shuffle=True,
                        num_workers=args.workers, drop_last=True, persistent_workers=True)
    hold_loader = DataLoader(Views(holdout, teacher, args.side, False, labels), batch_size=64, num_workers=args.workers)
    decay, no_decay = [], []
    for name, param in model.named_parameters():
        (no_decay if param.ndim < 2 or "position" in name else decay).append(param)
    optimizer = torch.optim.AdamW([
        {"params": decay, "lr": args.lr, "weight_decay": 0.05},
        {"params": no_decay, "lr": args.lr, "weight_decay": 0.0},
        {"params": proj.parameters(), "lr": args.lr * 10, "weight_decay": 0.0},
    ])
    total = args.epochs * len(loader)
    warmup = min(500, total // 10)
    schedule = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda step: min(1, (step + 1) / warmup) * 0.5 * (1 + math.cos(math.pi * min(step, total) / total))
    )
    log = (run / "train_log.jsonl").open("a")
    best = -1.0
    step = 0
    for epoch in range(args.epochs):
        model.train()
        t0 = time.time()
        for images, targets, label in loader:
            if step % args.bank_every == 0 and not args.asym:
                s_centroids = student_centroids()
            images, targets, label = (t.to(device, non_blocking=True) for t in (images, targets, label))
            student = model(images)
            projected = proj(student)
            query = F.normalize(projected, dim=-1) if args.asym else student
            loss, parts = kd_loss(query, projected, targets, args.tau, args.w_rel, args.w_mse)
            if args.w_anchor or args.w_ce:
                # Match the teacher's similarity profile over the gallery SKU centroids (the retrieval task).
                # Asymmetric mode: the gallery is indexed by the teacher, so compare against teacher centroids.
                s_logits = query @ (t_centroids if args.asym else s_centroids).T / args.tau_anchor
                t_prob = F.softmax(F.normalize(targets, dim=-1) @ t_centroids.T / args.tau_anchor, dim=1)
                anchor = F.kl_div(F.log_softmax(s_logits, dim=1), t_prob, reduction="batchmean")
                known = label >= 0
                ce = F.cross_entropy(s_logits[known], label[known]) if known.any() else s_logits.sum() * 0
                loss = loss + args.w_anchor * anchor + args.w_ce * ce
                parts |= {"anchor": anchor.item(), "ce": ce.item()}
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(list(model.parameters()) + list(proj.parameters()), 1.0)
            optimizer.step()
            schedule.step()
            step += 1
            if step % 50 == 0:
                print(json.dumps({"epoch": epoch, "step": step, "loss": round(loss.item(), 4), **{k: round(v, 4) for k, v in parts.items()}}), flush=True)
        model.eval()
        with torch.no_grad():
            agree = []
            for images, targets, _ in hold_loader:
                s = model(images.to(device))
                agree.append((F.normalize(proj(s), dim=-1) * F.normalize(targets.to(device), dim=-1)).sum(-1).cpu())
        record = {"epoch": epoch, "secs": round(time.time() - t0), "holdout_proj_cos": round(torch.cat(agree).mean().item(), 4)}
        if args.dev_eval:
            record |= val_dev_gt_top1(model, args.side, device)
            if args.asym or args.w_anchor:
                record |= {f"asym_{k}": v for k, v in val_dev_gt_top1_asym(model, proj, args.side, device, t_centroids, skus).items()}
        print(json.dumps(record), flush=True)
        log.write(json.dumps(record) + "\n")
        log.flush()
        torch.save({"model": model.state_dict(), "proj": proj.state_dict(), "args": vars(args) | {"run": str(run)}}, run / "last.pt")
        score = record.get("asym_gt_top1" if args.asym else "gt_top1", record["holdout_proj_cos"])
        if score >= best:
            best = score
            torch.save({"model": model.state_dict(), "proj": proj.state_dict(), "args": vars(args) | {"run": str(run)}, "epoch": epoch}, run / "best.pt")


class Exported(nn.Module):
    def __init__(self, student: Student, proj: nn.Module | None = None):
        super().__init__()
        self.student, self.proj = student, proj

    def forward(self, pixel_values):
        embedding = self.student(pixel_values)
        return embedding if self.proj is None else F.normalize(self.proj(embedding), dim=-1)


def export(args: argparse.Namespace) -> None:
    ckpt = torch.load(args.run / args.checkpoint, map_location="cpu", weights_only=False)
    base = BASES[ckpt["args"]["base"]]
    side = ckpt["args"]["side"]
    model = Student(base, side)
    model.load_state_dict(ckpt["model"])
    model.eval()
    proj = None
    if args.asym:
        proj = nn.Linear(768, 1152, bias=False)
        proj.load_state_dict(ckpt["proj"])
        proj.eval()
    exported = Exported(model, proj).eval()
    dummy = torch.randn(2, 3, side, side)
    args.onnx.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        exported, (dummy,), str(args.onnx), input_names=["pixel_values"], output_names=["embedding"],
        dynamic_axes={"pixel_values": {0: "batch"}, "embedding": {0: "batch"}}, opset_version=17, dynamo=False,
    )
    import onnx
    import onnxruntime as ort

    proto = onnx.load(str(args.onnx))
    if args.fp16_weights:
        from onnx import numpy_helper

        # Store large FP32 initializers as FP16 and cast back to FP32 at load (compute stays FP32).
        graph = proto.graph
        new_inits, casts = [], []
        for init in graph.initializer:
            array = numpy_helper.to_array(init)
            if array.dtype == np.float32 and array.size >= 4096:
                half = numpy_helper.from_array(array.astype(np.float16), init.name + "_fp16")
                new_inits.append(half)
                casts.append(onnx.helper.make_node("Cast", [half.name], [init.name], to=onnx.TensorProto.FLOAT))
            else:
                new_inits.append(init)
        del graph.initializer[:]
        graph.initializer.extend(new_inits)
        nodes = list(graph.node)
        del graph.node[:]
        graph.node.extend(casts + nodes)
        onnx.save(proto, str(args.onnx))
    dim = 1152 if args.asym else 768
    proto = onnx.load(str(args.onnx))
    out_dim = proto.graph.output[0].type.tensor_type.shape.dim[1]
    out_dim.ClearField("dim_param")
    out_dim.dim_value = dim  # static embedding width instead of a symbolic name
    onnx.save(proto, str(args.onnx))
    onnx.checker.check_model(str(args.onnx))
    session = ort.InferenceSession(str(args.onnx), providers=["CPUExecutionProvider"])
    probe = torch.from_numpy(np.stack([letterbox_tensor(Image.new("RGB", (300, 500), c), side) for c in ((155, 85, 130), (20, 200, 90))]))
    with torch.no_grad():
        reference = exported(probe).numpy()
    got = session.run(None, {"pixel_values": probe.numpy()})[0]
    cosine = float((reference * got).sum(-1).min())
    opset = max(o.version for o in proto.opset_import if o.domain in ("", "ai.onnx"))
    report = {"onnx": str(args.onnx), "opset": opset, "side": side, "dim": int(got.shape[1]), "torch_onnx_min_cosine": cosine,
              "fp16_weights": args.fp16_weights, "size_mb": round(args.onnx.stat().st_size / 2**20, 1), "sha256": eh.sha256_file(args.onnx)}
    print(json.dumps(report, indent=1))
    args.onnx.with_suffix(".export.json").write_text(json.dumps(report, indent=1) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("train", "export", "dev"))
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--base", choices=sorted(BASES), default="siglip2-b16-224")
    parser.add_argument("--side", type=int, default=224)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--batch", type=int, default=48)
    parser.add_argument("--lr", type=float, default=4e-5)
    parser.add_argument("--tau", type=float, default=0.05)
    parser.add_argument("--w-rel", type=float, default=1.0)
    parser.add_argument("--w-mse", type=float, default=4.0)
    parser.add_argument("--gallery-repeat", type=int, default=1)
    parser.add_argument("--w-anchor", type=float, default=0.0, help="gallery-anchored KD weight")
    parser.add_argument("--w-ce", type=float, default=0.0, help="SKU cross-entropy on labeled views")
    parser.add_argument("--tau-anchor", type=float, default=0.03)
    parser.add_argument("--bank-every", type=int, default=25)
    parser.add_argument("--init", type=Path, help="start from this student checkpoint")
    parser.add_argument("--asym", action="store_true", help="1152-D output in teacher space (teacher-indexed gallery)")
    parser.add_argument("--augment", action="store_true", help="student-side online augmentation")
    parser.add_argument("--extra", action="store_true", help="add real retail crops (views_extra + teacher_so400m_extra)")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--seed", type=int, default=502)
    parser.add_argument("--grad-ckpt", action="store_true")
    parser.add_argument("--dev-eval", action="store_true", help="GT-crop Top-1 on val_dev each epoch (dev split)")
    parser.add_argument("--limit", type=int, default=0, help="smoke test: use only the first N views")
    parser.add_argument("--checkpoint", default="best.pt")
    parser.add_argument("--onnx", type=Path)
    parser.add_argument("--fp16-weights", action="store_true")
    args = parser.parse_args()
    if args.command == "train":
        train(args)
    elif args.command == "export":
        export(args)
    else:
        ckpt = torch.load(args.run / args.checkpoint, map_location="cpu", weights_only=False)
        model = Student(BASES[ckpt["args"]["base"]], ckpt["args"]["side"]).cuda().eval()
        model.load_state_dict(ckpt["model"])
        print(val_dev_gt_top1(model, ckpt["args"]["side"], "cuda"))


if __name__ == "__main__":
    main()
