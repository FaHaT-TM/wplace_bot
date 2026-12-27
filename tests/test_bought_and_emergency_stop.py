"""Unit tests for bought premium color filtering, Emergency Stop, and thread-safe GUI logging."""

from __future__ import annotations

import importlib
import queue
import sys
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from core.data_manager import DataManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COLORS_JSON_PATH = PROJECT_ROOT / "colors.json"


# ---------------------------------------------------------------------------
# Helpers & Stubs
# ---------------------------------------------------------------------------


@dataclass
class StubWidget:
    """Minimal widget stub for headless UI state verification."""

    style: str = "TEntry"
    state: str = "normal"
    text: str = ""
    focused: bool = False
    scale_value: float = 1000.0
    command: Any = None

    def config(self, **kwargs: object) -> None:
        if "style" in kwargs:
            self.style = str(kwargs["style"])
        if "state" in kwargs:
            self.state = str(kwargs["state"])
        if "text" in kwargs:
            self.text = str(kwargs["text"])

    def configure(self, **kwargs: object) -> None:
        self.config(**kwargs)

    def set(self, value: float) -> None:
        self.scale_value = float(value)
        if self.command is not None:
            self.command(str(self.scale_value))

    def focus_set(self) -> None:
        self.focused = True


class StubBoolVar:
    """Minimal BooleanVar stub."""

    def __init__(self, value: bool) -> None:
        self._value = value

    def get(self) -> bool:
        return self._value

    def set(self, value: bool) -> None:
        self._value = bool(value)


class _FakeCTkWidget:
    """Minimal stand-in for any CustomTkinter widget in headless tests."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Record construction kwargs so tests can verify widget wiring
        # (e.g. CTkOptionMenu created with variable=...).
        self.kwargs = kwargs

    def pack(self, *args: Any, **kwargs: Any) -> None:
        pass

    def grid(self, *args: Any, **kwargs: Any) -> None:
        pass

    def config(self, *args: Any, **kwargs: Any) -> None:
        # Record configuration updates so tests can assert on them.
        self.kwargs.update(kwargs)

    def configure(self, *args: Any, **kwargs: Any) -> None:
        self.config(*args, **kwargs)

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


def _install_fake_tkinter(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[str, str]], type[Exception]]:
    """Register headless tkinter modules in sys.modules for GUI unit testing."""

    class FakeTclError(Exception):
        pass

    shown_errors: list[tuple[str, str]] = []

    fake_messagebox = types.ModuleType("tkinter.messagebox")
    fake_messagebox.showerror = lambda title, msg: shown_errors.append((title, msg))  # type: ignore[attr-defined]
    fake_messagebox.showwarning = lambda title, msg: None  # type: ignore[attr-defined]
    fake_messagebox.showinfo = lambda title, msg: None  # type: ignore[attr-defined]
    fake_messagebox.askyesno = lambda title, msg: False  # type: ignore[attr-defined]

    fake_ttk = types.ModuleType("tkinter.ttk")
    class _FakeVar:
        """Headless stand-in for tk.StringVar / tk.DoubleVar / tk.BooleanVar."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._value = kwargs.get("value", "")

        def get(self) -> Any:
            return self._value

        def set(self, value: Any) -> None:
            self._value = value

    fake_tk = types.ModuleType("tkinter")
    fake_tk.TclError = FakeTclError  # type: ignore[attr-defined]
    fake_tk.END = "end"  # type: ignore[attr-defined]
    fake_tk.StringVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.DoubleVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.BooleanVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.IntVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    fake_tk.messagebox = fake_messagebox  # type: ignore[attr-defined]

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
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", fake_messagebox)
    for mod_name in [
        "app",
        "gui.tabs.control_tab",
        "gui.tabs.setup_tab",
        "gui.tabs.colors_tab",
        "gui.tabs.preview_tab",
        "gui.tabs",
        "gui.region_selector",
        "gui",
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)

    return shown_errors, FakeTclError


# ---------------------------------------------------------------------------
# 1. Bought status filtering for premium colors
# ---------------------------------------------------------------------------


def test_data_manager_is_color_bought_and_paintable_colors(tmp_path: Path) -> None:
    """Default profile has 63 enabled colors, but only 31 free colors are paintable until bought."""
    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )

    black = next(c for c in dm.color_palette if c["id"] == 1)
    white = next(c for c in dm.color_palette if c["id"] == 64)
    medium_gray = next(c for c in dm.color_palette if c["id"] == 32)  # premium

    assert dm.is_color_bought(black) is True
    assert dm.is_color_bought(white) is True
    assert dm.is_color_bought(medium_gray) is False

    paintable = dm.get_paintable_colors()
    assert len(paintable) == 31
    assert all(not c.get("premium", False) for c in paintable)
    assert any(c["id"] == 64 for c in paintable)

    # Mark premium id=32 as bought -> becomes paintable (32 total)
    dm.set_color_setting(32, "bought", True)
    assert dm.is_color_bought(medium_gray) is True
    assert len(dm.get_paintable_colors()) == 32

    # Disable premium id=32 -> excluded again (31 total)
    dm.set_color_setting(32, "enabled", False)
    assert len(dm.get_paintable_colors()) == 31


def test_colors_tab_get_enabled_colors_excludes_unbought_premium(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ColorsTab.get_enabled_colors must filter out premium colors with bought=False."""
    _install_fake_tkinter(monkeypatch)
    colors_tab_mod = importlib.import_module("gui.tabs.colors_tab")
    ColorsTab = colors_tab_mod.ColorsTab

    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )

    tab = ColorsTab.__new__(ColorsTab)
    tab.data_manager = dm
    # Simulate "Enable All" in UI: every color_var is True, every premium bought_var is False
    tab.color_vars = {c["name"]: StubBoolVar(True) for c in dm.color_palette}
    tab.bought_vars = {
        c["name"]: StubBoolVar(False)
        for c in dm.color_palette
        if c.get("premium", False)
    }

    result = tab.get_enabled_colors()
    assert len(result) == 31
    assert all(not c.get("premium", False) for c in result)

    # Mark one premium color as bought in UI checkbox (even before debounced save!)
    tab.bought_vars["Medium Gray"].set(True)
    result_after_buy = tab.get_enabled_colors()
    assert len(result_after_buy) == 32
    assert any(c["name"] == "Medium Gray" for c in result_after_buy)


def test_bot_worker_skips_unbought_premium_colors_defense_in_depth(
    tmp_path: Path,
) -> None:
    """BotWorker must skip unbought premium colors even if passed in enabled_colors."""
    from core.bot_worker import BotWorker

    dm = DataManager(
        colors_file=str(COLORS_JSON_PATH),
        settings_file=str(tmp_path / "settings.json"),
    )
    dm.set_canvas_region((100, 200, 400, 400))
    dm.set_palette_region((100, 700, 400, 60))

    free_red = {"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}
    unbought_gray = {
        "id": 32,
        "name": "Medium Gray",
        "rgb": [170, 170, 170],
        "premium": True,
    }
    bought_olive = {"id": 41, "name": "Olive", "rgb": [90, 148, 74], "premium": True}
    dm.set_color_setting(41, "bought", True)  # 41 is bought, 32 is NOT bought

    dm.set_analysis_results(
        pixel_size=10,
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (255, 255, 255)},
            (20, 10): {
                "preview_color": (170, 170, 170),
                "pixel_color": (255, 255, 255),
            },
            (30, 10): {"preview_color": (74, 148, 90), "pixel_color": (255, 255, 255)},
        },
        color_position_map={
            (237, 28, 36): (110, 710),
            (170, 170, 170): (150, 710),  # Locked swatch on screen!
            (90, 148, 74): (190, 710),
        },
    )

    clicks: list[tuple[int, int]] = []
    pos = types.SimpleNamespace(x=0, y=0)

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            clicks.append((x, y))
            pos.x, pos.y = x, y

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    worker.start_bot(
        msg_queue,
        {"enabled_colors": [free_red, unbought_gray, bought_olive], "pixel_limit": 100, "tolerance": 1, "delay": 0},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)

    # Must NEVER click locked swatch (150, 710) or canvas spot (120, 210)!
    assert (150, 710) not in clicks
    assert (120, 210) not in clicks
    # Must click free Red (110, 710)->(110, 210) and bought Olive (190, 710)->(130, 210)
    assert clicks == [(110, 710), (110, 210), (190, 710), (130, 210)]


# ---------------------------------------------------------------------------
# 2. Emergency Stop (interruptible sleep, mouse movement during click, FailSafe)
# ---------------------------------------------------------------------------


def test_bot_worker_stop_bot_interrupts_long_delay_immediately() -> None:
    """stop_bot() must wake threading.Event.wait immediately instead of sleeping full delay."""
    from core.bot_worker import BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(0, 0, 500, 500),
        palette_region=(0, 600, 400, 50),
        color_position_map={(237, 28, 36): (20, 620)},
        pixel_map={
            (i * 5, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)}
            for i in range(10)
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)
    first_canvas_clicked = threading.Event()

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            pos.x, pos.y = x, y
            if y < 600:
                first_canvas_clicked.set()

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    start_time = time.monotonic()
    # 5000 ms delay per click! Without Event.wait, stopping would hang 5 full seconds.
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 5000},
    )
    assert first_canvas_clicked.wait(timeout=1.0)
    worker.stop_bot()

    assert worker.thread is not None
    worker.thread.join(timeout=1.0)
    elapsed = time.monotonic() - start_time

    assert not worker.thread.is_alive()
    assert elapsed < 0.8

    messages = []
    while not msg_queue.empty():
        messages.append(msg_queue.get_nowait())
    complete = next(m for m in messages if m["type"] == "bot_complete")
    assert complete["stopped_by_user"] is True
    assert complete["total_painted"] == 1


def test_bot_worker_detects_mouse_movement_even_during_click() -> None:
    """Moving mouse during click must not be masked by overwriting last_bot_mouse_pos."""
    from core.bot_worker import BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (20, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (30, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)
    clicks: list[tuple[int, int]] = []

    class UserJerksMouseDuringClick:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            clicks.append((x, y))
            if len(clicks) == 2:  # First canvas click -> user jerks mouse +80px away!
                pos.x, pos.y = x + 80, y + 80
            else:
                pos.x, pos.y = x, y

    worker = BotWorker(
        dm, mouse_controller=UserJerksMouseDuringClick(), palette_switch_delay=0.0
    )
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)

    # Stopped right after first canvas click (1 palette + 1 canvas = 2 clicks)
    assert len(clicks) == 2
    messages = []
    while not msg_queue.empty():
        messages.append(msg_queue.get_nowait())
    complete = next(m for m in messages if m["type"] == "bot_complete")
    assert complete["cancelled_by_mouse"] is True
    assert complete["total_painted"] == 1


def test_bot_worker_does_not_false_cancel_on_coordinate_space_offset() -> None:
    """Bot's own moveTo must never trigger a false "User mouse movement detected" cancel.

    A backend that reports ``position()`` in a different coordinate space than the
    ``moveTo`` target (multi-monitor offset, DPI rounding) used to compare the real
    position against the *intended* target and cancel. The fix records the real
    post-move position as the baseline, so the bot's own movement is never misread
    as a user move.
    """
    from core.bot_worker import MOUSE_CANCEL_THRESHOLD_PX, BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (20, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
            (30, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    clicks: list[tuple[int, int]] = []
    _last = [0, 0]
    # 15px offset — exceeds the 10px cancel threshold, mimicking a coordinate-space mismatch.
    offset = MOUSE_CANCEL_THRESHOLD_PX + 5

    class OffsetBackendMouse:
        """moveTo targets one space; position() reports another (offset by >threshold)."""

        def moveTo(self, x: int, y: int, **kwargs: Any) -> None:
            _last[0], _last[1] = x, y

        def position(self) -> types.SimpleNamespace:
            return types.SimpleNamespace(x=_last[0] + offset, y=_last[1] + offset)

        def click(self, x: int, y: int) -> None:
            clicks.append((x, y))

    worker = BotWorker(
        dm, mouse_controller=OffsetBackendMouse(), palette_switch_delay=0.0
    )
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)

    # No false cancel: the bot's own moveTo must not look like a user movement.
    assert worker.mouse_moved is False
    messages = []
    while not msg_queue.empty():
        messages.append(msg_queue.get_nowait())
    complete = next(m for m in messages if m["type"] == "bot_complete")
    assert complete["cancelled_by_mouse"] is False
    assert complete["total_painted"] == 3  # all pixels painted, no cancellation


def test_bot_complete_enqueued_before_site_counter_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bot_complete must be enqueued BEFORE the site-counter sync.

    A hung/failing post-painting site-counter sync (capture/OCR) must never block
    the UI from learning the run finished and re-enabling the Start button —
    otherwise painting completes but the app cannot be restarted.
    """
    from core.bot_worker import BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            pos.x, pos.y = x, y

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)

    # Simulate a hung/failing POST-painting site-counter sync (the pre-painting
    # "before_paint" sync returns None so painting can proceed).
    def _hanging_sync(phase: str, *args: Any, **kwargs: Any) -> None:
        if phase == "after_paint":
            raise RuntimeError("site counter sync hung")

    monkeypatch.setattr(worker, "_sync_site_counter", _hanging_sync)

    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0, "auto_sync_site_limit": True},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)

    message_types = []
    while not msg_queue.empty():
        message_types.append(msg_queue.get_nowait()["type"])
    # bot_complete must be delivered even though the sync raised/hung.
    assert "bot_complete" in message_types


def test_bot_worker_handles_failsafe_exception_as_emergency_stop() -> None:
    """PyAutoGUI FailSafeException must stop gracefully with cancelled_by_mouse=True."""
    from core.bot_worker import BotWorker

    class FailSafeException(Exception):
        pass

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)

    class FailSafeMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            raise FailSafeException("PyAutoGUI fail-safe triggered from mouse moving to a corner")

    worker = BotWorker(dm, mouse_controller=FailSafeMouse(), palette_switch_delay=0.0)
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)

    msg = msg_queue.get_nowait()
    assert msg["type"] == "bot_complete"
    assert msg["cancelled_by_mouse"] is True
    assert msg["total_painted"] == 0


# ---------------------------------------------------------------------------
# 3. ControlTab Stop button & Reanalyze error state recovery
# ---------------------------------------------------------------------------


def test_control_tab_stop_button_and_reanalyze_error_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ControlTab must block reanalyze without regions, recover on analysis error, and stop bot."""
    _shown_errors, _fake_tcl_error = _install_fake_tkinter(monkeypatch)
    control_tab_mod = importlib.import_module("gui.tabs.control_tab")
    ControlTab = control_tab_mod.ControlTab

    stop_calls = {"bot": 0, "analysis": 0}
    start_calls: list[dict[str, Any]] = []

    tab = ControlTab.__new__(ControlTab)
    tab.max_pixel_limit = 5000
    tab._syncing_pixel_limit = False
    tab._last_valid_pixel_limit = 1000
    tab._save_timer = None
    tab._pending_start_after_analysis = False
    tab.pixel_limit_var = types.SimpleNamespace(get=lambda: 1000, set=lambda v: None)
    tab.pixel_limit_entry = StubWidget()
    tab.pixel_limit_scale = StubWidget()
    tab.start_btn = StubWidget(state="normal")
    tab.stop_btn = StubWidget(state="disabled")
    tab.status_label = StubWidget(text="Ready")
    tab.reanalyze_var = StubBoolVar(True)

    analysis_ready = {"val": False}
    tab.data_manager = types.SimpleNamespace(
        has_analysis_data=lambda: analysis_ready["val"],
        has_regions=lambda: True,
        pixel_map=None,
        color_position_map=None,
        pixel_size=None,
    )
    tab.message_queue = queue.Queue()
    tab.bot_worker = types.SimpleNamespace(
        start_bot=lambda q, config: start_calls.append(config),
        stop_bot=lambda: stop_calls.__setitem__("bot", stop_calls["bot"] + 1),
        supersede=lambda: None,
    )
    tab.main_window = types.SimpleNamespace(
        is_running=False,
        analysis_worker=types.SimpleNamespace(
            stop_analysis=lambda: stop_calls.__setitem__(
                "analysis", stop_calls["analysis"] + 1
            )
        ),
        root=types.SimpleNamespace(
            after=lambda ms, fn: "t1",
            after_cancel=lambda tid: None,
        ),
        save_user_settings=lambda: None,
        get_enabled_colors=list,
        setup_tab=types.SimpleNamespace(
            _analyze_regions=lambda: None,
            tolerance_var=types.SimpleNamespace(get=lambda: 1),
            delay_var=types.SimpleNamespace(get=lambda: 15),
        ),
    )
    logged_messages: list[str] = []
    tab.log_message = lambda msg: logged_messages.append(msg)

    def _set_analysis(ready: bool) -> None:
        analysis_ready["val"] = ready
        if ready:
            tab.data_manager.pixel_map = {(0, 0): {"pixel_color": (255, 255, 255)}}
            tab.data_manager.color_position_map = {(255, 255, 255): (0, 0)}
            tab.data_manager.pixel_size = 10
        else:
            tab.data_manager.pixel_map = None
            tab.data_manager.color_position_map = None
            tab.data_manager.pixel_size = None

    # A) Analysis data missing -> Log instruction + status, is_running stays
    #    False, buttons not locked, no analysis triggered.
    tab._start_bot()
    assert any(
        "Please click 'Analyze Canvas & Palette' on the Setup tab first" in m
        for m in logged_messages
    )
    assert "Please click 'Analyze Canvas & Palette' on the Setup tab first" in tab.status_label.text
    assert tab.main_window.is_running is False
    assert tab.start_btn.state == "normal"
    assert tab.stop_btn.state == "disabled"

    # B) Analysis data ready -> Start paints directly (no reanalysis),
    #    locks buttons and enables stop_btn.
    _set_analysis(True)
    tab._start_bot()
    assert tab.main_window.is_running is True
    assert tab.start_btn.state == "disabled"
    assert tab.stop_btn.state == "normal"

    # C) Analysis error resets is_running & pending flags.
    tab.on_analysis_error("Capture failed")
    assert tab.main_window.is_running is False
    assert tab._pending_start_after_analysis is False
    assert tab.stop_btn.state == "disabled"
    assert tab.start_btn.state == "normal"

    # D) Manual analysis completion must NOT auto-start the bot again.
    tab.enable_start_button()
    assert len(start_calls) == 1

    # E) Clicking Stop during active run calls stop_bot() and stop_analysis()
    tab._start_bot()
    assert tab.stop_btn.state == "normal"
    tab._stop_bot()
    assert stop_calls["bot"] == 1
    assert stop_calls["analysis"] == 1
    assert tab._pending_start_after_analysis is False


# ---------------------------------------------------------------------------
# 4. Thread-safe GUI logging via message_queue
# ---------------------------------------------------------------------------


def test_gui_log_callback_enqueues_from_worker_thread_instead_of_direct_tk_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Logging from a worker thread must enqueue to message_queue and only touch UI in process_queue."""
    _install_fake_tkinter(monkeypatch)
    app_mod = importlib.import_module("app")
    PlaceBotGUI = app_mod.PlaceBotGUI

    ui_log_calls: list[tuple[str, str]] = []

    gui = PlaceBotGUI.__new__(PlaceBotGUI)
    gui.message_queue = queue.Queue()
    gui.root = types.SimpleNamespace(after=lambda ms, fn: None)
    gui.control_tab = types.SimpleNamespace(
        log_message=lambda msg: ui_log_calls.append(
            (threading.current_thread().name, msg)
        )
    )

    def worker_fn() -> None:
        gui._gui_log_callback("[INFO] background worker log")

    t = threading.Thread(target=worker_fn, name="WorkerThread-Test")
    t.start()
    t.join(timeout=2.0)

    # Worker thread must NOT have invoked control_tab.log_message directly!
    assert ui_log_calls == []
    assert not gui.message_queue.empty()

    # Main thread drains queue via process_queue() -> delivers log safely on MainThread
    gui.process_queue()
    assert len(ui_log_calls) == 1
    thread_name, delivered_msg = ui_log_calls[0]
    assert thread_name == threading.main_thread().name
    assert delivered_msg == "[INFO] background worker log"


# ---------------------------------------------------------------------------
# Stale worker-message filtering (generation tokens)
# ---------------------------------------------------------------------------


def _make_gui_for_stale_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, dict[str, list[Any]]]:
    """Build a minimal PlaceBotGUI with recording mocks for handler tests."""
    _install_fake_tkinter(monkeypatch)
    app_mod = importlib.import_module("app")
    PlaceBotGUI = app_mod.PlaceBotGUI

    calls: dict[str, list[Any]] = {
        "on_bot_complete": [],
        "on_bot_error": [],
        "update_progress": [],
        "apply_site_counter_reading": [],
        "enable_start_button": [],
        "on_analysis_complete": [],
        "on_analysis_error": [],
        "on_dry_run_complete": [],
        "log_message": [],
        "bot_complete": [],
        "bot_error": [],
        "analysis_complete": [],
        "analysis_error": [],
    }

    def _record(name: str):
        def _fn(*args: Any, **kwargs: Any) -> None:
            calls[name].append((args, kwargs))
        return _fn

    control_tab = types.SimpleNamespace(
        on_bot_complete=_record("on_bot_complete"),
        on_bot_error=_record("on_bot_error"),
        update_progress=_record("update_progress"),
        apply_site_counter_reading=_record("apply_site_counter_reading"),
        enable_start_button=_record("enable_start_button"),
        on_analysis_complete=_record("on_analysis_complete"),
        on_analysis_error=_record("on_analysis_error"),
        on_dry_run_complete=_record("on_dry_run_complete"),
        log_message=_record("log_message"),
    )
    setup_tab = types.SimpleNamespace(
        on_analysis_complete=_record("on_analysis_complete"),
        on_analysis_error=_record("on_analysis_error"),
    )
    preview_tab = types.SimpleNamespace(
        update_stats=_record("update_stats"),
        show_dry_run_report=_record("show_dry_run_report"),
    )
    logger = types.SimpleNamespace(
        bot_complete=_record("bot_complete"),
        bot_error=_record("bot_error"),
        analysis_complete=_record("analysis_complete"),
        analysis_error=_record("analysis_error"),
    )

    gui = PlaceBotGUI.__new__(PlaceBotGUI)
    gui.message_queue = queue.Queue()
    gui.root = types.SimpleNamespace(after=lambda ms, fn: None)
    gui.control_tab = control_tab
    gui.setup_tab = setup_tab
    gui.preview_tab = preview_tab
    gui.logger = logger
    gui.bot_worker = types.SimpleNamespace(_generation=7)
    gui.analysis_worker = types.SimpleNamespace(_generation=3)
    gui.is_running = True
    gui.update_status = lambda text, kind="info": None
    gui.show_preview_tab = lambda: None
    return gui, calls


def test_bot_worker_supersede_bumps_generation_and_signals_stop() -> None:
    """supersede() must bump the generation token and set the stop event."""
    from core.bot_worker import BotWorker
    from core.data_manager import DataManager

    dm = DataManager.__new__(DataManager)
    worker = BotWorker(dm)
    worker._generation = 5
    worker._stop_event.clear()
    worker.is_running = True

    worker.supersede()

    assert worker._generation == 6
    assert worker._stop_event.is_set()
    # A new start_bot will bump again; supersede must not clear is_running.
    assert worker.is_running is True


def test_stale_bot_complete_message_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bot_complete from a superseded run must not restore UI / clear state."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)
    gui.is_running = True

    # generation 6 != current 7 -> stale
    gui.message_queue.put(
        {
            "type": "bot_complete",
            "total_painted": 42,
            "limit_reached": False,
            "cancelled_by_mouse": False,
            "stopped_by_user": False,
            "generation": 6,
        }
    )
    gui.process_queue()

    assert calls["on_bot_complete"] == []
    assert calls["bot_complete"] == []
    assert gui.is_running is True  # not clobbered by stale completion


def test_current_bot_complete_message_is_processed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bot_complete matching the current generation must be handled."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)
    gui.is_running = True

    gui.message_queue.put(
        {
            "type": "bot_complete",
            "total_painted": 42,
            "limit_reached": True,
            "cancelled_by_mouse": False,
            "stopped_by_user": False,
            "generation": 7,
        }
    )
    gui.process_queue()

    assert len(calls["on_bot_complete"]) == 1
    assert len(calls["bot_complete"]) == 1


def test_stale_bot_error_message_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bot_error from a superseded run must not trigger on_bot_error."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)

    gui.message_queue.put(
        {"type": "bot_error", "error": "boom", "generation": 6}
    )
    gui.process_queue()

    assert calls["on_bot_error"] == []
    assert calls["bot_error"] == []


def test_stale_progress_message_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A progress message from a superseded run must not update the progress bar."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)

    gui.message_queue.put(
        {"type": "progress", "progress": 50.0, "status": "old", "generation": 6}
    )
    gui.process_queue()

    assert calls["update_progress"] == []


def test_stale_site_limit_synced_is_ignored_but_main_thread_sync_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot-worker site syncs carry a generation (stale ones ignored); main-thread
    syncs have no generation and are always processed."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)

    # Stale bot-worker sync (generation 6 != current 7) -> ignored
    gui.message_queue.put(
        {
            "type": "site_limit_synced",
            "reading": types.SimpleNamespace(
                available=10, maximum=5000, source_label="preset"
            ),
            "phase": "stopped",
            "generation": 6,
        }
    )
    # Main-thread sync (no generation) -> processed
    gui.message_queue.put(
        {
            "type": "site_limit_synced",
            "reading": types.SimpleNamespace(
                available=20, maximum=5000, source_label="preset"
            ),
            "phase": "manual",
        }
    )
    gui.process_queue()

    # Only the main-thread sync reaches apply_site_counter_reading
    assert len(calls["apply_site_counter_reading"]) == 1
    _args, kwargs = calls["apply_site_counter_reading"][0]
    assert kwargs.get("phase") == "manual"


def test_stale_analysis_complete_message_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale analysis_complete must not trigger enable_start_button."""
    gui, calls = _make_gui_for_stale_messages(monkeypatch)

    gui.message_queue.put(
        {
            "type": "analysis_complete",
            "pixel_size": 16,
            "pixel_count": 100,
            "colors_found": 63,
            "generation": 2,  # current analysis generation is 3
        }
    )
    gui.process_queue()

    assert calls["enable_start_button"] == []
    assert calls["on_analysis_complete"] == []
    assert calls["analysis_complete"] == []


def test_bot_worker_paints_with_manual_override_when_site_counter_reports_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual pixel limit must override a zero site-counter reading.

    A pre-painting ``before_paint`` sync that reads 0 available charges used to
    abort the run with ``bot_complete(total_painted=0, limit_reached=True)`` —
    painting never started, so a Stop pressed afterwards printed "Operation
    canceled by user before painting started." A user-set manual limit must
    let the run paint anyway (the counter reading may be stale or misread).
    """
    from core.bot_worker import BotWorker
    from core.site_counter import SiteCounterReading

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)
    clicks: list[tuple[int, int]] = []

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            pos.x, pos.y = x, y
            clicks.append((x, y))

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)

    zero_reading = SiteCounterReading(
        available=0,
        maximum=100,
        raw_text="0/100",
        source_label="manual",
        region=(0, 0, 1, 1),
    )

    def _zero_before_paint(phase: str, *args: Any, **kwargs: Any):
        if phase == "before_paint":
            return zero_reading
        return None

    monkeypatch.setattr(worker, "_sync_site_counter", _zero_before_paint)

    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], 
            "pixel_limit": 10,
            "tolerance": 1,
            "delay": 0,
            "auto_sync_site_limit": True,
            "manual_limit_override": True
        },
    )
    assert worker.thread is not None
    worker.thread.join(timeout=5.0)

    messages: list[dict[str, Any]] = []
    while not msg_queue.empty():
        messages.append(msg_queue.get_nowait())

    # Painting must actually happen: the manual limit is honored.
    assert clicks, "bot must paint at least one pixel when a manual limit is set"
    complete = next(m for m in messages if m["type"] == "bot_complete")
    assert complete["total_painted"] > 0
    assert complete["limit_reached"] is False


def test_bot_worker_refuses_paint_without_manual_override_on_zero_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a manual override, a zero site-counter reading must still abort.

    Preserves the guard that waits for charges when the user has not set a
    manual pixel limit — the abort path must not silently paint 0 pixels.
    """
    from core.bot_worker import BotWorker
    from core.site_counter import SiteCounterReading

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)
    clicks: list[tuple[int, int]] = []

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            pos.x, pos.y = x, y
            clicks.append((x, y))

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)

    zero_reading = SiteCounterReading(
        available=0,
        maximum=100,
        raw_text="0/100",
        source_label="manual",
        region=(0, 0, 1, 1),
    )

    def _zero_before_paint(phase: str, *args: Any, **kwargs: Any):
        if phase == "before_paint":
            return zero_reading
        return None

    monkeypatch.setattr(worker, "_sync_site_counter", _zero_before_paint)

    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0, "auto_sync_site_limit": True},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=5.0)

    messages: list[dict[str, Any]] = []
    while not msg_queue.empty():
        messages.append(msg_queue.get_nowait())

    assert clicks == [], "bot must not click when the site counter reports 0"
    complete = next(m for m in messages if m["type"] == "bot_complete")
    assert complete["total_painted"] == 0
    assert complete["limit_reached"] is True


def test_execute_bot_start_resets_pending_start_flags_after_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful bot start must clear pending-analysis flags immediately.

    If ``_pending_start_after_analysis`` survives a successful ``start_bot``, a
    later Stop (or emergency stop) on a run that errored before painting prints
    "Operation canceled by user before painting started." even though the bot
    thread had been dispatched. The flags must be cleared once start succeeds.
    """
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
        setattr(fake_ctk, _ctk_name, lambda *a, **kw: types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", fake_msgbox)
    monkeypatch.setitem(sys.modules, "customtkinter", fake_ctk)
    monkeypatch.delitem(sys.modules, "gui.tabs.control_tab", raising=False)

    import gui.tabs.control_tab as control_tab_mod

    ControlTab = control_tab_mod.ControlTab

    started_settings: list[dict[str, Any]] = []

    tab = ControlTab.__new__(ControlTab)
    tab.data_manager = types.SimpleNamespace()
    tab.max_pixel_limit = 5000
    tab._syncing_pixel_limit = False
    tab._last_valid_pixel_limit = 500
    tab._manual_limit_override = False
    tab.auto_sync_var = types.SimpleNamespace(get=lambda: False)
    tab._pending_start_after_analysis = True
    tab._pending_dry_run_after_analysis = True
    tab.pixel_limit_var = types.SimpleNamespace(get=lambda: 500)
    tab.pixel_limit_entry = types.SimpleNamespace(focus_set=lambda: None)
    tab.paint_mode_var = types.SimpleNamespace(get=lambda: "Balanced")
    tab.message_queue = queue.Queue()
    tab.bot_worker = types.SimpleNamespace(
        start_bot=lambda q, config: started_settings.append(config),
    )
    tab.main_window = types.SimpleNamespace(
        get_enabled_colors=lambda: [{"id": 7, "name": "Red", "rgb": [1, 2, 3]}],
        setup_tab=types.SimpleNamespace(
            tolerance_var=types.SimpleNamespace(get=lambda: 2),
            delay_var=types.SimpleNamespace(get=lambda: 15),
        ),
    )

    monkeypatch.setattr(tab, "_validate_pixel_limit_for_start", lambda: 500)

    tab._execute_bot_start(dry_run=False)

    assert started_settings, "bot start must have been dispatched"
    assert tab._pending_start_after_analysis is False
    assert tab._pending_dry_run_after_analysis is False


def test_bot_complete_enqueued_before_checkpoint_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``bot_complete`` must be enqueued BEFORE the checkpoint disk flush.

    A hung/failing ``save_progress_checkpoint`` fsync (AV scan, slow/synced
    volume) must never block the UI from learning the run finished and
    re-enabling the Start button — otherwise painting reaches the limit but
    ``bot_complete`` is never delivered, the Start button stays disabled, and
    the next run cannot start (the persisting cannot-relaunch issue).
    """
    from core.bot_worker import BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )
    pos = types.SimpleNamespace(x=0, y=0)

    class StubMouse:
        def position(self) -> types.SimpleNamespace:
            return pos

        def click(self, x: int, y: int) -> None:
            pos.x, pos.y = x, y

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)

    # Simulate a hung/failing checkpoint flush; completion must still be delivered.
    def _hanging_flush(status: str) -> None:
        raise OSError("disk hung / AV locked the progress file")

    monkeypatch.setattr(worker, "_flush_checkpoint", _hanging_flush)
    # The pre-painting "before_paint" sync returns None so painting can proceed.
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)

    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0, "auto_sync_site_limit": False},
    )
    assert worker.thread is not None
    worker.thread.join(timeout=3.0)

    message_types = []
    while not msg_queue.empty():
        message_types.append(msg_queue.get_nowait()["type"])
    # bot_complete must be delivered even though the checkpoint flush raised.
    assert "bot_complete" in message_types


def test_start_bot_does_not_call_mouse_position_on_main_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``start_bot`` must NOT block on ``mouse.position()`` (main-thread call).

    ``start_bot`` runs on the Tkinter main thread (via ``enable_start_button``
    -> ``_execute_bot_start``). The mouse-movement-cancel baseline
    (``position()``) is a blocking call and must be deferred to the worker
    thread, otherwise a blocked ``position()`` freezes the UI (no
    "Analysis completed successfully", no bot start).
    """
    from core.bot_worker import BotWorker

    dm = types.SimpleNamespace(
        canvas_region=(100, 100, 500, 500),
        palette_region=(100, 700, 400, 50),
        color_position_map={(237, 28, 36): (120, 720)},
        pixel_map={
            (10, 10): {"preview_color": (36, 28, 237), "pixel_color": (0, 0, 0)},
        },
    )

    class StubMouse:
        def position(self):
            raise RuntimeError("position() must not run on the main thread")

        def click(self, x: int, y: int) -> None:
            pass

    worker = BotWorker(dm, mouse_controller=StubMouse(), palette_switch_delay=0.0)

    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    # start_bot must return without raising even though position() would raise
    # if it were called on the main thread.
    worker.start_bot(
        msg_queue,
        {"enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}], "pixel_limit": 10, "tolerance": 1, "delay": 0, "auto_sync_site_limit": False},
    )
    # start_bot returned successfully — position() was deferred to the worker.
    assert worker.thread is not None
    worker.thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 6. Regression: paint-mode combobox binding + Start button not dead
# ---------------------------------------------------------------------------


def test_paint_mode_combo_is_bound_to_paint_mode_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CTkOptionMenu must be created with variable=paint_mode_var.

    Without a bound variable the option menu keeps its own internal
    StringVar and the user's selection never reaches paint_mode_var, so the
    selected painting mode is silently ignored. This guards against a
    regression of that wiring.
    """
    _shown_errors, _fake_tcl_error = _install_fake_tkinter(monkeypatch)
    control_tab_mod = importlib.import_module("gui.tabs.control_tab")
    ControlTab = control_tab_mod.ControlTab

    tab = ControlTab.__new__(ControlTab)
    tab.data_manager = types.SimpleNamespace(
        user_settings={"preferences": {"paint_mode": "balanced"}},
    )
    tab._save_timer = None
    tab.main_window = types.SimpleNamespace(
        root=types.SimpleNamespace(
            after=lambda ms, fn: "t1",
            after_cancel=lambda tid: None,
        ),
        save_user_settings=lambda: None,
    )
    tab._create_paint_mode_section(_FakeCTkWidget())

    # The combobox construction must pass the paint mode variable.
    combo_kwargs = tab.paint_mode_combo.kwargs
    assert combo_kwargs.get("variable") is tab.paint_mode_var

    # Simulate the option menu writing the user's selection back through the
    # bound variable, then verify the selection actually flows through.
    tab.paint_mode_var.set("Turbo")
    mode = tab._selected_paint_mode()
    assert mode.name == "Turbo"

    # The description label must reflect the newly selected mode.
    tab._on_paint_mode_change()
    assert "Maximum speed" in str(tab.paint_mode_desc_label.kwargs.get("text", ""))


def test_start_button_not_disabled_without_analysis_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start must stay enabled without analysis data so clicking it surfaces
    a messagebox instead of doing nothing.

    After an app restart the in-memory analysis data is gone and, if
    'Reanalyze before starting' is unchecked, the old logic disabled Start
    and pressing it produced no effect at all. The button must remain enabled
    so the click handler can show a clear error.
    """
    _shown_errors, _fake_tcl_error = _install_fake_tkinter(monkeypatch)
    control_tab_mod = importlib.import_module("gui.tabs.control_tab")
    ControlTab = control_tab_mod.ControlTab

    tab = ControlTab.__new__(ControlTab)
    tab.start_btn = StubWidget(state="normal")
    tab.dry_run_btn = StubWidget(state="normal")
    # No analysis data and reanalyze unchecked — the previously dead state.
    tab.data_manager = types.SimpleNamespace(
        has_analysis_data=lambda: False,
        has_regions=lambda: False,
    )
    tab.reanalyze_var = StubBoolVar(False)

    tab._update_start_button_state()

    # Both buttons must remain enabled (not disabled/dead).
    assert tab.start_btn.state == "normal"
    assert tab.dry_run_btn.state == "normal"
