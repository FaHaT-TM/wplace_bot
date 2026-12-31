"""Tests for the wolf app icon assets and the icon builder script."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_app_icon


def _synthetic_ring_image() -> Image.Image:
    """White canvas with a black ring enclosing a white center area."""
    image = Image.new("RGB", (11, 11), (255, 255, 255))
    for x in range(2, 9):
        for y in (2, 8):
            image.putpixel((x, y), (0, 0, 0))
    for y in range(2, 9):
        for x in (2, 8):
            image.putpixel((x, y), (0, 0, 0))
    return image


def test_icon_png_asset_is_transparent_and_square() -> None:
    png_path = REPO_ROOT / "assets" / "icon.png"
    assert png_path.exists()
    image = Image.open(png_path)
    assert image.mode == "RGBA"
    assert image.size == (512, 512)
    # Background corners are fully transparent, artwork center is opaque.
    assert image.getpixel((0, 0))[3] == 0
    assert image.getpixel((256, 256))[3] == 255


def test_icon_ico_asset_has_standard_sizes() -> None:
    ico_path = REPO_ROOT / "assets" / "icon.ico"
    assert ico_path.exists()
    image = Image.open(ico_path)
    sizes = set(image.ico.sizes())
    assert {(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)} <= sizes


def test_background_white_classifier() -> None:
    assert make_app_icon._is_background_white((255, 255, 255))
    assert make_app_icon._is_background_white((240, 240, 235))
    # Warm flame colors are artwork, not paper white.
    assert not make_app_icon._is_background_white((250, 140, 14))
    assert not make_app_icon._is_background_white((24, 48, 79))


def test_border_connected_background_only_marks_border() -> None:
    image = _synthetic_ring_image()
    mask = make_app_icon._border_connected_background(image)
    width = image.width

    def is_bg(x: int, y: int) -> int:
        return mask[y * width + x]

    assert is_bg(0, 0) == 1  # outer white corner
    assert is_bg(3, 0) == 1  # outer white edge
    assert is_bg(5, 5) == 0  # enclosed white center stays artwork
    assert is_bg(2, 2) == 0  # black ring pixel


def test_remove_white_background_preserves_enclosed_white() -> None:
    rgba = make_app_icon.remove_white_background(_synthetic_ring_image())
    assert rgba.getpixel((0, 0))[3] == 0
    # Enclosed white stays (near-)opaque; exact 255 is softened slightly by
    # the edge blur, so assert near-full opacity instead of exact equality.
    assert rgba.getpixel((5, 5))[3] >= 250


def test_background_black_classifier() -> None:
    assert make_app_icon._is_background_black((0, 0, 0))
    assert make_app_icon._is_background_black((12, 10, 18))
    # Saturated artwork colors are not backdrop black.
    assert not make_app_icon._is_background_black((250, 140, 14))
    assert not make_app_icon._is_background_black((220, 30, 30))


def test_transparent_source_enclosed_hole_filled() -> None:
    """Cutout sources: border-connected transparency stays, holes are filled."""
    image = Image.new("RGBA", (7, 7), (0, 0, 0, 0))
    for x in range(1, 6):
        for y in (1, 5):
            image.putpixel((x, y), (10, 10, 10, 255))
    for y in range(1, 6):
        for x in (1, 5):
            image.putpixel((x, y), (10, 10, 10, 255))

    out = make_app_icon.to_transparent_rgba(image)
    assert out.getpixel((0, 0))[3] == 0  # border-connected gap stays transparent
    assert out.getpixel((3, 3))[3] == 255  # enclosed hole becomes opaque


def test_black_background_source_removed() -> None:
    """Dark-backdrop sources: border-connected near-black becomes transparent."""
    image = Image.new("RGB", (11, 11), (0, 0, 0))
    for x in range(3, 8):
        for y in range(3, 8):
            image.putpixel((x, y), (220, 30, 30))

    out = make_app_icon.to_transparent_rgba(image)
    assert out.getpixel((0, 0))[3] == 0
    # Center stays (near-)opaque; exact 255 is softened by the edge blur on
    # this tiny synthetic image.
    assert out.getpixel((5, 5))[3] >= 200
    assert out.getpixel((5, 5))[:3] == (220, 30, 30)


def test_crop_upper_content_keeps_top_part() -> None:
    image = Image.new("RGBA", (20, 40), (0, 0, 0, 0))
    for y in range(8):
        for x in range(20):
            image.putpixel((x, y), (220, 30, 30, 255))  # red "head" on top
    for y in range(32, 40):
        for x in range(20):
            image.putpixel((x, y), (30, 30, 220, 255))  # blue "feet" below

    cropped = make_app_icon.crop_upper_content(image, fraction=0.55)
    assert cropped.height == 22  # 55% of the 40px content bbox
    assert cropped.getpixel((10, 4))[:3] == (220, 30, 30)
    assert cropped.getbbox() == (0, 0, 20, 8)  # bottom (feet) part excluded


def test_add_light_outline_creates_halo() -> None:
    image = Image.new("RGBA", (21, 21), (0, 0, 0, 0))
    for x in range(8, 13):
        for y in range(8, 13):
            image.putpixel((x, y), (10, 10, 10, 255))

    outlined = make_app_icon.add_light_outline(image)
    # Just outside the opaque square there is now a soft halo...
    assert outlined.getpixel((7, 10))[3] > 0
    # ...while far corners stay fully transparent.
    assert outlined.getpixel((0, 0))[3] == 0
    # The artwork itself is unchanged and opaque.
    assert outlined.getpixel((10, 10)) == (10, 10, 10, 255)


def test_app_resource_path_and_titlebar_constants() -> None:
    pytest.importorskip("tkinter")
    import app

    assert app.app_resource_path("assets/icon.png").exists()
    assert app.app_resource_path("assets/icon.ico").exists()
    assert app.APP_USER_MODEL_ID == "placebot.pixelart.automation"
    assert app.TITLEBAR_MIN_WIDTH == 700
    assert app.TITLEBAR_MIN_HEIGHT == 550
    assert app.TRANSPARENT_COLOR == "#010101"
