"""Neutral image preparation shared by synthesis and embedding evaluation."""

from PIL import Image

LETTERBOX_FILL_RGB = (128, 128, 128)  # YOLO/SigLIP neutral padding; gallery composites must match training.


def composite_rgb(image: Image.Image, fill: tuple[int, int, int] = LETTERBOX_FILL_RGB) -> Image.Image:
    if image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, fill)
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        return rgb
    return image.convert("RGB")
