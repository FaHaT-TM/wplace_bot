"""Build transparent app icon assets from a source image.

Reads ``assets/icon_source.png`` (replace it with the original artwork to
regenerate), removes the white background to transparency (edge-connected
flood fill, so white highlights inside the artwork survive), centers the
content on a square canvas, and writes:

- ``assets/icon.png`` — transparent PNG (512x512)
- ``assets/icon.ico`` — multi-size Windows icon (16/32/48/64/128/256)

Usage: ``python scripts/make_app_icon.py [source.png] [--out-dir assets]``
"""

from __future__ import annotations

import argparse
import logging
from collections import deque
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


def _border_connected_background(rgb: Image.Image) -> bytearray:
    """BFS from the image border over near-white pixels only.

    Returns a 1-byte-per-pixel mask (1 = background). A plain threshold
    flood fill is deliberately NOT used: gradient chaining leaks through
    anti-aliased edges into the artwork, while an explicit binary-mask BFS
    can only ever mark truly near-white, border-connected pixels.
    """
    width, height = rgb.size
    pixels = rgb.load()
    if pixels is None:  # pragma: no cover - Pillow always provides access
        raise ValueError("Could not load image pixels")
    visited = bytearray(width * height)
    queue: deque[tuple[int, int]] = deque()

    def _is_white(x: int, y: int) -> bool:
        raw: Any = pixels[x, y]
        return _is_background_white((int(raw[0]), int(raw[1]), int(raw[2])))

    def _seed(x: int, y: int) -> None:
        idx = y * width + x
        if not visited[idx] and _is_white(x, y):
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
                if not visited[idx] and _is_white(nx, ny):
                    visited[idx] = 1
                    queue.append((nx, ny))
    return visited


def remove_white_background(image: Image.Image) -> Image.Image:
    """Return an RGBA copy with the edge-connected white background removed.

    Only near-white pixels connected to the image border become transparent,
    so bright interior details (teeth, highlights) keep their opacity. The
    alpha edge is eroded by one pixel (``MinFilter``) and slightly blurred
    to kill the white halo.
    """
    rgb = image.convert("RGB")
    width, height = rgb.size
    background = _border_connected_background(rgb)
    alpha_bytes = bytes(0 if bg else 255 for bg in background)
    alpha = Image.frombytes("L", (width, height), alpha_bytes)
    alpha = alpha.filter(ImageFilter.MinFilter(3)).filter(
        ImageFilter.GaussianBlur(0.8)
    )
    rgba = rgb.convert("RGBA")
    rgba.putalpha(alpha)
    return rgba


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
        transparent = remove_white_background(opened)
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
        help="Source image with a white background (default: assets/icon_source.png)",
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
