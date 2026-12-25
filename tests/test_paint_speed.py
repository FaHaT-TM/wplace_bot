"""Unit tests for painting speed modes and per-mode click/movement tuning."""

from __future__ import annotations

import queue
import types
from pathlib import Path
from typing import Any

import pytest

from core.bot_worker import BotWorker
from core.data_manager import DataManager
from core.paint_speed import (
    DEFAULT_PAINT_MODE_ID,
    PAINTING_MODES,
    PaintingMode,
    apply_painting_mode,
    get_effective_click_delay_ms,
    list_painting_modes,
    mode_names,
    resolve_painting_mode,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COLORS_JSON_PATH = PROJECT_ROOT / "colors.json"


def test_list_painting_modes_order_and_names() -> None:
    """list_painting_modes must expose the canonical three modes in order."""
    modes = list_painting_modes()
    assert [mode.id for mode in modes] == ["turbo", "balanced", "precise"]
    assert mode_names() == ["Turbo", "Balanced", "Precise"]
    assert DEFAULT_PAINT_MODE_ID == "balanced"


def test_resolve_painting_mode_defaults_and_valid_ids() -> None:
    """resolve_painting_mode must map valid ids and fall back to balanced."""
    assert resolve_painting_mode(None).id == "balanced"
    assert resolve_painting_mode("").id == "balanced"
    assert resolve_painting_mode("unknown-mode").id == "balanced"
    assert resolve_painting_mode(None).id == "balanced"
    assert resolve_painting_mode("  Turbo ").id == "turbo"
    assert resolve_painting_mode("PRECISE").id == "precise"
    assert isinstance(resolve_painting_mode("turbo"), PaintingMode)


def test_get_effective_click_delay_ms_policies() -> None:
    """Turbo is fixed at 0, balanced uses the configured delay, precise floors at 30."""
    turbo = resolve_painting_mode("turbo")
    balanced = resolve_painting_mode("balanced")
    precise = resolve_painting_mode("precise")

    assert get_effective_click_delay_ms(turbo, 15) == 0
    assert get_effective_click_delay_ms(turbo, 100) == 0
    assert get_effective_click_delay_ms(balanced, 15) == 15
    assert get_effective_click_delay_ms(balanced, 50) == 50
    assert get_effective_click_delay_ms(precise, 5) == 30
    assert get_effective_click_delay_ms(precise, 30) == 30
    assert get_effective_click_delay_ms(precise, 100) == 100


def test_apply_painting_mode_sets_pause_zero() -> None:
    """apply_painting_mode must zero the PAUSE global on PyAutoGUI-like backends."""

    class FakePyAutoGUI:
        PAUSE = 0.1

    backend = FakePyAutoGUI()
    apply_painting_mode(backend, resolve_painting_mode("turbo"))
    assert backend.PAUSE == 0.0

    # Backends without PAUSE are left untouched (no error).
    class NoPauseBackend:
        pass

    apply_painting_mode(NoPauseBackend(), resolve_painting_mode("balanced"))


def test_paint_mode_flows_through_bot_worker_live_painting(tmp_path: Path) -> None:
    """BotWorker must apply the selected mode's move duration and click delay live."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 100, 200, 200))
    dm.set_palette_region((100, 350, 200, 50))
    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (20, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (30, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
        color_position_map={(237, 28, 36): (120, 370)},
    )

    class TrackingMouse:
        def __init__(self) -> None:
            self.pos = types.SimpleNamespace(x=0, y=0)
            self.move_calls: list[dict[str, Any]] = []
            self.click_calls: list[dict[str, Any]] = []

        def position(self) -> Any:
            return self.pos

        def moveTo(self, x: int, y: int, duration: float = 0.0, _pause: bool = True) -> None:
            self.move_calls.append({"x": x, "y": y, "duration": duration, "_pause": _pause})
            self.pos = types.SimpleNamespace(x=x, y=y)

        def click(self, x: int | None = None, y: int | None = None, _pause: bool = True) -> None:
            self.click_calls.append({"x": x, "y": y, "_pause": _pause})

    mouse = TrackingMouse()
    worker = BotWorker(dm, mouse_controller=mouse, palette_switch_delay=0.0)
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    worker.start_bot(
        msg_queue,
        [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],
        {
            "pixel_limit": 10,
            "tolerance": 1,
            "delay": 5,
            "dry_run": False,
            "paint_mode": "precise",
        },
    )
    assert worker.thread is not None
    worker.thread.join(timeout=5.0)

    # Precise mode: 0.08s movement duration, and _pause=False everywhere.
    assert all(call["_pause"] is False for call in mouse.move_calls)
    assert all(call["duration"] == pytest.approx(0.08) for call in mouse.move_calls)
    assert all(call["_pause"] is False for call in mouse.click_calls)
    assert len(mouse.click_calls) >= 1
    # 4 clicks total: 1 palette swatch + 3 pixels
    assert len(mouse.click_calls) == 4
    assert dm.painted_positions == {(10, 10), (20, 10), (30, 10)}

    msgs: list[dict[str, Any]] = []
    while not msg_queue.empty():
        msgs.append(msg_queue.get_nowait())
    complete = [m for m in msgs if m["type"] == "bot_complete"]
    assert len(complete) == 1
    assert complete[0]["total_painted"] == 3


def test_paint_mode_falls_back_to_default_when_missing(tmp_path: Path) -> None:
    """BotWorker must fall back to balanced when no paint_mode is passed."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 100, 200, 200))
    dm.set_palette_region((100, 350, 200, 50))
    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
        color_position_map={(237, 28, 36): (120, 370)},
    )

    class FakeMouse:
        def __init__(self) -> None:
            self.pos = types.SimpleNamespace(x=0, y=0)

        def position(self) -> Any:
            return self.pos

        def moveTo(self, x: int, y: int, duration: float = 0.0, _pause: bool = True) -> None:
            self.pos = types.SimpleNamespace(x=x, y=y)

        def click(self, x: int | None = None, y: int | None = None, _pause: bool = True) -> None:
            pass

    mouse = FakeMouse()
    worker = BotWorker(dm, mouse_controller=mouse, palette_switch_delay=0.0)
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],
        {"pixel_limit": 10, "tolerance": 1, "delay": 0, "dry_run": False},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=5.0)
    assert worker._paint_mode.id == "balanced"
    assert worker._move_duration_s == 0.0


def test_mode_persisted_as_default_preference(tmp_path: Path) -> None:
    """DataManager defaults must include the paint_mode preference."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    assert dm.user_settings["preferences"]["paint_mode"] == "balanced"
    dm.update_preference("paint_mode", "turbo")
    assert dm.get_preference("paint_mode") == "turbo"
    assert PAINTING_MODES["turbo"].name == "Turbo"
