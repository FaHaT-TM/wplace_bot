"""Unit and integration tests for automatic Pixel Limit synchronization with wplace.live counter."""

from __future__ import annotations

import importlib
import json
import queue
import sys
import time
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from core.bot_worker import BotWorker
from core.data_manager import DataManager
from core.screen_capture import MonitorInfo
from core.site_counter import (
    MON1_IDLE_COUNTER_RECT,
    MON1_PAINT_COUNTER_RECT,
    MON2_IDLE_COUNTER_RECT,
    MON2_PAINT_COUNTER_RECT,
    SiteCounterReading,
    _build_candidate_regions,
    parse_counter_text,
    read_site_pixel_counter,
    recognize_counter_image,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COLORS_JSON_PATH = PROJECT_ROOT / "colors.json"


def _render_counter_crop(
    text: str,
    width: int = 80,
    height: int = 15,
    fg: tuple[int, int, int] = (255, 255, 255),
    bg: tuple[int, int, int] = (30, 90, 210),
) -> np.ndarray:
    """Render a realistic small UI counter screenshot crop at target pixel dimensions."""
    # Render crisp UI text at 2x and downsample with Lanczos to simulate browser anti-aliasing
    scale = 2
    canvas = Image.new("RGB", (width * scale, height * scale), color=bg)
    draw = ImageDraw.Draw(canvas)
    font: ImageFont.ImageFont | ImageFont.FreeTypeFont
    target_px = max(16, (height - 3) * scale)
    try:
        font = ImageFont.load_default(size=target_px)
    except TypeError:
        font = ImageFont.load_default()
    for candidate_font in (
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/calibrib.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ):
        if Path(candidate_font).exists():
            font = ImageFont.truetype(candidate_font, size=target_px)
            break

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = max(2, (width * scale - tw) // 2 - bbox[0])
    ty = max(0, (height * scale - th) // 2 - bbox[1])
    draw.text((tx, ty), text, fill=fg, font=font)
    small = canvas.resize((width, height), Image.Resampling.LANCZOS)
    return np.array(small, dtype=np.uint8)


# ---------------------------------------------------------------------------
# 1. Preset coordinate geometry & text parser
# ---------------------------------------------------------------------------


def test_preset_counter_rectangles_match_dual_monitor_coordinates() -> None:
    """Preset rectangles match Monitor 1 (1680x1050) and Monitor 2 (1920x1080) coordinates."""
    # Monitor 1 idle: (845, 1000) -> (925, 1015)
    assert MON1_IDLE_COUNTER_RECT == (845, 1000, 80, 15)
    # Monitor 1 painting: (1405, 985) -> (1475, 1000)
    assert MON1_PAINT_COUNTER_RECT == (1405, 985, 70, 15)
    # Monitor 2 idle: (2650, 1000) -> (2725, 1010)
    assert MON2_IDLE_COUNTER_RECT == (2650, 1000, 75, 10)
    # Monitor 2 painting: (3205, 980) -> (3275, 990)
    assert MON2_PAINT_COUNTER_RECT == (3205, 980, 70, 10)


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("148/500", (148, 500)),
        ("42 / 1000", (42, 1000)),
        ("0/62", (0, 62)),
        ("Paint 395 / 500", (395, 500)),
        ("(1200/5000)", (1200, 5000)),
        ("", None),
        ("Ready", None),
        ("123/", None),
    ],
)
def test_parse_counter_text_variants(
    raw_text: str, expected: tuple[int, int] | None
) -> None:
    """parse_counter_text extracts (available, maximum) from 'X / Y' counter strings."""
    assert parse_counter_text(raw_text) == expected


# ---------------------------------------------------------------------------
# 2. Pure CV digit + slash recognition on tiny 80x15 and 70x10 crops
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("counter_str", "w", "h", "fg", "bg", "expected_pair"),
    [
        ("148/500", 80, 15, (255, 255, 255), (25, 95, 215), (148, 500)),
        ("20/62", 70, 15, (25, 25, 30), (242, 244, 248), (20, 62)),
        ("395/960", 80, 15, (255, 255, 255), (30, 30, 35), (395, 960)),
        ("0/500", 75, 12, (255, 255, 255), (40, 100, 220), (0, 500)),
        ("74/120", 70, 11, (20, 20, 20), (250, 250, 250), (74, 120)),
    ],
)
def test_recognize_counter_image_reads_tiny_crops_across_themes(
    counter_str: str,
    w: int,
    h: int,
    fg: tuple[int, int, int],
    bg: tuple[int, int, int],
    expected_pair: tuple[int, int],
) -> None:
    """recognize_counter_image accurately reads light-on-dark and dark-on-light crops."""
    crop_rgb = _render_counter_crop(counter_str, width=w, height=h, fg=fg, bg=bg)
    recognized = recognize_counter_image(crop_rgb, allow_winocr=False)
    parsed = parse_counter_text(recognized)
    assert parsed == expected_pair, (
        f"Expected {expected_pair} for {counter_str!r}, got recognized={recognized!r}"
    )


# ---------------------------------------------------------------------------
# 3. Multi-monitor & phase-aware counter scanning
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. Multi-monitor & phase-aware counter scanning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phase", ["before_paint", "stopped", "after_paint", "unknown_phase"]
)
def test_build_candidate_regions_uses_paint_regions_for_paint_phases(
    phase: str,
) -> None:
    """Painting-related phases must query only the second (painting mode) counter regions."""
    regions = _build_candidate_regions(phase, preferred_monitor=None)
    assert [label for label, _rect in regions] == [
        "Monitor 1 (painting mode)",
        "Monitor 2 (painting mode)",
    ]
    assert regions[0][1] == MON1_PAINT_COUNTER_RECT
    assert regions[1][1] == MON2_PAINT_COUNTER_RECT


@pytest.mark.parametrize("phase", ["startup", "manual"])
def test_build_candidate_regions_uses_idle_regions_for_startup_and_manual(
    phase: str,
) -> None:
    """Startup and manual sync must query only the first (idle) counter regions."""
    regions = _build_candidate_regions(phase, preferred_monitor=None)
    assert [label for label, _rect in regions] == [
        "Monitor 1 (before painting)",
        "Monitor 2 (before painting)",
    ]
    assert regions[0][1] == MON1_IDLE_COUNTER_RECT
    assert regions[1][1] == MON2_IDLE_COUNTER_RECT


def test_build_candidate_regions_orders_by_preferred_monitor() -> None:
    """The inferred monitor's region is queried before the other monitor's region."""
    regions = _build_candidate_regions("before_paint", preferred_monitor=2)
    assert [label for label, _rect in regions] == [
        "Monitor 2 (painting mode)",
        "Monitor 1 (painting mode)",
    ]
    regions_idle = _build_candidate_regions("startup", preferred_monitor=2)
    assert [label for label, _rect in regions_idle] == [
        "Monitor 2 (before painting)",
        "Monitor 1 (before painting)",
    ]


def test_read_site_pixel_counter_checks_only_paint_regions_for_paint_phases(
    tmp_path: Path,
) -> None:
    """Paint phases must scan only second counters; first counters must never be queried."""
    dual_monitors = [
        MonitorInfo(index=1, left=0, top=0, width=1680, height=1050, is_primary=True),
        MonitorInfo(index=2, left=1680, top=0, width=1920, height=1080, is_primary=False),
    ]

    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    # Canvas on Monitor 2 -> Monitor 2 regions are queried first.
    dm.set_canvas_region((2100, 200, 400, 400))
    dm.set_palette_region((2100, 750, 400, 80))

    queried_regions: list[tuple[int, int, int, int]] = []

    class FakeCounterCapturer:
        def monitors(self) -> list[MonitorInfo]:
            return dual_monitors

        def screen_size(self) -> tuple[int, int]:
            return (3600, 1080)

        def screenshot(self, region: tuple[int, int, int, int]) -> np.ndarray:
            queried_regions.append(region)
            left, _top, w, h = region
            # Only the second (painting mode) Monitor 2 counter shows a readable value.
            if abs(left - MON2_PAINT_COUNTER_RECT[0]) <= 10:
                return _render_counter_crop("245/500", width=w, height=max(12, h))
            return np.full((h, w, 3), 40, dtype=np.uint8)

    reading = read_site_pixel_counter(
        data_manager=dm,
        phase="before_paint",
        capturer=FakeCounterCapturer(),
        debug_image_path=str(tmp_path / "counter_debug.png"),
        allow_winocr=False,
    )

    assert reading is not None
    assert (reading.available, reading.maximum) == (245, 500)
    assert "Monitor 2" in reading.source_label
    # The preferred Monitor 2 painting rect is queried first.
    assert queried_regions[0][0] >= 1680

    # Every queried rect must be a painting mode rect (base or 6px-padded variant).
    queried_lefts = {region[0] for region in queried_regions}
    allowed_lefts = {
        MON1_PAINT_COUNTER_RECT[0],
        MON1_PAINT_COUNTER_RECT[0] - 6,
        MON2_PAINT_COUNTER_RECT[0],
        MON2_PAINT_COUNTER_RECT[0] - 6,
    }
    assert queried_lefts <= allowed_lefts
    # First (idle) counter rects must never be queried during painting phases.
    idle_lefts = {
        MON1_IDLE_COUNTER_RECT[0],
        MON1_IDLE_COUNTER_RECT[0] - 6,
        MON2_IDLE_COUNTER_RECT[0],
        MON2_IDLE_COUNTER_RECT[0] - 6,
    }
    assert queried_lefts.isdisjoint(idle_lefts)

    # Single monitor (1680x1050): only Monitor 1 painting rect may be queried.
    single_monitor = [
        MonitorInfo(index=1, left=0, top=0, width=1680, height=1050, is_primary=True)
    ]
    queried_single: list[tuple[int, int, int, int]] = []

    class SingleMonitorCapturer:
        def monitors(self) -> list[MonitorInfo]:
            return single_monitor

        def screen_size(self) -> tuple[int, int]:
            return (1680, 1050)

        def screenshot(self, region: tuple[int, int, int, int]) -> np.ndarray:
            queried_single.append(region)
            left, _top, w, h = region
            if abs(left - MON1_PAINT_COUNTER_RECT[0]) <= 10:
                return _render_counter_crop("88/300", width=w, height=h)
            return np.full((h, w, 3), 40, dtype=np.uint8)

    reading_single = read_site_pixel_counter(
        data_manager=dm,
        phase="after_paint",
        capturer=SingleMonitorCapturer(),
        debug_image_path=None,
        allow_winocr=False,
    )
    assert reading_single is not None
    assert (reading_single.available, reading_single.maximum) == (88, 300)
    assert all(r[0] + r[2] <= 1680 for r in queried_single)


def test_read_site_pixel_counter_checks_only_idle_regions_for_startup_and_manual(
    tmp_path: Path,
) -> None:
    """Startup / manual sync must scan only first counters; paint rects must never be queried."""
    dual_monitors = [
        MonitorInfo(index=1, left=0, top=0, width=1680, height=1050, is_primary=True),
        MonitorInfo(index=2, left=1680, top=0, width=1920, height=1080, is_primary=False),
    ]

    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 100, 300, 300))
    dm.set_palette_region((100, 500, 300, 60))

    queried_regions: list[tuple[int, int, int, int]] = []

    class FakeCounterCapturer:
        def monitors(self) -> list[MonitorInfo]:
            return dual_monitors

        def screen_size(self) -> tuple[int, int]:
            return (3600, 1080)

        def screenshot(self, region: tuple[int, int, int, int]) -> np.ndarray:
            queried_regions.append(region)
            left, _top, w, h = region
            # Only the first (idle) Monitor 1 counter shows a readable value.
            if abs(left - MON1_IDLE_COUNTER_RECT[0]) <= 10:
                return _render_counter_crop("320/800", width=w, height=max(12, h))
            return np.full((h, w, 3), 40, dtype=np.uint8)

    reading = read_site_pixel_counter(
        data_manager=dm,
        phase="startup",
        capturer=FakeCounterCapturer(),
        debug_image_path=None,
        allow_winocr=False,
    )

    assert reading is not None
    assert (reading.available, reading.maximum) == (320, 800)
    assert "Monitor 1 (before painting)" == reading.source_label

    queried_lefts = {region[0] for region in queried_regions}
    allowed_lefts = {
        MON1_IDLE_COUNTER_RECT[0],
        MON1_IDLE_COUNTER_RECT[0] - 6,
        MON2_IDLE_COUNTER_RECT[0],
        MON2_IDLE_COUNTER_RECT[0] - 6,
    }
    assert queried_lefts <= allowed_lefts
    paint_lefts = {
        MON1_PAINT_COUNTER_RECT[0],
        MON1_PAINT_COUNTER_RECT[0] - 6,
        MON2_PAINT_COUNTER_RECT[0],
        MON2_PAINT_COUNTER_RECT[0] - 6,
    }
    assert queried_lefts.isdisjoint(paint_lefts)

    # Manual sync phase behaves the same way.
    queried_regions.clear()

    class BlankIdleCapturer(FakeCounterCapturer):
        def screenshot(self, region: tuple[int, int, int, int]) -> np.ndarray:
            queried_regions.append(region)
            left, _top, w, h = region
            if abs(left - MON2_IDLE_COUNTER_RECT[0]) <= 10:
                return _render_counter_crop("70/250", width=w, height=max(12, h))
            return np.full((h, w, 3), 40, dtype=np.uint8)

    reading_manual = read_site_pixel_counter(
        data_manager=dm,
        phase="manual",
        capturer=BlankIdleCapturer(),
        debug_image_path=None,
        allow_winocr=False,
    )
    assert reading_manual is not None
    assert (reading_manual.available, reading_manual.maximum) == (70, 250)
    assert "Monitor 2" in reading_manual.source_label
    queried_lefts_manual = {region[0] for region in queried_regions}
    assert queried_lefts_manual <= allowed_lefts
    assert queried_lefts_manual.isdisjoint(paint_lefts)


# ---------------------------------------------------------------------------
# 4. End-to-end BotWorker & ControlTab lifecycle sync (startup, before, stop, after)
# ---------------------------------------------------------------------------


def test_bot_worker_syncs_limit_before_and_after_painting_and_respects_manual_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BotWorker syncs pixel_limit with site counter before & after painting, and ControlTab updates UI."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 100, 300, 300))
    dm.set_palette_region((100, 500, 300, 60))
    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={
            (10 * i, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)}
            for i in range(1, 7)  # 6 unpainted Red pixels
        },
        color_position_map={(237, 28, 36): (120, 520)},
    )

    # Site starts with 3/500 available pixels, and drops by 1 per painted pixel!
    site_state = {"available": 3, "maximum": 500}
    sync_phases_seen: list[str] = []

    def fake_counter_provider(phase: str) -> SiteCounterReading | None:
        sync_phases_seen.append(phase)
        return SiteCounterReading(
            available=site_state["available"],
            maximum=site_state["maximum"],
            raw_text=f"{site_state['available']}/{site_state['maximum']}",
            source_label="Monitor 1 (painting)",
            region=MON1_PAINT_COUNTER_RECT,
        )

    canvas_clicks: list[tuple[int, int]] = []

    class CountingMouse:
        def __init__(self) -> None:
            self.pos = types.SimpleNamespace(x=0, y=0)

        def position(self) -> Any:
            return self.pos

        def moveTo(self, x: int, y: int) -> None:
            self.pos = types.SimpleNamespace(x=x, y=y)

        def click(self, x: int, y: int) -> None:
            self.pos = types.SimpleNamespace(x=x, y=y)
            if (x, y) != (120, 520):
                canvas_clicks.append((x, y))
                site_state["available"] = max(0, site_state["available"] - 1)

    worker = BotWorker(
        dm,
        mouse_controller=CountingMouse(),
        palette_switch_delay=0.0,
        counter_provider=fake_counter_provider,
    )
    q1: queue.Queue[dict[str, Any]] = queue.Queue()

    # Even though settings["pixel_limit"] was 1000, site has 3/500 and manual_override=False -> paints 3!
    worker.start_bot(q1, {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],  "pixel_limit": 1000, "tolerance": 1, "delay": 0, "manual_limit_override": False })
    assert worker.thread is not None
    worker.thread.join(timeout=3.0)

    assert len(canvas_clicks) == 3
    assert sync_phases_seen == ["before_paint", "after_paint"]

    msgs1: list[dict[str, Any]] = []
    while not q1.empty():
        msgs1.append(q1.get_nowait())
    sync_msgs = [m for m in msgs1 if m["type"] == "site_limit_synced"]
    assert len(sync_msgs) == 2
    assert sync_msgs[0]["reading"].available == 3
    assert sync_msgs[1]["reading"].available == 0

    # Now recharge site to 10/500, but user manually sets limit=2 (manual_limit_override=True) -> paints 2!
    site_state["available"] = 10
    q2: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(q2, {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],  "pixel_limit": 2, "tolerance": 1, "delay": 0, "manual_limit_override": True })
    assert worker.thread is not None
    worker.thread.join(timeout=3.0)
    # 3 painted in run 1 + 2 painted in run 2 = 5 total canvas clicks
    assert len(canvas_clicks) == 5
    assert site_state["available"] == 8

    # Verify ControlTab UI applies SiteCounterReading cleanly (updates limit var, scale max, and badge)
    fake_tk = types.ModuleType("tkinter")
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_msgbox = types.ModuleType("tkinter.messagebox")
    fake_tk.END = "end"  # type: ignore[attr-defined]
    fake_tk.TclError = RuntimeError  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    fake_tk.messagebox = fake_msgbox  # type: ignore[attr-defined]
    fake_ttk.Style = lambda: types.SimpleNamespace(configure=lambda *a, **kw: None)  # type: ignore[attr-defined]

    fake_ctk = types.ModuleType("customtkinter")
    for _ctk_name in (
        "CTk",
        "CTkFrame",
        "CTkButton",
        "CTkLabel",
        "CTkSlider",
        "CTkOptionMenu",
        "CTkComboBox",
        "CTkCheckBox",
        "CTkSwitch",
        "CTkScrollbar",
        "CTkScrollableFrame",
        "CTkTextbox",
        "CTkProgressbar",
        "CTkSegmentedButton",
        "set_appearance_mode",
        "set_default_color_theme",
    ):
        setattr(fake_ctk, _ctk_name, _FakeCTkWidget)
    monkeypatch.setitem(sys.modules, "customtkinter", fake_ctk)

    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", fake_msgbox)
    monkeypatch.delitem(sys.modules, "gui.tabs.control_tab", raising=False)
    control_mod = importlib.import_module("gui.tabs.control_tab")

    class DummyVar:
        def __init__(self, value: Any) -> None:
            self._v = value

        def get(self) -> Any:
            return self._v

        def set(self, value: Any) -> None:
            self._v = value

    class DummyScale:
        def __init__(self) -> None:
            self.to = 5000
            self.val = 1000

        def config(self, **kw: Any) -> None:
            if "to" in kw:
                self.to = kw["to"]

        def configure(self, **kw: Any) -> None:
            self.config(**kw)

        def set(self, val: Any) -> None:
            self.val = int(val)

    class DummyLabel:
        def __init__(self) -> None:
            self.text = ""
            self.fg = ""

        def config(self, **kw: Any) -> None:
            if "text" in kw:
                self.text = kw["text"]
            if "foreground" in kw:
                self.fg = kw["foreground"]
            if "style" in kw:
                pass

        def configure(self, **kw: Any) -> None:
            self.config(**kw)

    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab.data_manager = dm
    tab.max_pixel_limit = 5000
    tab._syncing_pixel_limit = False
    tab._last_valid_pixel_limit = 1000
    tab._manual_limit_override = True
    tab._save_timer = None
    tab.pixel_limit_var = DummyVar(1000)
    tab.pixel_limit_entry = DummyLabel()
    tab.pixel_limit_scale = DummyScale()
    tab.site_sync_label = DummyLabel()
    tab.main_window = types.SimpleNamespace(
        is_running=False,
        save_user_settings=lambda: None,
        root=types.SimpleNamespace(after_cancel=lambda _t: None, after=lambda *_a: None),
    )

    reading_after = SiteCounterReading(
        available=8,
        maximum=500,
        raw_text="8/500",
        source_label="Monitor 1 (painting)",
        region=MON1_PAINT_COUNTER_RECT,
    )
    tab.apply_site_counter_reading(reading_after, phase="after_paint")
    assert tab.pixel_limit_var.get() == 8
    assert tab.pixel_limit_scale.to == 500
    assert tab.pixel_limit_scale.val == 8
    assert tab._manual_limit_override is False
    assert "8 / 500" in tab.site_sync_label.text


def test_bot_worker_emits_stopped_sync_phase_when_halted_by_user(
    tmp_path: Path,
) -> None:
    """Stopping an active painting run triggers a 'stopped' site counter sync."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 100, 300, 300))
    dm.set_palette_region((100, 500, 300, 60))
    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={
            (10 * i, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)}
            for i in range(1, 12)
        },
        color_position_map={(237, 28, 36): (120, 520)},
    )

    phases: list[str] = []
    worker_ref: dict[str, BotWorker] = {}

    def stop_counter_provider(phase: str) -> SiteCounterReading | None:
        phases.append(phase)
        return SiteCounterReading(
            available=50 if phase == "before_paint" else 49,
            maximum=500,
            raw_text="49/500",
            source_label="Monitor 1 (painting mode)",
            region=MON1_PAINT_COUNTER_RECT,
        )

    class StopAfterFirstPixelMouse:
        def __init__(self) -> None:
            self.pos = types.SimpleNamespace(x=0, y=0)
            self.clicks = 0

        def position(self) -> Any:
            return self.pos

        def click(self, x: int, y: int) -> None:
            self.pos = types.SimpleNamespace(x=x, y=y)
            self.clicks += 1
            if self.clicks >= 2:  # 1 palette click + 1 canvas pixel click
                worker_ref["w"].stop_bot()

    worker = BotWorker(
        dm,
        mouse_controller=StopAfterFirstPixelMouse(),
        palette_switch_delay=0.0,
        counter_provider=stop_counter_provider,
    )
    worker_ref["w"] = worker

    q: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(q, {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 50, "tolerance": 1, "delay": 100})
    assert worker.thread is not None
    worker.thread.join(timeout=3.0)

    assert phases == ["before_paint", "stopped"]


# ---------------------------------------------------------------------------
# 5. Auto-sync switch (ControlTab, DataManager, and startup gating)
# ---------------------------------------------------------------------------


class _DummyVar:
    """Minimal Tkinter-like variable stub for ControlTab unit tests."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def get(self) -> Any:
        return self._value

    def set(self, value: Any) -> None:
        self._value = value


class _FakeCTkWidget:
    """Minimal stand-in for any CustomTkinter widget in headless tests."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def pack(self, *args: Any, **kwargs: Any) -> None:
        pass

    def grid(self, *args: Any, **kwargs: Any) -> None:
        pass

    def config(self, *args: Any, **kwargs: Any) -> None:
        pass

    def configure(self, *args: Any, **kwargs: Any) -> None:
        pass

    def bind(self, *args: Any, **kwargs: Any) -> None:
        pass

    def winfo_children(self) -> list[Any]:
        return []

    def destroy(self) -> None:
        pass

    def set(self, *args: Any, **kwargs: Any) -> None:
        pass

    def get(self) -> Any:
        return ""


def _install_fake_tkinter(monkeypatch: Any) -> None:
    """Register headless tkinter modules in sys.modules for GUI unit testing."""
    fake_tk = types.ModuleType("tkinter")
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_msgbox = types.ModuleType("tkinter.messagebox")
    fake_tk.END = "end"  # type: ignore[attr-defined]
    fake_tk.TclError = RuntimeError  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    fake_tk.messagebox = fake_msgbox  # type: ignore[attr-defined]

    fake_ctk = types.ModuleType("customtkinter")
    for _ctk_name in (
        "CTk",
        "CTkFrame",
        "CTkButton",
        "CTkLabel",
        "CTkSlider",
        "CTkOptionMenu",
        "CTkComboBox",
        "CTkCheckBox",
        "CTkSwitch",
        "CTkScrollbar",
        "CTkScrollableFrame",
        "CTkTextbox",
        "CTkProgressbar",
        "CTkSegmentedButton",
        "set_appearance_mode",
        "set_default_color_theme",
    ):
        setattr(fake_ctk, _ctk_name, _FakeCTkWidget)
    monkeypatch.setitem(sys.modules, "customtkinter", fake_ctk)

    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", fake_msgbox)
    for mod_name in [
        "app",
        "gui.tabs.control_tab",
        "gui.tabs",
        "gui.region_selector",
        "gui",
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


def test_data_manager_default_preference_auto_sync_site_limit(
    tmp_path: Path,
) -> None:
    """Fresh DataManager defaults the auto-sync switch to enabled (existing behavior)."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    assert dm.user_settings["preferences"]["auto_sync_site_limit"] is True
    assert dm.get_preference("auto_sync_site_limit") is True


def test_data_manager_persists_saved_auto_sync_preference(tmp_path: Path) -> None:
    """A saved auto_sync_site_limit preference is loaded and persisted verbatim."""
    settings_path = tmp_path / "user_settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "color_profiles": {"Default": {"colors": {"1": {"enabled": True}}}},
                "active_color_profile": "Default",
                "preferences": {"auto_sync_site_limit": False},
            }
        ),
        encoding="utf-8",
    )
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(settings_path),
    )
    assert dm.get_preference("auto_sync_site_limit") is False

    dm.update_preference("auto_sync_site_limit", True)
    reloaded = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(settings_path),
    )
    assert reloaded.get_preference("auto_sync_site_limit") is True


def test_control_tab_auto_sync_enabled_property_reads_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``auto_sync_enabled`` reflects the checkbox state and defaults to enabled."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab.auto_sync_var = None
    assert tab.auto_sync_enabled is True
    tab.auto_sync_var = _DummyVar(False)
    assert tab.auto_sync_enabled is False
    tab.auto_sync_var = _DummyVar(True)
    assert tab.auto_sync_enabled is True


def test_control_tab_execute_bot_start_passes_auto_sync_setting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bot settings dict must carry the auto-sync switch value."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab.auto_sync_var = _DummyVar(False)
    tab._manual_limit_override = False
    tab.pixel_limit_var = _DummyVar(100)
    tab.max_pixel_limit = 5000
    tab.message_queue = queue.Queue()
    tab.data_manager = types.SimpleNamespace()

    captured: dict[str, Any] = {}

    class DummyBotWorker:
        def start_bot(
            self,
            message_queue: queue.Queue[dict[str, Any]],
            config: dict[str, Any],
        ) -> None:
            captured["config"] = config
            captured["queue"] = message_queue

    tab.bot_worker = DummyBotWorker()
    tab.main_window = types.SimpleNamespace(
        get_enabled_colors=lambda: [
            {"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}
        ],
        setup_tab=types.SimpleNamespace(
            tolerance_var=_DummyVar(1),
            delay_var=_DummyVar(15),
        ),
    )

    tab._execute_bot_start(dry_run=False)

    assert captured["config"]["auto_sync_site_limit"] is False


def test_control_tab_sync_worker_hard_timeout_resets_flag_and_reports_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung read_site_pixel_counter must not leave the sync stuck forever.

    Even if the internal read stalls past every per-call timeout, the worker's
    hard backstop timeout abandons it, clears ``_sync_in_progress``, and
    enqueues an error so the UI can recover instead of staying on
    \"Reading screen...\".
    """
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")

    # Shrink the hard backstop so the test finishes quickly.
    monkeypatch.setattr(control_mod, "SITE_COUNTER_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(control_mod, "SITE_COUNTER_SYNC_BACKSTOP_SECONDS", 0.3)

    def _hang(*_args: Any, **_kwargs: Any) -> Any:
        # Simulate a read that never returns (deadlock / stuck OCR).
        time.sleep(5.0)
        return None

    monkeypatch.setattr(control_mod, "read_site_pixel_counter", _hang)

    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    msg_q: queue.Queue[dict[str, Any]] = queue.Queue()
    tab.message_queue = msg_q
    tab.data_manager = types.SimpleNamespace()
    tab._sync_in_progress = False
    tab.site_sync_label = types.SimpleNamespace(
        config=lambda **_kw: None, configure=lambda **_kw: None
    )
    tab.log_message = lambda _msg: None

    tab.request_site_limit_sync(phase="manual")
    assert tab._sync_in_progress is True

    # Wait for the worker to hit the hard backstop and enqueue its result.
    deadline = time.monotonic() + 3.0
    result: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        try:
            result = msg_q.get(timeout=0.05)
            break
        except queue.Empty:
            continue

    assert result is not None
    assert result["type"] == "site_limit_synced"
    assert result["reading"] is None
    assert "timed out" in str(result.get("error", "")).lower()
    # The in-progress flag must be cleared so a later sync/stop is not blocked.
    assert tab._sync_in_progress is False


def test_control_tab_stop_bot_gates_stopped_sync_on_auto_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop-phase site sync only fires when auto-sync is enabled."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab._pending_start_after_analysis = True
    tab._pending_dry_run_after_analysis = False
    tab.stop_btn = types.SimpleNamespace(
        config=lambda **_kw: None, configure=lambda **_kw: None
    )
    tab.bot_worker = types.SimpleNamespace(
        stop_bot=lambda: None, supersede=lambda: None, thread=None
    )
    tab.main_window = types.SimpleNamespace(
        is_running=False,
        analysis_worker=None,
        save_user_settings=lambda: None,
        root=types.SimpleNamespace(after_cancel=lambda _t: None, after=lambda *_a: None),
    )
    tab.status_label = types.SimpleNamespace(
        config=lambda **_kw: None, configure=lambda **_kw: None
    )
    tab._update_start_button_state = lambda: None
    tab.refresh_session_status = lambda: None
    tab.log_message = lambda _msg: None

    sync_calls: list[str] = []

    def fake_sync(phase: str = "manual") -> None:
        sync_calls.append(phase)

    tab.request_site_limit_sync = fake_sync

    # Auto-sync disabled -> no stop-phase sync.
    tab.auto_sync_var = _DummyVar(False)
    tab._stop_bot()
    assert sync_calls == []

    # Auto-sync enabled -> stop-phase sync fires once.
    sync_calls.clear()
    tab._pending_start_after_analysis = True
    tab.auto_sync_var = _DummyVar(True)
    tab._stop_bot()
    assert sync_calls == ["stopped"]


def test_place_bot_gui_startup_sync_respects_auto_sync_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_trigger_startup_site_sync`` only syncs when auto-sync is enabled."""
    _install_fake_tkinter(monkeypatch)
    app_mod = importlib.import_module("app")

    sync_calls: list[str] = []

    class _FakeControlTab:
        def __init__(self, enabled: bool) -> None:
            self.auto_sync_enabled = enabled

        def request_site_limit_sync(self, phase: str = "manual") -> None:
            sync_calls.append(phase)

    fake_gui = types.SimpleNamespace(control_tab=_FakeControlTab(False))
    app_mod.PlaceBotGUI._trigger_startup_site_sync(fake_gui)
    assert sync_calls == []

    fake_gui.control_tab = _FakeControlTab(True)
    app_mod.PlaceBotGUI._trigger_startup_site_sync(fake_gui)
    assert sync_calls == ["startup"]

    fake_gui.control_tab = None
    app_mod.PlaceBotGUI._trigger_startup_site_sync(fake_gui)
    assert sync_calls == ["startup"]



def test_screenshot_serializes_concurrent_full_desktop_captures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent ``ImageGrab.grab(all_screens=True)`` calls must be serialized.

    A superseded bot run's after-paint site-counter sync and a new run's
    reanalysis both capture the full desktop. Two simultaneous
    ``ImageGrab.grab(all_screens=True)`` calls can deadlock the Windows display
    capture, hanging the reanalysis so its ``analysis_complete`` is never
    delivered and the pending start can never proceed. The capture lock must
    force captures to run one-at-a-time (max concurrency == 1).
    """
    from core.screen_capture import PyAutoGUIScreenCapturer

    active = 0
    max_active = 0
    lock = __import__("threading").Lock()

    def _tracked_grab(*args: Any, **kwargs: Any):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        # Simulate a slow capture while holding the "grab".
        import time

        time.sleep(0.05)
        with lock:
            active -= 1
        # Return a real PIL image so screenshot() can convert it.
        from PIL import Image as _PILImage

        return _PILImage.new("RGB", (4, 4), (0, 0, 0))

    import PIL.ImageGrab as _ImageGrab

    monkeypatch.setattr(_ImageGrab, "grab", _tracked_grab)

    capturer = PyAutoGUIScreenCapturer()
    results = []

    def _do_screenshot() -> Any:
        results.append(capturer.screenshot((0, 0, 8, 8)))

    threads = [
        __import__("threading").Thread(target=_do_screenshot) for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 2
    # The two concurrent captures must never have overlapped.
    assert max_active == 1


# ---------------------------------------------------------------------------
# Regression: OCR timeout, Stop-button reset, sync-worker error handling
# ---------------------------------------------------------------------------


class _DummyWidget:
    """Widget stub tracking configured state/text for assertions."""

    def __init__(self, state: str = "normal", text: str = "") -> None:
        self.state = state
        self.text = text

    def configure(self, **kwargs: object) -> None:
        if "state" in kwargs:
            self.state = str(kwargs["state"])
        if "text" in kwargs:
            self.text = str(kwargs["text"])

    def config(self, **kwargs: object) -> None:
        self.configure(**kwargs)


def test_try_winocr_times_out_stuck_recognition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung winocr.recognize_pil_sync must time out and return None, not hang."""
    import time

    import core.site_counter as sc
    from core.site_counter import _try_winocr

    monkeypatch.setattr(sc.sys, "platform", "win32")
    monkeypatch.setattr(sc, "OCR_TIMEOUT_SECONDS", 0.2)

    fake_winocr = types.ModuleType("winocr")

    def _hang(*args: Any, **kwargs: Any) -> None:
        time.sleep(2)  # simulate an uninterruptible stuck OCR call

    fake_winocr.recognize_pil_sync = _hang  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "winocr", fake_winocr)

    img = np.zeros((20, 40, 3), dtype=np.uint8)
    # Must return None (timeout) instead of blocking forever.
    assert _try_winocr(img) is None


def test_stop_bot_resets_ui_even_when_thread_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop must reset buttons/progress/status even if the worker thread is stuck."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab._pending_start_after_analysis = False
    tab._pending_dry_run_after_analysis = False
    tab.start_btn = _DummyWidget(state="disabled")
    tab.resume_btn = _DummyWidget(state="disabled")
    tab.reset_progress_btn = _DummyWidget(state="disabled")
    tab.dry_run_btn = _DummyWidget(state="disabled")
    tab.stop_btn = _DummyWidget(state="normal")
    tab.progress_var = _DummyVar(0.5)
    tab.status_label = _DummyWidget(text="Painting...")
    tab.log_message = lambda _m: None
    tab.refresh_session_status = lambda: None
    tab._update_start_button_state = lambda: None
    tab.auto_sync_var = _DummyVar(False)

    # Bot worker with an ALIVE (stuck) thread — Stop cannot interrupt it.
    tab.bot_worker = types.SimpleNamespace(
        stop_bot=lambda: None,
        supersede=lambda: None,
        thread=types.SimpleNamespace(is_alive=lambda: True),
    )
    tab.main_window = types.SimpleNamespace(
        is_running=True,
        analysis_worker=None,
        save_user_settings=lambda: None,
        root=types.SimpleNamespace(
            after_cancel=lambda _t: None, after=lambda *_a: None
        ),
    )
    tab.request_site_limit_sync = lambda phase="manual": None

    tab._stop_bot()

    assert tab.main_window.is_running is False
    assert tab.start_btn.state == "normal"
    assert tab.resume_btn.state == "normal"
    assert tab.reset_progress_btn.state == "normal"
    assert tab.dry_run_btn.state == "normal"
    assert tab.stop_btn.state == "disabled"
    assert tab.progress_var.get() == 0.0
    # Stop shows "Stopping..." immediately; the final "Stopped by user" status
    # is set by the worker's completion/finished handlers once the loop exits.
    assert "Stopping" in tab.status_label.text


def test_request_site_limit_sync_worker_logs_error_and_resets_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising sync must be logged, enqueue an error result, and reset the flag."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab._sync_in_progress = False
    tab.site_sync_label = _DummyWidget()
    tab.data_manager = types.SimpleNamespace()
    msg_queue: queue.Queue = queue.Queue()
    tab.message_queue = msg_queue

    logged: list[str] = []
    tab.log_message = lambda m: logged.append(m)

    def _raise(**_kw: Any) -> None:
        raise RuntimeError("sync boom")

    monkeypatch.setattr(control_mod, "read_site_pixel_counter", _raise)

    tab.request_site_limit_sync(phase="manual")

    # Wait for the daemon worker to finish (it raises immediately).
    deadline = time.monotonic() + 2.0
    while tab._sync_in_progress and time.monotonic() < deadline:
        time.sleep(0.02)

    assert tab._sync_in_progress is False
    assert any("sync failed" in m for m in logged)
    msgs: list[dict[str, Any]] = []
    while not msg_queue.empty():
        msgs.append(msg_queue.get_nowait())
    assert any(
        m["type"] == "site_limit_synced" and m.get("reading") is None for m in msgs
    )


def test_control_tab_execute_bot_start_snapshots_all_values_into_config_dict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_execute_bot_start`` must snapshot every worker value into a config
    dict on the main thread (regions, maps, color availability) so the worker
    never reads CTk widgets / ctk.*Var from the background thread."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab.auto_sync_var = _DummyVar(False)
    tab._manual_limit_override = False
    tab.pixel_limit_var = _DummyVar(100)
    tab.max_pixel_limit = 5000
    tab.message_queue = queue.Queue()

    red = {"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}
    tab.data_manager = types.SimpleNamespace(
        canvas_region=(100, 200, 400, 400),
        palette_region=(100, 700, 400, 60),
        pixel_map={(10, 10): {"preview_color": (36, 28, 237)}},
        color_position_map={(237, 28, 36): (110, 710)},
        canvas_scale=(1.0, 1.0),
        is_color_bought=lambda color: True,
    )

    captured: dict[str, Any] = {}

    class DummyBotWorker:
        def start_bot(
            self,
            message_queue: queue.Queue[dict[str, Any]],
            config: dict[str, Any],
        ) -> None:
            captured["config"] = config

    tab.bot_worker = DummyBotWorker()
    tab.main_window = types.SimpleNamespace(
        get_enabled_colors=lambda: [red],
        setup_tab=types.SimpleNamespace(
            tolerance_var=_DummyVar(1),
            delay_var=_DummyVar(15),
        ),
    )

    tab._execute_bot_start(dry_run=False)

    config = captured["config"]
    # All worker inputs must be present in the config dict (no CTk access in
    # the worker thread).
    assert config["pixel_limit"] == 100
    assert config["tolerance"] == 1
    assert config["delay"] == 15
    assert config["dry_run"] is False
    assert config["enabled_colors"] == [red]
    assert config["canvas_region"] == (100, 200, 400, 400)
    assert config["palette_region"] == (100, 700, 400, 60)
    assert config["pixel_map"] == {(10, 10): {"preview_color": (36, 28, 237)}}
    assert config["color_position_map"] == {(237, 28, 36): (110, 710)}
    assert config["color_bought"] == {"7": True}


def test_bot_worker_enqueues_finished_message_on_base_exception(
    tmp_path: Path,
) -> None:
    """The worker's ``finally`` must enqueue ``bot_worker_finished`` even when
    the run is killed by a non-Exception ``BaseException`` (e.g. a Tcl abort),
    so the UI can always reset instead of staying stuck on "Painting..."."""
    from core.bot_worker import BotWorker
    from core.data_manager import DataManager

    dm = DataManager(
        colors_file=str(Path(__file__).parent.parent / "colors.json"),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 200, 400, 400))
    dm.set_palette_region((100, 700, 400, 60))
    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={(10, 10): {"preview_color": (36, 28, 237), "pixel_color": (255, 255, 255)}},
        color_position_map={(237, 28, 36): (110, 710)},
    )

    class KeyboardInterruptMouse:
        def position(self) -> types.SimpleNamespace:
            return types.SimpleNamespace(x=0, y=0)

        def moveTo(self, x: int, y: int, **_kw: Any) -> None:
            return None

        def click(self, *_a: Any, **_kw: Any) -> None:
            raise KeyboardInterrupt("simulated Tcl abort during click")

    worker = BotWorker(
        dm, mouse_controller=KeyboardInterruptMouse(), palette_switch_delay=0.0
    )
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {
            "enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],
            "pixel_limit": 10,
            "tolerance": 1,
            "delay": 0,
        },
    )
    assert worker.thread is not None
    worker.thread.join(timeout=5.0)

    types_seen = []
    while not msg_queue.empty():
        types_seen.append(msg_queue.get_nowait()["type"])
    assert "bot_error" in types_seen
    assert "bot_worker_finished" in types_seen
    assert worker.is_running is False
