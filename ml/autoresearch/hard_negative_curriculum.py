"""Training-only crop and background transforms for the error-driven curriculum."""

from __future__ import annotations

import math
from random import Random

from PIL import Image

BACKGROUND_SKU = "__background__"


def seen_confusion_pairs(pairs, seen: set[str]) -> list[tuple[str, str]]:
    """Validate aggregate SKU pairs and preserve the first rank of each unordered pair."""
    validated = {}
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("A confusion pair must contain two distinct seen SKUs")
        a, b = pair
        if any(not isinstance(sku, str) or sku not in seen for sku in pair) or a == b:
            raise ValueError("A confusion pair must contain two distinct seen SKUs")
        validated.setdefault(tuple(sorted((a, b))), None)
    return list(validated)


def detector_crop(image: Image.Image, box, mode: str, rng: Random) -> Image.Image:
    """Keep a tight crop, remove 15–40% along one edge, or include real neighboring pixels."""
    x1, y1, x2, y2 = box
    width, height = x2 - x1, y2 - y1
    if mode == "partial":
        side = rng.randrange(4)
        fraction = rng.uniform(0.15, 0.40)
        horizontal, vertical = round(width * fraction), round(height * fraction)
        x1 += horizontal if side == 0 else 0
        y1 += vertical if side == 1 else 0
        x2 -= horizontal if side == 2 else 0
        y2 -= vertical if side == 3 else 0
    elif mode == "context":
        left, top, right, bottom = [rng.uniform(0.04, 0.24) for _ in range(4)]
        x1 -= left * width
        x2 += right * width
        y1 -= top * height
        y2 += bottom * height
    elif mode != "tight":
        raise ValueError(f"Unknown crop mode: {mode}")
    return image.crop(
        (
            max(0, math.floor(x1)),
            max(0, math.floor(y1)),
            min(image.width, math.ceil(x2)),
            min(image.height, math.ceil(y2)),
        )
    )


def background_push_loss(backgrounds, products, margin: float):
    """Penalize normalized backgrounds that are too close to detached product embeddings."""
    similarities = backgrounds @ products.detach().T
    return (similarities.amax(dim=1) - margin).relu().square().mean()
