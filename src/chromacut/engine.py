"""Chroma-key extraction engine with despill and edge refinement."""

import numpy as np
from PIL import Image
from scipy.ndimage import binary_erosion


def despill_extract(
    img: Image.Image,
    low_threshold: float = 30.0,
    high_threshold: float = 200.0,
) -> Image.Image:
    """Remove chroma-key background with spill correction and edge erosion.

    Uses the screen subtraction / green-excess approach from VFX compositing.
    """
    px = np.array(img.convert("RGBA"), dtype=np.float32)
    r, g, b = px[:, :, 0], px[:, :, 1], px[:, :, 2]
    max_rb = np.maximum(r, b)
    green_excess = g - max_rb

    # Alpha ramp: linear from low_threshold (opaque) to high_threshold (transparent)
    alpha = np.clip(
        255 - (green_excess - low_threshold) * (255 / (high_threshold - low_threshold)),
        0,
        255,
    )
    alpha[green_excess > high_threshold] = 0
    alpha[green_excess < low_threshold] = 255

    # Despill: clamp green to max(R, B) — strict VFX standard, no buffer
    despilled_g = np.minimum(g, max_rb)

    # Resolution-proportional alpha erosion to kill outermost fringe ring
    solid_mask = alpha > 128
    if solid_mask.any():
        min_dim = min(px.shape[0], px.shape[1])
        iterations = max(1, min(min_dim // 200, 3))
        eroded = binary_erosion(solid_mask, iterations=iterations)
        fringe = solid_mask & ~eroded
        alpha[fringe] = 0

    out = np.stack([r, despilled_g, b, alpha], axis=-1).astype(np.uint8)
    return Image.fromarray(out, "RGBA")


def pad_and_resize(
    img: Image.Image,
    canvas_size: int = 512,
    padding_pct: float = 0.15,
    resample: str = "lanczos",
) -> Image.Image:
    """Tight-crop to visible content, center on padded canvas, resize."""
    if canvas_size < 1:
        raise ValueError("canvas_size must be at least 1")
    if not 0 <= padding_pct < 1:
        raise ValueError("padding_pct must be at least 0 and less than 1")

    arr = np.array(img)
    alpha = arr[:, :, 3]
    mask = alpha >= 128
    if not mask.any():
        return Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))

    rows = np.any(mask, axis=1)
    cols = np.any(mask, axis=0)
    rmin, rmax = np.where(rows)[0][[0, -1]]
    cmin, cmax = np.where(cols)[0][[0, -1]]
    img = img.crop((cmin, rmin, cmax + 1, rmax + 1))

    inner = int(canvas_size * (1 - padding_pct))
    w, h = img.size
    scale = min(inner / w, inner / h)
    new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))

    resample_method = Image.NEAREST if resample == "nearest" else Image.LANCZOS
    img = img.resize((new_w, new_h), resample_method)

    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    canvas.paste(img, ((canvas_size - new_w) // 2, (canvas_size - new_h) // 2))
    return canvas


def despill_crop(
    img: Image.Image,
    cell: dict,
    max_preview_dim: int = 384,
) -> Image.Image:
    """Crop a cell from source, despill, and tight-crop to visible content.

    Returns a tight-cropped RGBA image downscaled to max_preview_dim if needed.
    """
    cropped = img.crop((cell["x"], cell["y"], cell["x"] + cell["w"], cell["y"] + cell["h"]))
    processed = despill_extract(cropped)

    arr = np.array(processed)
    alpha = arr[:, :, 3]
    mask = alpha >= 128
    if not mask.any():
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))

    rows = np.any(mask, axis=1)
    cols = np.any(mask, axis=0)
    rmin, rmax = np.where(rows)[0][[0, -1]]
    cmin, cmax = np.where(cols)[0][[0, -1]]
    tight = processed.crop((cmin, rmin, cmax + 1, rmax + 1))

    # Downscale if larger than max_preview_dim
    w, h = tight.size
    if max(w, h) > max_preview_dim:
        scale = max_preview_dim / max(w, h)
        new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
        tight = tight.resize((new_w, new_h), Image.LANCZOS)

    return tight
