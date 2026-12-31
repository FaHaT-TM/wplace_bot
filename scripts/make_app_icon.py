"""Build transparent app icon assets from a source image.

Reads ``assets/icon_source.png`` (replace it with the original artwork to
regenerate), makes the background transparent (white/black backdrops are
removed with a border-connected mask so interior details survive; already
transparent cutouts are kept and their enclosed holes filled), centers the
content on a square canvas, and writes:

- ``assets/icon.png`` — transparent PNG (512x512)
- ``assets/icon.ico`` — multi-size Windows icon (16/32/48/64/128/256)

Usage: ``python scripts/make_app_icon.py [source.png] [--out-dir assets]``
"""

from __future__ import annotations

import argparse
import logging
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter

logger = logging.getLogger(__name__)

ICON_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
)
PNG_SIZE: int = 512


def _is_background_white(pixel: tuple[int, int, int]) -> bool:
    """Near-white AND low-saturation (plain paper white, not warm highlights)."""
    r, g, b = pixel
    return r >= 240 and g >= 240 and b >= 235 and (max(r, g, b) - min(r, g, b)) <= 30


def _is_background_black(pixel: tuple[int, int, int]) -> bool:
    """Near-black AND low-saturation (plain black backdrop, not dark artwork)."""
    r, g, b = pixel
    return r <= 24 and g <= 24 and b <= 28 and (max(r, g, b) - min(r, g, b)) <= 24


def _border_connected_mask(
    rgb: Image.Image, is_background: Callable[[tuple[int, int, int]], bool]
) -> bytearray:
    """BFS from the image border over pixels matching ``is_background``.

    Returns a 1-byte-per-pixel mask (1 = background). A plain threshold
    flood fill is deliberately NOT used: gradient chaining leaks through
    anti-aliased edges into the artwork, while an explicit binary-mask BFS
    can only ever mark truly matching, border-connected pixels.
    """
    width, height = rgb.size
    pixels = rgb.load()
    if pixels is None:  # pragma: no cover - Pillow always provides access
        raise ValueError("Could not load image pixels")
    visited = bytearray(width * height)
    queue: deque[tuple[int, int]] = deque()

    def _matches(x: int, y: int) -> bool:
        raw: Any = pixels[x, y]
        return is_background((int(raw[0]), int(raw[1]), int(raw[2])))

    def _seed(x: int, y: int) -> None:
        idx = y * width + x
        if not visited[idx] and _matches(x, y):
            visited[idx] = 1
            queue.append((x, y))

    for x in range(width):
        _seed(x, 0)
        _seed(x, height - 1)
    for y in range(height):
        _seed(0, y)
        _seed(width - 1, y)

    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < width and 0 <= ny < height:
                idx = ny * width + nx
                if not visited[idx] and _matches(nx, ny):
                    visited[idx] = 1
                    queue.append((nx, ny))
    return visited


def _border_connected_background(rgb: Image.Image) -> bytearray:
    """Border-connected near-white mask (see ``_border_connected_mask``)."""
    return _border_connected_mask(rgb, _is_background_white)


def _remove_background(
    image: Image.Image, is_background: Callable[[tuple[int, int, int]], bool]
) -> Image.Image:
    """Return an RGBA copy with the border-connected backdrop removed.

    Only backdrop-matching pixels connected to the image border become
    transparent, so interior details keep their opacity. The alpha edge is
    eroded by one pixel (``MinFilter``) and slightly blurred to kill halos.
    """
    rgb = image.convert("RGB")
    width, height = rgb.size
    background = _border_connected_mask(rgb, is_background)
    alpha_bytes = bytes(0 if bg else 255 for bg in background)
    alpha = Image.frombytes("L", (width, height), alpha_bytes)
    alpha = alpha.filter(ImageFilter.MinFilter(3)).filter(
        ImageFilter.GaussianBlur(0.8)
    )
    rgba = rgb.convert("RGBA")
    rgba.putalpha(alpha)
    return rgba


def remove_white_background(image: Image.Image) -> Image.Image:
    """Return an RGBA copy with the edge-connected white backdrop removed."""
    return _remove_background(image, _is_background_white)


def remove_black_background(image: Image.Image) -> Image.Image:
    """Return an RGBA copy with the edge-connected black backdrop removed."""
    return _remove_background(image, _is_background_black)


def fill_enclosed_transparency(image: Image.Image) -> Image.Image:
    """Make enclosed transparent holes in an RGBA cutout opaque.

    Background-removal tools can punch transparent holes inside very dark
    artwork regions. Pixels that are (near-)transparent but NOT connected
    to the image border are interior holes; making them opaque (their RGB
    is typically black already) keeps the figure solid on any background,
    while genuine see-through gaps connected to the border stay transparent.
    """
    rgba = image.convert("RGBA")
    width, height = rgba.size
    raw = bytearray(rgba.getchannel("A").tobytes())
    visited = bytearray(width * height)
    queue: deque[tuple[int, int]] = deque()

    def _seed(x: int, y: int) -> None:
        idx = y * width + x
        if not visited[idx] and raw[idx] < 128:
            visited[idx] = 1
            queue.append((x, y))

    for x in range(width):
        _seed(x, 0)
        _seed(x, height - 1)
    for y in range(height):
        _seed(0, y)
        _seed(width - 1, y)

    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < width and 0 <= ny < height:
                idx = ny * width + nx
                if not visited[idx] and raw[idx] < 128:
                    visited[idx] = 1
                    queue.append((nx, ny))

    for idx in range(len(raw)):
        if raw[idx] < 128 and not visited[idx]:
            raw[idx] = 255
    rgba.putalpha(Image.frombytes("L", (width, height), bytes(raw)))
    return rgba


def to_transparent_rgba(image: Image.Image) -> Image.Image:
    """Return an RGBA image with a transparent background, any source kind.

    - Already-cut-out RGBA (transparent corners): kept as-is, with enclosed
      transparent holes filled opaque.
    - Dark backdrop: border-connected near-black removed.
    - Light backdrop: border-connected near-white removed.
    """
    if "A" in image.getbands():
        raw_alpha = image.getchannel("A").tobytes()
        last = image.width * image.height - 1
        corners = [
            raw_alpha[0],
            raw_alpha[image.width - 1],
            raw_alpha[last - image.width + 1],
            raw_alpha[last],
        ]
        if all(value < 128 for value in corners):
            return fill_enclosed_transparency(image)
    rgb = image.convert("RGB")
    small = rgb.resize((64, 64), Image.Resampling.LANCZOS)
    sample = small.load()
    if sample is None:  # pragma: no cover - Pillow always provides access
        raise ValueError("Could not load image pixels")
    border_pixels: list[Any] = []
    for x in range(64):
        border_pixels.append(sample[x, 0])
        border_pixels.append(sample[x, 63])
    for y in range(64):
        border_pixels.append(sample[0, y])
        border_pixels.append(sample[63, y])
    luminance = sum(
        (int(p[0]) + int(p[1]) + int(p[2])) / 3 for p in border_pixels
    ) / len(border_pixels)
    if luminance < 96:
        return remove_black_background(image)
    return remove_white_background(image)


def center_on_square(image: Image.Image, size: int = PNG_SIZE) -> Image.Image:
    """Crop to content (with a small padding) and center on a square canvas."""
    bbox = image.getbbox()
    if bbox is not None:
        pad = max(4, int(min(image.size) * 0.02))
        left = max(0, bbox[0] - pad)
        upper = max(0, bbox[1] - pad)
        right = min(image.width, bbox[2] + pad)
        lower = min(image.height, bbox[3] + pad)
        image = image.crop((left, upper, right, lower))
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    scale = min(size / image.width, size / image.height)
    new_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    resized = image.resize(new_size, Image.Resampling.LANCZOS)
    canvas.paste(
        resized,
        ((size - new_size[0]) // 2, (size - new_size[1]) // 2),
        resized,
    )
    return canvas


def build_assets(source: Path, out_dir: Path) -> tuple[Path, Path]:
    """Generate ``icon.png`` and multi-size ``icon.ico`` into ``out_dir``."""
    with Image.open(source) as opened:
        transparent = to_transparent_rgba(opened)
    square = center_on_square(transparent)
    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / "icon.png"
    ico_path = out_dir / "icon.ico"
    square.save(png_path, format="PNG")
    square.save(ico_path, format="ICO", sizes=list(ICON_SIZES))
    logger.info("Wrote %s and %s (sizes %s)", png_path, ico_path, ICON_SIZES)
    return png_path, ico_path


def main() -> None:
    """CLI entry point."""
    project_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source",
        nargs="?",
        default=str(project_root / "assets" / "icon_source.png"),
        help="Source image: white/black backdrop or transparent cutout "
        "(default: assets/icon_source.png)",
    )
    parser.add_argument(
        "--out-dir",
        default=str(project_root / "assets"),
        help="Output directory for icon.png/icon.ico (default: assets)",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    build_assets(Path(args.source), Path(args.out_dir))


if __name__ == "__main__":
    main()
