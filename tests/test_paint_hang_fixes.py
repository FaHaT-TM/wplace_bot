"""Regression tests for the v1.0.26 hang-after-~1000-pixels and progress-bar fixes.

Covers the four root causes:
1. GDI/resource leak from per-call screen capture -> persistent ``mss`` instance.
2. UI main-thread overload from per-pixel ``after(0)`` progress -> thread-safe
   worker state + main-thread poll.
3. CTkProgressBar never filling -> determinate mode + poll-driven ``.set()``.
4. Instant Stop/ESC -> ``stop_event`` checked before every action and
   ``stop_event.wait()`` instead of ``time.sleep``.
"""

from __future__ import annotations

import importlib
import queue
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from core.bot_worker import (
    AUTO_SYNC_MIN_INTERVAL_S,
    PER_PIXEL_LOG_INTERVAL,
    BotWorker,
)
from core.data_manager import DataManager
from core.paint_planner import ColorPlanEntry
from core.screen_capture import (
    PyAutoGUIScreenCapturer,
    close_mss_sct,
    get_mss_sct,
)

COLORS_JSON_PATH = str(Path(__file__).resolve().parent.parent / "colors.json")


class _FakeMouse:
    """Records clicks; reports a stable cursor so move-to-cancel never fires."""

    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []
        self._pos = types.SimpleNamespace(x=100, y=100)

    def position(self) -> types.SimpleNamespace:
        return self._pos

    def moveTo(self, x: int, y: int, **_kw: Any) -> None:
        self._pos = types.SimpleNamespace(x=x, y=y)

    def click(self, *_a: Any, **_kw: Any) -> None:
        self.clicks.append((self._pos.x, self._pos.y))


def _make_worker(mouse: _FakeMouse | None = None) -> BotWorker:
    dm = DataManager(colors_file=COLORS_JSON_PATH, settings_file="/tmp/_test_settings.json")
    return BotWorker(dm, mouse_controller=mouse or _FakeMouse(), palette_switch_delay=0.0)


def _make_entry(target_count: int) -> ColorPlanEntry:
    targets = tuple(
        ((i, i), (200 + i, 300 + i)) for i in range(target_count)
    )
    return ColorPlanEntry(
        color_id=7,
        color_name="Red",
        rgb=(237, 28, 36),
        premium=False,
        swatch_point=(110, 710),
        matched_count=target_count,
        planned_count=target_count,
        deferred_by_limit_count=0,
        targets=targets,
        deferred_positions=(),
        estimated_seconds=0.0,
    )


# ---------------------------------------------------------------------------
# Fix 1: persistent mss capture instance (GDI leak)
# ---------------------------------------------------------------------------


def test_get_mss_sct_returns_persistent_singleton() -> None:
    """``get_mss_sct`` must return the SAME instance across calls (one creation)."""
    close_mss_sct()
    first = get_mss_sct()
    second = get_mss_sct()
    # Either mss is unavailable (None) or the same instance is reused.
    assert first is second
    close_mss_sct()


def test_screenshot_capturer_has_close_method() -> None:
    """The capturer exposes ``close()`` to release the persistent mss instance."""
    capturer = PyAutoGUIScreenCapturer()
    assert callable(getattr(capturer, "close", None))


# ---------------------------------------------------------------------------
# Fix 2: thread-safe worker state + throttled progress (no per-pixel spam)
# ---------------------------------------------------------------------------


def test_paint_planned_entry_updates_thread_safe_state() -> None:
    """``_paint_planned_entry`` writes ``painted_count`` and ``total_to_paint``."""
    worker = _make_worker()
    worker.is_running = True
    worker.total_to_paint = 5
    worker.painted_count = 0
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    painted = worker._paint_planned_entry(
        entry=_make_entry(5),
        total_pixels_painted=0,
        pixel_limit=5,
        delay_ms=0,
        message_queue=msg_queue,
        generation=1,
    )

    assert painted == 5
    assert worker.painted_count == 5
    assert worker.total_to_paint == 5
    assert worker.current_color_name == "Red"


def test_paint_planned_entry_throttles_progress_messages() -> None:
    """Progress messages are throttled to every PER_PIXEL_LOG_INTERVAL pixels,
    not enqueued once per pixel (which previously spammed the UI main thread)."""
    worker = _make_worker()
    worker.is_running = True
    worker.total_to_paint = PER_PIXEL_LOG_INTERVAL * 3
    worker.painted_count = 0
    msg_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    n = PER_PIXEL_LOG_INTERVAL * 3
    worker._paint_planned_entry(
        entry=_make_entry(n),
        total_pixels_painted=0,
        pixel_limit=n,
        delay_ms=0,
        message_queue=msg_queue,
        generation=1,
    )

    progress_msgs = [
        m for m in _drain(msg_queue) if m["type"] == "progress"
    ]
    # Initial message + one per PER_PIXEL_LOG_INTERVAL block (not one per pixel).
    assert len(progress_msgs) <= (n // PER_PIXEL_LOG_INTERVAL) + 1
    assert len(progress_msgs) < n  # strictly fewer than per-pixel


def test_auto_sync_interval_constant_is_bounded() -> None:
    """Auto-sync during painting is throttled to <=1 capture per ~2-3 s."""
    assert 2.0 <= AUTO_SYNC_MIN_INTERVAL_S <= 3.0


# ---------------------------------------------------------------------------
# Fix 4: instant Stop/ESC via stop_event
# ---------------------------------------------------------------------------


def test_stop_event_interrupts_sleep() -> None:
    """``_sleep_interruptibly`` returns True immediately once stop is requested."""
    worker = _make_worker()
    worker.is_running = True
    worker._stop_event.clear()
    assert worker._sleep_interruptibly(5.0) is False
    worker.stop_bot()
    # After stop, the wait must return True immediately (no full timeout).
    assert worker._sleep_interruptibly(5.0) is True
    assert worker._should_stop() is True


def test_paint_planned_entry_stops_when_stop_event_set() -> None:
    """Setting the stop event mid-entry halts the loop before the next action."""
    mouse = _FakeMouse()
    worker = _make_worker(mouse)
    worker.is_running = True
    worker.total_to_paint = 100
    worker.painted_count = 0

    # Set the stop event before painting so the very first per-pixel check
    # (and the palette-switch sleep) aborts the run.
    worker.stop_bot()

    painted = worker._paint_planned_entry(
        entry=_make_entry(100),
        total_pixels_painted=0,
        pixel_limit=100,
        delay_ms=0,
        message_queue=queue.Queue(),
        generation=1,
    )
    # The palette-switch sleep returns immediately on stop; no canvas clicks.
    assert painted == 0
    assert worker.painted_count == 0


def test_stop_bot_sets_event_and_flag() -> None:
    worker = _make_worker()
    worker.is_running = True
    worker._stop_event.clear()
    worker.stop_bot()
    assert worker._stop_event.is_set() is True
    assert worker.is_running is False
    assert worker.stopped_by_user is True


# ---------------------------------------------------------------------------
# Fix 3: UI poll drives a determinate progress bar
# ---------------------------------------------------------------------------


class _FakeProgressBar:
    def __init__(self) -> None:
        self.mode: str | None = None
        self.values: list[float] = []
        self.stopped = False

    def configure(self, **kw: Any) -> None:
        if "mode" in kw:
            self.mode = kw["mode"]

    def set(self, value: float) -> None:
        self.values.append(value)

    def stop(self) -> None:
        self.stopped = True


class _FakeStatusLabel:
    def __init__(self) -> None:
        self.text: str | None = None

    def configure(self, **kw: Any) -> None:
        if "text" in kw:
            self.text = kw["text"]

    def cget(self, _key: str) -> str | None:
        return self.text


class _Root:
    def after(self, _ms: int, _cb: Any) -> int:
        return 1

    def after_cancel(self, _id: int) -> None:
        return None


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


def _install_fake_tkinter(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Register headless tkinter/customtkinter modules for GUI unit testing."""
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
    return fake_tk


def _make_control_tab(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build a ControlTab with fake progress widgets and a fake worker/root."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = object.__new__(control_mod.ControlTab)  # type: ignore[misc]
    tab.progress_bar = _FakeProgressBar()
    tab.progress_var = types.SimpleNamespace(set=lambda v: None)
    tab.status_label = _FakeStatusLabel()
    tab._ui_poll_id = None
    tab._ui_poll_running = False

    class _Worker:
        painted_count = 40
        total_to_paint = 100
        current_color_name = "Red"
        _generation = 0

        def reset_stop_state(self) -> None:
            pass

        def supersede(self) -> None:
            self._generation = 1

    tab.bot_worker = _Worker()
    tab.main_window = types.SimpleNamespace(
        is_running=True, root=_Root(), bot_worker=_Worker()
    )
    # data_manager stub for refresh_session_status (called by finish handlers).
    tab.data_manager = types.SimpleNamespace(
        has_resumable_progress=lambda: False,
        get_progress_summary=lambda: {"painted": 0, "total_grid": 0},
    )
    # Button stubs (configure is a no-op) for _update_start_button_state etc.
    for _btn_name in ("start_btn", "dry_run_btn", "stop_btn", "resume_btn", "reset_progress_btn"):
        setattr(
            tab,
            _btn_name,
            types.SimpleNamespace(configure=lambda **_kw: None, state="normal"),
        )
    tab.session_info_label = types.SimpleNamespace(configure=lambda **_kw: None)
    return tab


def test_poll_ui_state_sets_determinate_progress_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_poll_ui_state`` sets a 0..1 fraction in determinate mode and a status text."""
    tab = _make_control_tab(monkeypatch)
    tab._poll_ui_state()

    assert tab.progress_bar.mode == "determinate"
    assert tab.progress_bar.values, "progress bar was not set"
    fraction = tab.progress_bar.values[-1]
    assert 0.0 <= fraction <= 1.0
    assert fraction == pytest.approx(0.4, abs=0.01)
    assert tab.status_label.text is not None
    assert "Session progress: 40 / 100 pixels (40%)" in tab.status_label.text


def test_poll_ui_state_clamps_fraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """painted > total clamps to 1.0; painted 0 clamps to 0.0."""
    tab = _make_control_tab(monkeypatch)
    tab.bot_worker.painted_count = 150
    tab.bot_worker.total_to_paint = 100
    tab._poll_ui_state()
    assert tab.progress_bar.values[-1] == pytest.approx(1.0)

    tab.bot_worker.painted_count = 0
    tab._poll_ui_state()
    assert tab.progress_bar.values[-1] == pytest.approx(0.0)


def test_poll_ui_state_skips_when_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = _make_control_tab(monkeypatch)
    tab.main_window.is_running = False
    tab._poll_ui_state()
    # No progress set when the run is not active.
    assert tab.progress_bar.values == []


def test_start_ui_poll_resets_to_zero_and_schedules(monkeypatch: pytest.MonkeyPatch) -> None:
    tab = _make_control_tab(monkeypatch)
    tab._start_ui_poll()
    # start resets the bar to 0 and schedules a poll.
    assert tab.progress_bar.values[-1] == 0.0
    assert tab._ui_poll_id is not None
    tab._stop_ui_poll()
    assert tab._ui_poll_id is None


def test_stop_bot_sets_stopping_status_and_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_stop_bot`` sets the worker stop event and shows 'Stopped' immediately.

    The status must NOT stay on "Stopping..." (it would get stuck forever if
    the worker's completion message is dropped as stale). It is set to
    "Stopped" right away; the worker's finished handler may refine it.
    """
    tab = _make_control_tab(monkeypatch)

    class _BotWorker:
        _generation = 0

        def supersede(self) -> None:
            self._generation = 1

        def stop_bot(self) -> None:
            self._stop_event_set = True

    bot_worker = _BotWorker()
    tab.bot_worker = bot_worker
    tab.main_window = types.SimpleNamespace(
        is_running=True,
        root=_Root(),
        bot_worker=bot_worker,
        analysis_worker=None,
    )
    tab.start_btn = types.SimpleNamespace(configure=lambda **_kw: None)
    tab.resume_btn = types.SimpleNamespace(configure=lambda **_kw: None)
    tab.reset_progress_btn = types.SimpleNamespace(configure=lambda **_kw: None)
    tab.dry_run_btn = types.SimpleNamespace(configure=lambda **_kw: None)
    tab.stop_btn = types.SimpleNamespace(configure=lambda **_kw: None)
    # auto_sync_enabled property reads auto_sync_var (None -> False); leave unset.

    def _refresh() -> None:
        return None

    tab.refresh_session_status = _refresh
    tab._update_start_button_state = _refresh
    tab.log_message = lambda _m: None
    tab.request_site_limit_sync = lambda **_kw: None

    tab._stop_bot()

    assert getattr(bot_worker, "_stop_event_set", False) is True
    # Status is set to "Stopped" immediately (not left stuck on "Stopping...").
    assert tab.status_label.text == "Stopped"


# ---------------------------------------------------------------------------
# Fix (v1.0.27): state reset on new start + Stopping... completion
# ---------------------------------------------------------------------------


def test_reset_stop_state_clears_all_flags() -> None:
    """``reset_stop_state`` clears stop_event, mouse_moved, stopped_by_user, baseline."""
    worker = _make_worker()
    worker._stop_event.set()
    worker.mouse_moved = True
    worker.stopped_by_user = True
    worker.last_bot_mouse_pos = types.SimpleNamespace(x=1, y=2)
    worker.is_running = True

    worker.reset_stop_state()

    assert worker._stop_event.is_set() is False
    assert worker.mouse_moved is False
    assert worker.stopped_by_user is False
    assert worker.last_bot_mouse_pos is None


def test_start_bot_after_stop_clears_flags() -> None:
    """A new ``start_bot`` after an emergency stop must not inherit stale flags."""
    worker = _make_worker()
    worker.stop_bot()
    assert worker._stop_event.is_set() is True
    assert worker.mouse_moved is False

    worker.start_bot(
        queue.Queue(),
        {
            "enabled_colors": [{"id": 7, "name": "Red", "rgb": [237, 28, 36], "premium": False}],
            "pixel_limit": 1,
            "tolerance": 1,
            "delay": 0,
        },
    )
    # start_bot clears the stop flags synchronously before spawning the thread.
    assert worker._stop_event.is_set() is False
    assert worker.mouse_moved is False
    assert worker.is_running is True
    # Stop the worker immediately so the spawned thread does no real work
    # (keeps the test deterministic in headless environments).
    worker.stop_bot()
    if worker.thread is not None:
        worker.thread.join(timeout=5.0)


def test_bot_worker_finally_resets_all_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's ``finally`` must reset every run flag and clear stop_event."""
    worker = _make_worker()
    # Simulate a run that was active and cancelled (stale flags set).
    worker.is_running = True
    worker.stopped_by_user = True
    worker.mouse_moved = True
    worker._stop_event.set()
    worker._generation = 1

    q: queue.Queue[dict[str, Any]] = queue.Queue()

    # Neutralise the heavy setup steps so the worker reaches the finally
    # quickly without real screen capture / mouse backend work.
    monkeypatch.setattr(worker, "_apply_paint_mode_to_backend", lambda: None)
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_flush_checkpoint", lambda *a, **kw: None)

    import core.bot_worker as bot_worker_mod

    plan = types.SimpleNamespace(
        pixel_limit=0,
        total_planned_pixels=0,
        color_entries=(),
        skipped_unbought_colors=(),
        click_delay_ms=0,
    )
    monkeypatch.setattr(bot_worker_mod, "build_paint_plan", lambda **kw: plan)

    worker._bot_worker(
        q,
        {
            "enabled_colors": [],
            "pixel_limit": 0,
            "tolerance": 0,
            "delay": 0,
            "dry_run": False,
            "paint_mode": "Balanced",
        },
        generation=1,
    )

    # The finally must have reset every flag and cleared stop_event.
    assert worker.is_running is False
    assert worker.stopped_by_user is False
    assert worker.mouse_moved is False
    assert worker._stop_event.is_set() is False

    # The safety-net message must carry the completion outcome.
    msgs = _drain(q)
    finished = [m for m in msgs if m.get("type") == "bot_worker_finished"]
    assert finished, "bot_worker_finished must be enqueued"
    assert finished[0]["generation"] == 1


def test_launch_run_resets_stop_state_before_supersede(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_launch_run`` must call ``reset_stop_state`` before ``supersede``."""
    tab = _make_control_tab(monkeypatch)

    calls: list[str] = []

    class _RecordingWorker:
        _generation = 0

        def reset_stop_state(self) -> None:
            calls.append("reset")

        def supersede(self) -> None:
            calls.append("supersede")
            self._generation = 1

        def start_bot(self, *_a: Any, **_kw: Any) -> None:
            calls.append("start")

    tab.bot_worker = _RecordingWorker()
    tab.main_window = types.SimpleNamespace(
        is_running=True,
        root=_Root(),
        bot_worker=_RecordingWorker(),
        analysis_worker=None,
        save_user_settings=lambda: None,
    )
    tab.reanalyze_var = types.SimpleNamespace(get=lambda: False)
    tab.data_manager = types.SimpleNamespace(
        has_analysis_data=lambda: True,
        has_regions=lambda: True,
        pixel_map={(0, 0): {"pixel_color": (255, 255, 255)}},
        color_position_map={(255, 255, 255): (0, 0)},
        pixel_size=10,
    )
    tab._validate_pixel_limit_for_start = lambda: 100
    tab._prepare_bot_start = lambda *, dry_run: None
    tab._execute_bot_start = lambda *, dry_run: None
    tab.log_message = lambda _m: None

    tab._launch_run(dry_run=False, force_no_reanalyze=True)

    assert calls and calls[0] == "reset", f"reset_stop_state must run first: {calls}"
    assert "supersede" in calls


def test_on_bot_worker_finished_resets_stuck_stopping_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's ``finally`` safety net must clear a stuck "Stopping..." status."""
    tab = _make_control_tab(monkeypatch)
    # Simulate the stuck status left by an emergency stop whose bot_complete
    # was dropped as stale. is_running is False (Stop already reset it), so
    # the finished handler proceeds to reset the status.
    tab.status_label.configure(text="Stopping...")
    tab.main_window.is_running = False

    tab.on_bot_worker_finished(generation=None)

    assert tab.status_label.text == "Stopped"


def test_on_bot_worker_finished_preserves_specific_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A specific completion status must NOT be clobbered by the safety net."""
    tab = _make_control_tab(monkeypatch)
    tab.status_label.configure(text="Stopped by user (42 pixels)")
    tab.main_window.is_running = False

    tab.on_bot_worker_finished(generation=None)

    assert tab.status_label.text == "Stopped by user (42 pixels)"


def test_on_bot_worker_finished_sets_completed_when_still_painting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If on_bot_complete was lost, the safety net sets 'Completed'."""
    tab = _make_control_tab(monkeypatch)
    tab.status_label.configure(text="Painting (Balanced mode)...")
    tab.main_window.is_running = True

    tab.on_bot_worker_finished(generation=0)

    assert tab.status_label.text == "Completed"
    assert tab.main_window.is_running is False


def test_on_bot_worker_finished_sets_stopped_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the run was cancelled (mouse/ESC), the safety net sets 'Stopped'."""
    tab = _make_control_tab(monkeypatch)
    tab.status_label.configure(text="Painting (Balanced mode)...")
    tab.main_window.is_running = True

    tab.on_bot_worker_finished(
        generation=0, cancelled_by_mouse=True, stopped_by_user=False
    )

    assert tab.status_label.text == "Stopped"
    assert tab.main_window.is_running is False


def test_launch_run_resets_is_running_when_thread_not_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the previous paint thread finished but is_running is stuck True,
    _launch_run must clear it so the new start is not blocked."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)
    tab.main_window.is_running = True

    # The previous thread is dead (finished) but the flag was not reset.
    class _DeadThread:
        def is_alive(self) -> bool:
            return False

    tab.bot_worker.thread = _DeadThread()

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    # The flag was cleared before starting the new run.
    assert tab._launch_calls["executed"] == ["start"]


def test_check_mouse_movement_does_not_cancel_when_superseded() -> None:
    """A superseded worker must not set cancel flags for the new run."""
    mouse = _FakeMouse()
    worker = _make_worker(mouse)
    # This thread is superseded: its TLS generation differs from the active one.
    worker._tls.generation = 1
    worker._generation = 2
    worker.last_bot_mouse_pos = types.SimpleNamespace(x=100, y=100)
    # Mouse far from the baseline.
    mouse._pos = types.SimpleNamespace(x=999, y=999)

    moved = worker._check_mouse_movement()

    assert moved is True
    # ...but the cancel flags must NOT be set (superseded run).
    assert worker.mouse_moved is False
    assert worker._stop_event.is_set() is False


def test_mouse_cancel_threshold_is_at_least_15() -> None:
    """The mouse-cancel threshold must be >= 15 px to avoid false cancels."""
    from core.bot_worker import MOUSE_CANCEL_THRESHOLD_PX

    assert MOUSE_CANCEL_THRESHOLD_PX >= 15


# ---------------------------------------------------------------------------
# Start pipeline: region validation, auto-analysis, direct paint
# ---------------------------------------------------------------------------


def _make_dm(has_regions: bool, has_analysis: bool) -> types.SimpleNamespace:
    dm = types.SimpleNamespace(
        has_regions=lambda: has_regions,
        has_analysis_data=lambda: has_analysis,
    )
    if has_analysis:
        dm.pixel_map = {(0, 0): {"pixel_color": (255, 255, 255)}}
        dm.color_position_map = {(255, 255, 255): (0, 0)}
        dm.pixel_size = 10
    else:
        dm.pixel_map = None
        dm.color_position_map = None
        dm.pixel_size = None
    return dm


def _make_launch_tab(
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_analysis: bool,
) -> Any:
    """Build a ControlTab wired for _launch_run testing with recorded calls."""
    tab = _make_control_tab(monkeypatch)
    logged: list[str] = []
    executed: list[str] = []

    tab.data_manager = _make_dm(has_regions=True, has_analysis=has_analysis)
    tab.log_message = lambda msg: logged.append(msg)
    tab._validate_pixel_limit_for_start = lambda: 100
    tab._prepare_bot_start = lambda *, dry_run: setattr(
        tab.main_window, "is_running", True
    )
    tab._execute_bot_start = lambda *, dry_run: executed.append("start")

    tab.main_window = types.SimpleNamespace(
        is_running=False,
        root=_Root(),
        analysis_worker=None,
        save_user_settings=lambda: None,
        get_enabled_colors=list,
    )
    tab._launch_calls = {"logged": logged, "executed": executed}
    return tab


def test_launch_run_aborts_when_no_analysis_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing analysis data -> Log + status instruction, no start, no hang."""
    tab = _make_launch_tab(monkeypatch, has_analysis=False)

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    calls = tab._launch_calls
    assert any(
        "Please click 'Analyze Canvas & Palette' on the Setup tab first" in m
        for m in calls["logged"]
    )
    assert "Please click 'Analyze Canvas & Palette' on the Setup tab first" in tab.status_label.text
    assert calls["executed"] == []
    assert tab.main_window.is_running is False


def test_launch_run_does_not_call_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_launch_run must never trigger analysis (no deadlock with the UI)."""
    tab = _make_launch_tab(monkeypatch, has_analysis=False)

    # If _launch_run tried to start analysis, it would touch setup_tab.
    tab.main_window.setup_tab = types.SimpleNamespace(
        _analyze_regions=lambda: pytest.fail("analysis must not be triggered")
    )
    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    # Reached the abort path without invoking analysis.
    assert "Please click 'Analyze Canvas & Palette'" in tab.status_label.text


def test_launch_run_paints_directly_when_analysis_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Analysis data ready -> paint directly, no analysis call."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    calls = tab._launch_calls
    assert calls["executed"] == ["start"]
    assert tab._pending_start_after_analysis is False


def test_launch_run_force_clears_stop_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the very start, _launch_run force-clears stale stop flags."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)

    cleared: list[str] = []

    class _ResetWorker:
        _generation = 0

        def reset_stop_state(self) -> None:
            cleared.append("reset")

        def supersede(self) -> None:
            cleared.append("supersede")
            self._generation = 1

        def start_bot(self, *_a: Any, **_kw: Any) -> None:
            cleared.append("start")

    tab.bot_worker = _ResetWorker()
    tab.main_window.bot_worker = _ResetWorker()

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    assert cleared and cleared[0] == "reset", f"reset_stop_state must run first: {cleared}"
    assert "supersede" in cleared


def _drain(q: queue.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# ---------------------------------------------------------------------------
# Analyze button: guaranteed UI reset in the worker's finally
# ---------------------------------------------------------------------------


class _AnalyzeBtn:
    """Records button state/text; supports cget for the reset guard."""

    def __init__(self) -> None:
        self.state = "normal"
        self.text = "Analyze Canvas & Palette"

    def configure(self, **kw: Any) -> None:
        if "state" in kw:
            self.state = kw["state"]
        if "text" in kw:
            self.text = kw["text"]

    def cget(self, key: str) -> Any:
        return self.text if key == "text" else None


class _AnalyzeStatus:
    def __init__(self) -> None:
        self.text = ""

    def configure(self, **kw: Any) -> None:
        if "text" in kw:
            self.text = kw["text"]


def _make_setup_tab(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Build a SetupTab stub for _analyze_regions testing."""
    _install_fake_tkinter(monkeypatch)
    setup_mod = importlib.import_module("gui.tabs.setup_tab")
    tab = object.__new__(setup_mod.SetupTab)  # type: ignore[misc]
    tab.analyze_btn = _AnalyzeBtn()
    tab.analysis_status = _AnalyzeStatus()
    tab.is_analyzing = False
    tab.message_queue = queue.Queue()

    # root.after executes the callback immediately (simulates the main thread
    # draining the after(0) queue).
    tab.main_window = types.SimpleNamespace(
        root=types.SimpleNamespace(
            after=lambda ms, cb: cb(),
            after_cancel=lambda _id: None,
        ),
        log_message=lambda _m: None,
    )
    return tab


def _wait_analyze_done(tab: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while tab.is_analyzing and time.monotonic() < deadline:
        time.sleep(0.01)


def test_analyze_regions_resets_button_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a successful analysis, the finally must unblock the button."""
    tab = _make_setup_tab(monkeypatch)

    class _Worker:
        thread = None
        is_running = False

        def start_analysis(self, _q: Any) -> None:
            pass

    tab.analysis_worker = _Worker()

    tab._analyze_regions()
    _wait_analyze_done(tab)

    assert tab.is_analyzing is False
    assert tab.analyze_btn.state == "normal"
    assert tab.analyze_btn.text == "Analyze Canvas & Palette"
    assert tab.analysis_status.text == "Analysis complete!"


def test_analyze_regions_resets_button_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the worker raises, the finally must still unblock + show the error."""
    tab = _make_setup_tab(monkeypatch)

    class _Worker:
        thread = None
        is_running = False

        def start_analysis(self, _q: Any) -> None:
            raise RuntimeError("boom")

    tab.analysis_worker = _Worker()

    tab._analyze_regions()
    _wait_analyze_done(tab)

    assert tab.is_analyzing is False
    assert tab.analyze_btn.state == "normal"
    assert tab.analyze_btn.text == "Analyze Canvas & Palette"
    assert "Analysis failed" in tab.analysis_status.text
    assert "boom" in tab.analysis_status.text


def test_analyze_regions_resets_button_when_worker_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the worker never finishes, the finally must still unblock the button."""
    tab = _make_setup_tab(monkeypatch)

    class _Worker:
        # A thread that never finishes (join times out) and is_running stays True.
        thread = types.SimpleNamespace(join=lambda timeout: None)
        is_running = True

        def start_analysis(self, _q: Any) -> None:
            pass

    tab.analysis_worker = _Worker()

    tab._analyze_regions()
    _wait_analyze_done(tab)

    assert tab.is_analyzing is False
    assert tab.analyze_btn.state == "normal"
    assert tab.analyze_btn.text == "Analyze Canvas & Palette"
    assert "Analysis failed" in tab.analysis_status.text


# ---------------------------------------------------------------------------
# Fix (v1.0.32): worker reaches ``finally`` despite hung post-loop teardown,
# unified stop/finish UI reset, hung-at-100% thread does not block Start
# ---------------------------------------------------------------------------


class _RecordingButton:
    """Fake CTk button that records ``configure(state=...)`` transitions."""

    def __init__(self, state: str = "disabled") -> None:
        self.state = state
        self.calls: list[str] = []

    def configure(self, **kw: Any) -> None:
        if "state" in kw:
            self.state = kw["state"]
            self.calls.append(kw["state"])


def _install_recording_buttons(tab: Any) -> dict[str, _RecordingButton]:
    buttons = {
        name: _RecordingButton()
        for name in (
            "start_btn",
            "dry_run_btn",
            "stop_btn",
            "resume_btn",
            "reset_progress_btn",
        )
    }
    for name, btn in buttons.items():
        setattr(tab, name, btn)
    return buttons


def test_bot_worker_reaches_finally_despite_hung_checkpoint_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung post-loop checkpoint flush (fsync) must not keep the worker
    thread alive past its completion message.

    Regression (v1.0.32): after the last pixel the UI stayed on
    "261 / 261 pixels (100%)" forever because the worker hung in the
    unbounded best-effort ``_flush_checkpoint`` after enqueueing
    ``bot_complete``: it never reached ``finally``, ``is_running`` stayed
    True, ``bot_worker_finished`` was never enqueued, and Start stayed
    disabled until a manual Stop.
    """
    import core.bot_worker as bot_worker_mod

    worker = _make_worker()
    worker.is_running = True
    worker._generation = 1

    # The post-completion checkpoint flush hangs (e.g. AV-scanned fsync).
    monkeypatch.setattr(worker, "_flush_checkpoint", lambda _s: time.sleep(5.0))
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_apply_paint_mode_to_backend", lambda: None)
    # Shorten the best-effort bound so the test stays fast.
    monkeypatch.setattr(bot_worker_mod, "POST_LOOP_BEST_EFFORT_TIMEOUT_S", 0.2)

    entry = _make_entry(3)
    plan = types.SimpleNamespace(
        pixel_limit=3,
        total_planned_pixels=3,
        color_entries=(entry,),
        skipped_unbought_colors=(),
        click_delay_ms=0,
    )
    monkeypatch.setattr(bot_worker_mod, "build_paint_plan", lambda **kw: plan)
    # Bypass per-pixel painting; the run "paints" all 3 pixels instantly.
    monkeypatch.setattr(worker, "_paint_planned_entry", lambda *a, **kw: 3)

    q: queue.Queue[dict[str, Any]] = queue.Queue()
    started = time.monotonic()
    worker._bot_worker(
        q,
        {
            "enabled_colors": [],
            "pixel_limit": 3,
            "tolerance": 0,
            "delay": 0,
            "dry_run": False,
            "paint_mode": "Balanced",
        },
        generation=1,
    )
    elapsed = time.monotonic() - started

    # The hung flush was abandoned at the timeout bound instead of blocking
    # the worker thread for the full 5 s sleep.
    assert elapsed < 3.0, f"worker blocked past the flush timeout: {elapsed:.1f}s"
    # The guaranteed reset ran: flags cleared, stop_event cleared.
    assert worker.is_running is False
    assert worker.stopped_by_user is False
    assert worker.mouse_moved is False
    assert worker._stop_event.is_set() is False

    msgs = _drain(q)
    types_seen = [m.get("type") for m in msgs]
    # Completion was delivered first, then the finally safety net.
    assert "bot_complete" in types_seen
    assert "bot_worker_finished" in types_seen
    assert types_seen.index("bot_complete") < types_seen.index("bot_worker_finished")
    complete = next(m for m in msgs if m.get("type") == "bot_complete")
    assert complete["total_painted"] == 3


def test_on_bot_complete_restores_all_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``on_bot_complete`` must restore every control via the unified reset."""
    tab = _make_control_tab(monkeypatch)
    buttons = _install_recording_buttons(tab)
    logged: list[str] = []
    tab.log_message = logged.append
    progress_values: list[float] = []
    tab.progress_var = types.SimpleNamespace(set=progress_values.append)
    tab.main_window.is_running = True
    tab._pending_start_after_analysis = True
    tab._pending_dry_run_after_analysis = True
    tab._ui_poll_id = 7

    tab.on_bot_complete(261, limit_reached=False)

    assert tab.main_window.is_running is False
    assert tab._pending_start_after_analysis is False
    assert tab._pending_dry_run_after_analysis is False
    assert buttons["start_btn"].state == "normal"
    assert buttons["dry_run_btn"].state == "normal"
    assert buttons["stop_btn"].state == "disabled"
    # Progress bar reset to zero and the UI poll timer stopped.
    assert progress_values and progress_values[-1] == 0.0
    assert tab.progress_bar.stopped is True
    assert tab._ui_poll_id is None
    # v1.0.33: guaranteed completion report — status "Completed" and the
    # exact "[INFO] Painting completed." line in the Log.
    assert tab.status_label.text == "Completed"
    assert any("[INFO] Painting completed." in m for m in logged)


def test_on_bot_error_restores_all_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``on_bot_error`` must restore every control via the unified reset."""
    tab = _make_control_tab(monkeypatch)
    buttons = _install_recording_buttons(tab)
    tab.log_message = lambda _m: None
    tab.main_window.is_running = True
    tab._ui_poll_id = 3

    tab.on_bot_error("boom")

    assert tab.main_window.is_running is False
    assert buttons["start_btn"].state == "normal"
    assert buttons["dry_run_btn"].state == "normal"
    assert buttons["stop_btn"].state == "disabled"
    assert tab._ui_poll_id is None
    assert tab.status_label.text == "Error: boom"


def test_on_bot_worker_finished_resets_poll_format_progress_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stuck UI-poll status "Painting <color>... Session progress: ..."
    (which does not contain "Painting (") must be reset to "Completed" by
    the worker-finished safety net (v1.0.32)."""
    tab = _make_control_tab(monkeypatch)
    buttons = _install_recording_buttons(tab)
    tab.log_message = lambda _m: None
    tab.status_label.configure(
        text="Painting Dark Gray... Session progress: 261 / 261 pixels (100%)"
    )
    tab.main_window.is_running = True

    tab.on_bot_worker_finished(generation=0)

    assert tab.status_label.text == "Completed"
    assert tab.main_window.is_running is False
    assert buttons["start_btn"].state == "normal"
    assert buttons["stop_btn"].state == "disabled"


def test_launch_run_force_clears_state_when_thread_hung_at_100pct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previous thread still alive at 100% (hung in post-loop teardown)
    must not block a new Start: ``_launch_run`` force-clears the stale
    session state before launching the new run (v1.0.32)."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)
    buttons = _install_recording_buttons(tab)
    tab.main_window.is_running = True
    tab.bot_worker.painted_count = 261
    tab.bot_worker.total_to_paint = 261

    class _HungThread:
        def is_alive(self) -> bool:
            return True

    tab.bot_worker.thread = _HungThread()

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    assert tab._launch_calls["executed"] == ["start"]
    logged = tab._launch_calls["logged"]
    assert any("force-clearing stale" in msg for msg in logged)
    # The unified reset re-enabled Start on the (real) buttons.
    assert "normal" in buttons["start_btn"].calls


def test_launch_run_does_not_force_clear_live_thread_below_100pct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live thread still below 100% is a normal in-progress run: no
    force-clear log (it is superseded by the regular launch path)."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)
    _install_recording_buttons(tab)
    tab.main_window.is_running = True
    tab.bot_worker.painted_count = 40
    tab.bot_worker.total_to_paint = 261

    class _LiveThread:
        def is_alive(self) -> bool:
            return True

    tab.bot_worker.thread = _LiveThread()

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    assert tab._launch_calls["executed"] == ["start"]
    logged = tab._launch_calls["logged"]
    assert not any("force-clearing stale" in msg for msg in logged)


# ---------------------------------------------------------------------------
# Fix (v1.0.33): Start click always logs (no silent returns), completion
# markers reach the GUI Log, sustained 100% finalizes to Completed even if
# the worker thread never delivers bot_complete
# ---------------------------------------------------------------------------


def test_start_bot_logs_click_first_and_blocked_reason_without_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every Start Painting click writes "[DEBUG] Start clicked" as the first
    Log line, and a rejection writes an explicit "blocked by:" reason —
    no silent returns in the click chain (v1.0.33)."""
    tab = _make_launch_tab(monkeypatch, has_analysis=False)
    tab.dry_run_var = types.SimpleNamespace(get=lambda: False)

    tab._start_bot()

    logged = tab._launch_calls["logged"]
    assert logged and logged[0].startswith("[DEBUG] Start clicked")
    assert any("blocked by: no analysis data" in m for m in logged)
    assert tab._launch_calls["executed"] == []


def test_launch_run_logs_blocked_by_invalid_pixel_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid pixel limit must log the blocked reason, not return silently."""
    tab = _make_launch_tab(monkeypatch, has_analysis=True)
    tab._validate_pixel_limit_for_start = lambda: None

    tab._launch_run(dry_run=False, force_no_reanalyze=False)

    logged = tab._launch_calls["logged"]
    assert any("blocked by: invalid pixel limit" in m for m in logged)
    assert tab._launch_calls["executed"] == []


def test_poll_finalizes_completed_at_sustained_100pct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the worker stalls after the last pixel (bot_complete never arrives),
    the UI poll finalizes at sustained 100%: [INFO] line, Completed status,
    full control reset (v1.0.33)."""
    tab = _make_control_tab(monkeypatch)
    buttons = _install_recording_buttons(tab)
    logged: list[str] = []
    tab.log_message = logged.append
    tab.main_window.is_running = True

    # Run observed below 100% first (arms the finalizer for THIS run).
    tab.bot_worker.painted_count = 40
    tab.bot_worker.total_to_paint = 100
    tab._poll_ui_state()
    assert "Session progress: 40 / 100" in (tab.status_label.text or "")

    # Last pixel done; 100% is sustained and progress has gone stale (the
    # worker thread is stuck before delivering bot_complete).
    tab.bot_worker.painted_count = 100
    tab.bot_worker._last_progress_monotonic = 0.0  # type: ignore[attr-defined]
    tab._poll_ui_state()  # stamps the full-since time
    assert "Session progress: 100 / 100" in (tab.status_label.text or "")
    tab._poll_full_since = time.monotonic() - 2.0
    tab._ui_poll_id = 9

    tab._poll_ui_state()  # -> finalize

    assert tab.status_label.text == "Completed"
    assert any("[INFO] Painting completed." in m for m in logged)
    assert tab.main_window.is_running is False
    assert buttons["start_btn"].state == "normal"
    assert buttons["stop_btn"].state == "disabled"
    assert tab._ui_poll_id is None

    # A late bot_complete from the worker must not duplicate the [INFO] line
    # or clobber the Completed status.
    tab.on_bot_complete(100, limit_reached=False)
    assert tab.status_label.text == "Completed"
    assert sum("[INFO] Painting completed." in m for m in logged) == 1


def test_bot_worker_markers_reach_gui_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[DEBUG] Loop finished / Entering finally must go through the
    PlaceBotLogger (GUI callback -> on-screen Log), not only the stdlib
    module logger (v1.0.33)."""
    worker = _make_worker()
    infos: list[str] = []
    worker.logger = types.SimpleNamespace(  # type: ignore[assignment]
        info=infos.append,
        bot_start=lambda *a, **kw: None,
        bot_progress=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
    )
    monkeypatch.setattr(worker, "_apply_paint_mode_to_backend", lambda: None)
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_flush_checkpoint", lambda *a, **kw: None)

    import core.bot_worker as bot_worker_mod

    plan = types.SimpleNamespace(
        pixel_limit=0,
        total_planned_pixels=0,
        color_entries=(),
        skipped_unbought_colors=(),
        click_delay_ms=0,
    )
    monkeypatch.setattr(bot_worker_mod, "build_paint_plan", lambda **kw: plan)

    q: queue.Queue[dict[str, Any]] = queue.Queue()
    worker._bot_worker(
        q,
        {
            "enabled_colors": [],
            "pixel_limit": 0,
            "tolerance": 0,
            "delay": 0,
            "dry_run": False,
            "paint_mode": "Balanced",
        },
        generation=worker._generation,
    )

    assert "[DEBUG] Loop finished" in infos
    assert "[DEBUG] Entering finally" in infos


# ---------------------------------------------------------------------------
# Fix (v1.0.34): visible disabled Start button, poll stall watchdog,
# heartbeat + timeout-bounded mouse primitives inside the paint loop
# ---------------------------------------------------------------------------


def test_start_button_disabled_visual_style(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disabled Start renders muted grey; enabled restores PRIMARY style."""
    from gui.theme import PRIMARY_BUTTON_STYLE

    tab = _make_control_tab(monkeypatch)

    class _KwButton:
        def __init__(self) -> None:
            self.kwargs_list: list[dict[str, Any]] = []

        def configure(self, **kw: Any) -> None:
            self.kwargs_list.append(kw)

    btn = _KwButton()
    tab.start_btn = btn

    tab._set_start_button_enabled(False)
    disabled_kw = btn.kwargs_list[-1]
    assert disabled_kw["state"] == "disabled"
    assert disabled_kw["fg_color"] == "#2B323B"
    assert disabled_kw["text_color"] == "#6E7681"

    tab._set_start_button_enabled(True)
    enabled_kw = btn.kwargs_list[-1]
    assert enabled_kw["state"] == "normal"
    assert enabled_kw["fg_color"] == PRIMARY_BUTTON_STYLE["fg_color"]
    assert enabled_kw["text_color"] == PRIMARY_BUTTON_STYLE["text_color"]

    # None guard: no button -> no crash.
    tab.start_btn = None
    tab._set_start_button_enabled(False)
    tab._set_start_button_enabled(True)


def test_poll_stall_watchdog_unlocks_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Painted stuck at 102/161: poll must log the stall (with last step),
    supersede+stop the worker, and unlock controls — no manual Stop needed.
    The watchdog keys ONLY on the last real pixel increase (v1.0.35): a
    FRESH heartbeat/last_step (e.g. kept alive by background auto-sync)
    must not suppress it (v1.0.34)."""
    tab = _make_control_tab(monkeypatch)
    buttons = _install_recording_buttons(tab)
    logged: list[str] = []
    tab.log_message = logged.append
    tab.main_window.is_running = True

    calls: list[str] = []
    orig_supersede = tab.bot_worker.supersede

    def _supersede() -> None:
        calls.append("supersede")
        orig_supersede()

    tab.bot_worker.supersede = _supersede  # type: ignore[method-assign]
    tab.bot_worker.stop_bot = lambda: calls.append("stop")  # type: ignore[attr-defined]
    tab.bot_worker.painted_count = 102
    tab.bot_worker.total_to_paint = 161
    tab.bot_worker.last_step = "mouse.click"  # type: ignore[attr-defined]
    # Heartbeat is FRESH (background sync activity) — must not matter.
    tab.bot_worker.last_heartbeat = time.monotonic()  # type: ignore[attr-defined]
    # ...but no real pixel was painted for 10s.
    tab.bot_worker.last_pixel_progress_time = time.monotonic() - 10.0  # type: ignore[attr-defined]

    tab._poll_ui_state()  # stamps the poll painted-change clock
    tab._poll_last_painted_change = time.monotonic() - 10.0
    tab._ui_poll_id = 9
    tab._poll_ui_state()  # -> stall watchdog fires

    assert any(
        "[WARN] Painting stopped: no pixel progress for 4s" in m for m in logged
    )
    assert any("(last step: mouse.click)" in m for m in logged)
    assert "supersede" in calls
    assert "stop" in calls
    assert tab.main_window.is_running is False
    assert buttons["start_btn"].state == "normal"
    assert buttons["stop_btn"].state == "disabled"
    assert tab._ui_poll_id is None


def test_poll_stall_watchdog_exempts_site_sync_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the worker's active step is the pre-paint, internally
    deadline-bounded site-counter sync, the stall watchdog must not fire
    (v1.0.35: only exact pre-first-pixel startup steps are exempt)."""
    tab = _make_control_tab(monkeypatch)
    logged: list[str] = []
    tab.log_message = logged.append
    tab.main_window.is_running = True
    tab.bot_worker.painted_count = 0
    tab.bot_worker.total_to_paint = 161
    tab.bot_worker.last_step = "site counter sync (before_paint)"  # type: ignore[attr-defined]
    tab.bot_worker.last_heartbeat = 0.0  # type: ignore[attr-defined]
    tab.bot_worker.last_pixel_progress_time = time.monotonic() - 10.0  # type: ignore[attr-defined]

    tab._poll_ui_state()
    tab._poll_last_painted_change = time.monotonic() - 10.0
    tab._poll_ui_state()

    assert not any("Painting stopped" in m for m in logged)
    assert tab.main_window.is_running is True


def test_bot_click_move_timeout_abandons_hung_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moveTo that hangs (frozen OS/backend call mid-paint) must be
    abandoned at the timeout instead of freezing the paint loop (v1.0.34)."""
    import core.bot_worker as bot_worker_mod

    class _SlowMoveMouse(_FakeMouse):
        def moveTo(self, x: int, y: int, **_kw: Any) -> None:
            time.sleep(3.0)

    mouse = _SlowMoveMouse()
    worker = _make_worker(mouse)
    monkeypatch.setattr(bot_worker_mod, "MOUSE_CALL_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    worker._bot_click(10, 10)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"hung moveTo blocked the loop for {elapsed:.1f}s"
    assert mouse.clicks == [], "must not click blindly after a timed-out move"
    assert worker.last_step == "mouse.moveTo"
    assert worker.last_heartbeat > 0


def test_check_mouse_movement_position_timeout_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hanging position() in the per-pixel movement check is bounded and
    treated as 'no movement' instead of freezing the loop (v1.0.34)."""
    import core.bot_worker as bot_worker_mod

    class _SlowPositionMouse(_FakeMouse):
        def position(self) -> types.SimpleNamespace:
            time.sleep(3.0)
            return self._pos

    mouse = _SlowPositionMouse()
    worker = _make_worker(mouse)
    worker.last_bot_mouse_pos = types.SimpleNamespace(x=100, y=100)
    monkeypatch.setattr(bot_worker_mod, "MOUSE_CALL_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    moved = worker._check_mouse_movement()
    elapsed = time.monotonic() - started

    assert moved is False
    assert elapsed < 2.0
    assert worker.last_step == "mouse.position (movement check)"


def test_heartbeat_published_by_click_and_progress() -> None:
    """Successful primitives still publish heartbeat + final step."""
    mouse = _FakeMouse()
    worker = _make_worker(mouse)

    worker._bot_click(10, 10)

    assert mouse.clicks == [(10, 10)]
    assert worker.last_heartbeat > 0
    assert worker.last_step == "mouse.click"

    worker.last_heartbeat = 0.0
    worker._note_progress()
    assert worker.last_heartbeat > 0
    assert worker.last_step == "painted pixel"


# ---------------------------------------------------------------------------
# Fix (v1.0.35): pixel-progress stall watchdog, loop-exit reasons in Log,
# Pixel Limit entry/slider visual refresh after site sync
# ---------------------------------------------------------------------------


def test_paint_entry_updates_last_pixel_progress_time() -> None:
    """Real painted increments advance last_pixel_progress_time (the ONLY
    clock the stall watchdog trusts); nothing else may move it."""
    mouse = _FakeMouse()
    worker = _make_worker(mouse)
    worker.is_running = True
    worker.last_pixel_progress_time = 0.0

    total = worker._paint_planned_entry(
        _make_entry(2), 0, 2, 0, queue.Queue(), generation=0
    )

    assert total == 2
    assert worker.painted_count == 2
    assert worker.last_pixel_progress_time > 0


def _run_worker_with_recording_logger(
    monkeypatch: pytest.MonkeyPatch,
    *,
    entry_return: int,
    preset_mouse_moved: bool = False,
) -> list[str]:
    """Run _bot_worker on a 3-pixel plan with a recording PlaceBotLogger."""
    worker = _make_worker()
    worker.is_running = True
    worker.mouse_moved = preset_mouse_moved
    infos: list[str] = []
    warnings: list[str] = []
    worker.logger = types.SimpleNamespace(  # type: ignore[assignment]
        info=infos.append,
        warning=warnings.append,
        error=lambda *a, **kw: None,
        debug=lambda *a, **kw: None,
        bot_start=lambda *a, **kw: None,
        bot_progress=lambda *a, **kw: None,
    )
    monkeypatch.setattr(worker, "_apply_paint_mode_to_backend", lambda: None)
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_flush_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(
        worker, "_paint_planned_entry", lambda *a, **kw: entry_return
    )

    import core.bot_worker as bot_worker_mod

    plan = types.SimpleNamespace(
        pixel_limit=3,
        total_planned_pixels=3,
        color_entries=(_make_entry(3),),
        skipped_unbought_colors=(),
        click_delay_ms=0,
    )
    monkeypatch.setattr(bot_worker_mod, "build_paint_plan", lambda **kw: plan)
    worker._bot_worker(
        queue.Queue(),
        {
            "enabled_colors": [],
            "pixel_limit": 3,
            "tolerance": 0,
            "delay": 0,
            "dry_run": False,
            "paint_mode": "Balanced",
        },
        generation=worker._generation,
    )
    return infos + warnings


def test_bot_worker_logs_exit_reason_pixel_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loop exit on pixel limit must name the reason in the Log (v1.0.35)."""
    msgs = _run_worker_with_recording_logger(monkeypatch, entry_return=3)
    assert any("Painting finished: pixel limit reached" in m for m in msgs)


def test_bot_worker_logs_exit_reason_cancelled_by_mouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loop exit on mouse cancel must name the reason in the Log (v1.0.35)."""
    msgs = _run_worker_with_recording_logger(
        monkeypatch, entry_return=0, preset_mouse_moved=True
    )
    assert any("Painting finished: cancelled by mouse movement" in m for m in msgs)


class _FakePixelEntry:
    """CTkEntry stand-in recording delete/insert/focus calls."""

    def __init__(self, focused: bool = False) -> None:
        self.ops: list[tuple[Any, ...]] = []
        self._focused = focused

    def delete(self, first: Any, last: Any = None) -> None:
        self.ops.append(("delete", first, last))

    def insert(self, index: Any, text: str) -> None:
        self.ops.append(("insert", index, text))

    def focus_get(self) -> Any:
        return self if self._focused else None

    def configure(self, **_kw: Any) -> None:
        pass


class _FakePixelSlider:
    def __init__(self) -> None:
        self.to: Any = None
        self.sets: list[float] = []

    def configure(self, **kw: Any) -> None:
        if "to" in kw:
            self.to = kw["to"]

    def set(self, value: Any) -> None:
        self.sets.append(value)


def _make_pixel_limit_tab(
    monkeypatch: pytest.MonkeyPatch, *, focused: bool
) -> tuple[Any, _FakePixelEntry, _FakePixelSlider, list[Any], list[tuple[Any, Any]]]:
    tab = _make_control_tab(monkeypatch)
    var_values: list[Any] = []
    tab.pixel_limit_var = types.SimpleNamespace(set=var_values.append)
    entry = _FakePixelEntry(focused=focused)
    slider = _FakePixelSlider()
    tab.pixel_limit_entry = entry
    tab.pixel_limit_scale = slider
    tab.site_sync_label = types.SimpleNamespace(configure=lambda **_kw: None)
    tab.max_pixel_limit = 5000
    tab._syncing_pixel_limit = False
    tab._last_valid_pixel_limit = 92
    after_calls: list[tuple[Any, Any]] = []
    tab.main_window = types.SimpleNamespace(
        is_running=False,
        root=types.SimpleNamespace(
            after=lambda ms, fn: after_calls.append((ms, fn)),
            after_cancel=lambda _t: None,
        ),
        save_user_settings=lambda: None,
    )
    return tab, entry, slider, var_values, after_calls


def _fake_site_reading(available: int, maximum: int) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        available=available,
        maximum=maximum,
        source_label="Monitor 1",
        effective_limit=lambda **_kw: available,
    )


def test_site_sync_visual_refresh_updates_entry_and_slider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a site sync to 1125, the after(0) refresh must rewrite the entry
    text (delete+insert) and the slider position — not leave the old 92
    visible (v1.0.35)."""
    tab, entry, slider, var_values, after_calls = _make_pixel_limit_tab(
        monkeypatch, focused=False
    )

    tab.apply_site_counter_reading(_fake_site_reading(1125, 5706), phase="manual")

    # Immediate model update.
    assert 1125 in var_values
    # Deferred visual refresh was scheduled with after(0, ...).
    zero_delay = [fn for ms, fn in after_calls if ms == 0]
    assert zero_delay, "visual refresh must be scheduled via after(0, ...)"
    for fn in zero_delay:
        fn()
    assert ("delete", 0, "end") in entry.ops
    assert ("insert", 0, "1125") in entry.ops
    assert 1125 in slider.sets


def test_site_sync_visual_refresh_skips_entry_while_user_editing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the entry has focus (user typing), the visual refresh must not
    fight the edit — entry ops are skipped (v1.0.35)."""
    tab, entry, _slider, var_values, after_calls = _make_pixel_limit_tab(
        monkeypatch, focused=True
    )

    tab.apply_site_counter_reading(_fake_site_reading(1125, 5706), phase="manual")

    zero_delay = [fn for ms, fn in after_calls if ms == 0]
    for fn in zero_delay:
        fn()
    assert entry.ops == []
    # Model value still updated for validation/save purposes.
    assert 1125 in var_values


# ---------------------------------------------------------------------------
# Feature (v1.0.36): Painting Type order applied by the worker (live + Dry-Run)
# ---------------------------------------------------------------------------


def _run_worker_capturing_sorted_targets(
    monkeypatch: pytest.MonkeyPatch,
    *,
    config_extra: dict[str, Any],
    dry_run: bool = False,
) -> list[tuple[int, int]]:
    """Run _bot_worker on the diagonal 3-pixel entry and capture the order
    in which targets reach the paint/simulation step."""
    worker = _make_worker()
    worker.is_running = True
    monkeypatch.setattr(worker, "_apply_paint_mode_to_backend", lambda: None)
    monkeypatch.setattr(worker, "_sync_site_counter", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_flush_checkpoint", lambda *a, **kw: None)

    captured: list[list[tuple[int, int]]] = []

    def _capture_paint(entry: Any, *_a: Any, **_kw: Any) -> int:
        captured.append([t[0] for t in entry.targets])
        return entry.planned_count

    def _capture_dry(plan: Any, **_kw: Any) -> None:
        captured.append([t[0] for t in plan.color_entries[0].targets])

    monkeypatch.setattr(worker, "_paint_planned_entry", _capture_paint)
    monkeypatch.setattr(worker, "_run_dry_run_simulation", _capture_dry)

    import core.bot_worker as bot_worker_mod

    plan = types.SimpleNamespace(
        pixel_limit=3,
        total_planned_pixels=3,
        color_entries=(_make_entry(3),),
        skipped_unbought_colors=(),
        click_delay_ms=0,
    )
    monkeypatch.setattr(bot_worker_mod, "build_paint_plan", lambda **kw: plan)
    config = {
        "enabled_colors": [],
        "pixel_limit": 3,
        "tolerance": 0,
        "delay": 0,
        "dry_run": dry_run,
        "paint_mode": "Balanced",
        **config_extra,
    }
    worker._bot_worker(queue.Queue(), config, generation=worker._generation)
    assert captured, "paint/simulation step was never reached"
    return captured[0]


def test_worker_applies_paint_order_top_to_bottom_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """config paint_order=top_to_bottom paints the diagonal top-first;
    absent config falls back to the bottom-to-top default (v1.0.36)."""
    ordered = _run_worker_capturing_sorted_targets(
        monkeypatch, config_extra={"paint_order": "top_to_bottom"}
    )
    assert ordered == [(0, 0), (1, 1), (2, 2)]

    ordered_default = _run_worker_capturing_sorted_targets(
        monkeypatch, config_extra={}
    )
    assert ordered_default == [(2, 2), (1, 1), (0, 0)]


def test_worker_applies_paint_order_in_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dry-Run honors the same Painting Type so every style can be previewed
    before real painting (v1.0.36)."""
    ordered = _run_worker_capturing_sorted_targets(
        monkeypatch,
        config_extra={"paint_order": "right_to_left"},
        dry_run=True,
    )
    assert ordered == [(2, 2), (1, 1), (0, 0)]


def test_selected_paint_order_from_var_and_legacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_selected_paint_order resolves display names, legacy values, and a
    missing variable to the canonical default (v1.0.36)."""
    tab = _make_control_tab(monkeypatch)

    tab.paint_order_var = types.SimpleNamespace(get=lambda: "Bottom to Top")
    assert tab._selected_paint_order().id == "bottom_to_top"

    tab.paint_order_var = types.SimpleNamespace(get=lambda: "Center Out")
    assert tab._selected_paint_order().id == "center_out"

    tab.paint_order_var = None
    assert tab._selected_paint_order().id == "bottom_to_top"


def test_on_paint_order_change_updates_desc_and_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing Painting Type updates the description label and persists."""
    tab = _make_control_tab(monkeypatch)
    saved: list[str] = []
    tab._debounced_save = lambda: saved.append("save")  # type: ignore[method-assign]
    desc_kwargs: list[dict[str, Any]] = []
    tab.paint_order_desc_label = types.SimpleNamespace(
        configure=lambda **kw: desc_kwargs.append(kw)
    )
    tab.paint_order_var = types.SimpleNamespace(get=lambda: "Random (Scatter)")

    tab._on_paint_order_change()

    assert desc_kwargs and "Random" in str(desc_kwargs[-1].get("text", ""))
    assert saved == ["save"]
