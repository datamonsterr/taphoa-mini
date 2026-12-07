"""W3 detector geometry and fail-closed public retail screening."""

import hashlib
import io
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from scipy.fft import dctn

from ml.autoresearch import eval_harness

STORAGE = Path("/media/storage/cache/taphoa-ml/opus_w3_detr_pretrained")
CATALOG = Path(__file__).resolve().parents[1] / "data/catalog_100_vn_skus.json"
PHASH_RADIUS = 8
UNVERIFIED_BRANDS = {"", "unknown", "unlabeled", "multi item scene", "object", "product", "generic", "n a"}
BRAND_ALIASES = {
    "7up-can-320ml": {"7 up"},
    "ban-chai-danh-rang-ps-long-to": {"p and s"},
    "cool-air-gum-bac-ha": {"cool air", "coolair", "wrigley"},
}


def letterbox(image: Image.Image, size: int) -> tuple[np.ndarray, float, tuple[int, int]]:
    canvas, scale, offset = eval_harness._resize_canvas(
        image.convert("RGB"), size, size, (114, 114, 114), Image.Resampling.BILINEAR,
    )
    pixels = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1) / 255
    return np.ascontiguousarray(pixels), scale, offset


def target_boxes(boxes, size: int, scale: float, offset: tuple[int, int]) -> np.ndarray:
    xyxy = (np.asarray(boxes, dtype=np.float32).reshape(-1, 4) * scale + [*offset, *offset]) / size
    first, last = xyxy[:, :2], xyxy[:, 2:]
    return np.concatenate(((first + last) / 2, last - first), axis=1).astype(np.float32)


def perceptual_hash(image: Image.Image) -> int:
    pixels = np.asarray(image.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    low_frequency = dctn(pixels, norm="ortho")[:8, :8].ravel()
    bits = low_frequency > np.median(low_frequency[1:])
    bits[0] = False
    return int.from_bytes(np.packbits(bits).tobytes(), "big")


def normalize_brand(text: str) -> str:
    value = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", value))


@dataclass(frozen=True)
class RetailScene:
    image: Path
    boxes: tuple[tuple[float, float, float, float], ...]
    brands: tuple[str, ...]
    brand_reviewed: bool


@dataclass(frozen=True)
class LeakageIndex:
    digests: frozenset[str]
    hashes: frozenset[int]
    blocked_brands: frozenset[str]

    @classmethod
    def from_benchmark(
        cls, root: Path, refs: Path, catalog: Path = CATALOG, manifest_path: Path = eval_harness.MANIFEST,
    ):
        manifest = eval_harness.verify_integrity(manifest_path, root)
        digests, hashes = set(), set()

        def protect(path: Path, expected: str | None = None) -> None:
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            if expected is not None and digest != expected:
                raise ValueError(f"Protected image SHA-256 differs from benchmark: {path}")
            digests.add(digest)
            with Image.open(io.BytesIO(raw)) as image:
                image = ImageOps.exif_transpose(image)
                hashes.add(perceptual_hash(image))
                if "A" in image.getbands():
                    rgba = image.convert("RGBA")
                    matte = Image.new("RGBA", image.size, (240, 240, 240))
                    matte.alpha_composite(rgba)
                    alpha_box = rgba.getchannel("A").getbbox()
                    if alpha_box:
                        hashes.add(perceptual_hash(matte.crop(alpha_box)))
                    hashes.add(perceptual_hash(matte))

        for meta in manifest["splits"].values():
            path = eval_harness._relative_path(root, meta["path"])
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
                raise ValueError(f"Protected split SHA-256 differs from benchmark: {path}")
            # The protected split contributes image paths and digests only.
            rows = json.loads(raw)
            if not rows:
                raise ValueError(f"Empty protected split: {path}")
            for row in rows:
                protect(eval_harness._relative_path(root, row["image_path"]), row["image_sha256"])

        unseen = set(manifest["unseen_skus"])
        found = set()
        index = json.loads((refs / "references_index.json").read_text())
        for row in index["references"]:
            sku = row["sku_id"]
            if sku not in unseen:
                continue
            for key in ("raw_path", "cutout_path"):
                if name := row.get(key):
                    path = eval_harness._relative_path(refs, name)
                    if not path.is_file():
                        raise ValueError(f"Missing unseen reference: {path}")
                    protect(path)
            if row.get("raw_path") or row.get("cutout_path"):
                found.add(sku)
        if missing := unseen - found:
            raise ValueError(f"Missing unseen references for {sorted(missing)}")

        brands = {row["id"]: row["brand"] for row in json.loads(catalog.read_text())["skus"]}
        if missing := unseen - brands.keys():
            raise ValueError(f"Missing unseen catalog brands for {sorted(missing)}")
        aliases = set()
        for sku in unseen:
            variants = {normalize_brand(part) for part in re.split(r"[()/]", brands[sku])}
            # Slash-delimited stylized trademarks such as P/S also need their combined form.
            label = brands[sku].split("(")[0].strip()
            variants.add(normalize_brand(label))
            variants.add(normalize_brand(label.replace("/", "")))
            variants.update(BRAND_ALIASES.get(sku, ()))
            variants -= UNVERIFIED_BRANDS | {"p", "s"}
            if not variants:
                raise ValueError(f"Missing unseen catalog brand aliases for {sku}")
            for brand in variants:
                aliases.add(brand)
                aliases.add(brand.replace(" ", ""))
        return cls(frozenset(digests), frozenset(hashes), frozenset(aliases))

    def rejection(self, scene: RetailScene, raw: bytes | None = None) -> str | None:
        brands = tuple(normalize_brand(brand) for brand in scene.brands)
        if not scene.brand_reviewed or not brands or len(brands) != len(scene.boxes) or any(
            brand in UNVERIFIED_BRANDS for brand in brands
        ):
            return "unverified brands"
        if any(f" {alias} " in f" {brand} " for alias in self.blocked_brands for brand in brands):
            return "withheld brand"
        raw = scene.image.read_bytes() if raw is None else raw
        if hashlib.sha256(raw).hexdigest() in self.digests:
            return "exact match"
        with Image.open(io.BytesIO(raw)) as source:
            image = source.convert("RGB")
        if any(not (0 <= x1 < x2 <= image.width and 0 <= y1 < y2 <= image.height)
               for x1, y1, x2, y2 in scene.boxes):
            return "invalid boxes"
        views = [image, *(image.crop(box) for box in scene.boxes)]
        for view in views:
            for oriented in (
                view, ImageOps.mirror(view), view.transpose(Image.Transpose.ROTATE_90),
                view.transpose(Image.Transpose.ROTATE_180), view.transpose(Image.Transpose.ROTATE_270),
            ):
                fingerprint = perceptual_hash(oriented)
                if any((fingerprint ^ known).bit_count() <= PHASH_RADIUS for known in self.hashes):
                    return "pHash match"
        return None
