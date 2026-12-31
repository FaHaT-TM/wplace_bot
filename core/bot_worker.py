"""Background worker for automated pixel painting and cursor-tracing Dry-Run simulation."""

from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
import types
from collections.abc import Callable, Sequence
from typing import Any, Protocol, cast

from .image_io import save_rgb_image
from .logger import get_logger
from .paint_order import (
    apply_paint_order_to_plan,
    normalize_paint_order,
    resolve_paint_order,
)
from .paint_planner import (
    DEFAULT_DRY_RUN_IMAGE,
    ColorPlanEntry,
    PaintPlan,
    build_dry_run_diff_rgb,
    build_paint_plan,
    format_duration,
    format_paint_plan_report,
)
from .paint_speed import (
    DEFAULT_PAINT_MODE_ID,
    PaintingMode,
    apply_painting_mode,
    get_effective_click_delay_ms,
    resolve_painting_mode,
)
from .screen_capture import MonitorInfo, detect_monitors
from .session_progress import CHECKPOINT_INTERVAL_PIXELS
from .site_counter import SiteCounterReading, read_site_pixel_counter

module_logger = logging.getLogger(__name__)

# Minimum cursor displacement (px) that counts as a user cancellation. Kept
# at 15 px so the bot's own moveTo calls (which update the cancel baseline via
# _sync_bot_mouse_pos) and minor cursor jitter never trigger a false cancel.
MOUSE_CANCEL_THRESHOLD_PX: int = 15
PALETTE_SWITCH_DELAY_SECONDS: float = 0.2
PROGRESS_UPDATE_INTERVAL: int = 10
BOT_STALL_SECONDS: float = 90.0
# Minimum interval between site-counter captures during an active painting
# run. Each capture creates GDI handles (ImageGrab/mss) and a short-lived
# daemon thread; without throttling, repeated captures during a long run
# exhaust GDI handles and stall the paint loop (observed at ~1000 pixels on
# Windows). Keep captures to <=1 per this interval while painting.
AUTO_SYNC_MIN_INTERVAL_S: float = 2.5
# Interval at which the worker logs a per-pixel line (keeps the log useful
# without flooding file/console I/O on every single click).
PER_PIXEL_LOG_INTERVAL: int = 50
# Hard timeout for a single blocking mouse-backend call (backend init,
# position() baseline). A hung ctypes/pyautogui call must be abandoned so the
# worker can report the exact failing line instead of stalling forever.
MOUSE_CALL_TIMEOUT_SECONDS: float = 15.0
# Hard timeout for the best-effort post-loop work (checkpoint flush / fsync,
# site-counter capture + OCR). These run AFTER the completion message is
# enqueued and the stall watchdog is cancelled, so an unbounded hang here
# (AV-scanned fsync, slow/synced volume, stalled capture) would keep the
# worker thread alive forever: it would never reach the ``finally`` block,
# ``is_running`` would stay True, and the UI would never receive the
# guaranteed reset. Bounding them lets the worker always reach ``finally``
# promptly.
POST_LOOP_BEST_EFFORT_TIMEOUT_S: float = 10.0


def _call_with_timeout(func: Callable[[], Any], timeout: float = MOUSE_CALL_TIMEOUT_SECONDS) -> Any:
    """Run a potentially blocking call in a daemon thread with a hard timeout.

    Returns the call's result, or raises ``TimeoutError`` if it exceeds
    ``timeout``. Used for mouse-backend init/position calls that may hang on
    first use (ctypes/pyautogui) — a hang there would otherwise stall the whole
    painting worker with no visible log line.
    """
    result_holder: dict[str, Any] = {}

    def _runner() -> None:
        try:
            result_holder["value"] = func()
        except BaseException as exc:  # noqa: BLE001 - propagate to caller
            result_holder["error"] = exc

    inner = threading.Thread(target=_runner, daemon=True)
    inner.start()
    inner.join(timeout=timeout)
    if inner.is_alive():
        raise TimeoutError(
            f"mouse-backend call did not return within {timeout:.0f}s"
        )
    if "error" in result_holder:
        raise result_holder["error"]
    return result_holder.get("value")


def _forced_log(logger: logging.Logger, message: str) -> None:
    """Log to console (flush) and file so the exact worker step is visible."""
    print(f"[BotWorker] {message}", flush=True)
    logger.info(message)


class MousePoint(Protocol):
    """Protocol representing 2D screen coordinates returned by mouse position."""

    x: int
    y: int


class MouseController(Protocol):
    """Protocol abstracting OS mouse operations for testability."""

    def position(self) -> MousePoint:
        """Return current cursor coordinates."""
        ...

    def click(self, x: int, y: int) -> None:
        """Perform a left click at screen coordinates ``(x, y)``."""
        ...


def _is_failsafe_exception(exc: BaseException) -> bool:
    """Detect PyAutoGUI FailSafeException without requiring eager pyautogui import."""
    return exc.__class__.__name__ == "FailSafeException"


def _data_manager_color_bought(data_manager: Any, color: dict[str, Any]) -> bool:
    """Fallback color-availability check against ``data_manager`` (pure data)."""
    if not color.get("premium", False):
        return True
    checker = getattr(data_manager, "is_color_bought", None)
    if callable(checker):
        return bool(checker(color))
    return bool(color.get("bought", False))


class BotWorker:
    """Handles live painting and zero-click Dry-Run cursor simulation in a background thread."""

    def __init__(
        self,
        data_manager: Any,
        mouse_controller: MouseController | None = None,
        palette_switch_delay: float = PALETTE_SWITCH_DELAY_SECONDS,
        monitors_provider: Callable[[], Sequence[MonitorInfo]] | None = None,
        counter_provider: Callable[[str], SiteCounterReading | None] | None = None,
    ) -> None:
        """Initialize the bot worker."""
        self.data_manager = data_manager
        self._custom_mouse_injected = mouse_controller is not None
        self._mouse_controller = mouse_controller
        self._palette_switch_delay = palette_switch_delay
        self._monitors_provider = monitors_provider
        self._counter_provider = counter_provider
        self._stop_event = threading.Event()
        self.is_running: bool = False
        self.stopped_by_user: bool = False
        self.thread: threading.Thread | None = None
        self.logger = get_logger()
        self.last_bot_mouse_pos: MousePoint | None = None
        self.mouse_moved: bool = False
        # Thread-safe UI state: the worker writes these (plain attribute
        # assignments are GIL-atomic) and the Tkinter main thread polls them
        # on a timer instead of being spammed with per-pixel ``after(0)``
        # calls. The progress bar / counter read these directly.
        self.painted_count: int = 0
        self.total_to_paint: int = 0
        # Current color being painted (read by the UI poll timer for the
        # status text). Plain string assignment is GIL-atomic.
        self.current_color_name: str = ""
        # Monotonic timestamp of the last site-counter sync, used to throttle
        # auto-sync during an active painting run (<=1 capture per
        # AUTO_SYNC_MIN_INTERVAL_S) so background capture does not leak GDI
        # handles / threads and starve the paint loop.
        self._last_sync_monotonic: float = 0.0
        # Monotonic generation token: bumped on every start so a stuck
        # previous run can be superseded instead of silently blocking the UI.
        self._generation: int = 0
        self._started_monotonic: float = 0.0
        self._last_progress_monotonic: float = 0.0
        # Heartbeat for the GUI poll stall watchdog (v1.0.34): updated before
        # every potentially blocking external call in the paint loop, together
        # with the name of the step about to run (last_step). If the worker
        # thread freezes inside a call, the GUI poll sees a stale heartbeat
        # and reports last_step as the exact step that hung.
        self.last_heartbeat: float = 0.0
        self.last_step: str = ""
        # Monotonic time of the last REAL painted/simulated pixel increase
        # for the current run (v1.0.35). The GUI stall watchdog keys off
        # this — never off background sync/queue activity — so periodic
        # site-counter syncs cannot mask a frozen paint loop.
        self.last_pixel_progress_time: float = 0.0
        self._watchdog: threading.Timer | None = None
        self._tls = threading.local()
        self._paint_mode: PaintingMode = resolve_painting_mode(
            DEFAULT_PAINT_MODE_ID
        )
        self._move_duration_s: float = self._paint_mode.move_duration_s

    def _sync_site_counter(
        self,
        phase: str,
        message_queue: queue.Queue[dict[str, Any]],
        *,
        auto_sync_enabled: bool = False,
        generation: int | None = None,
    ) -> SiteCounterReading | None:
        """Read the wplace.live pixel counter and enqueue UI update if available.

        Runs in the worker thread. Any error is logged and swallowed so a failed
        or hung (now timeout-bounded) capture/OCR can never crash the painting
        loop. The completion message is always enqueued before this best-effort
        sync is attempted, so the UI is never blocked on it.
        """
        reading: SiteCounterReading | None = None
        try:
            # Throttle auto-sync captures during an active painting run so
            # background screen capture (which allocates GDI handles even
            # with the persistent mss instance) cannot starve the paint loop
            # or spawn a flood of short-lived capture threads. Manual/forced
            # syncs (phase "manual") always run.
            if (
                auto_sync_enabled
                and self.is_running
                and phase != "manual"
            ):
                now_mono = time.monotonic()
                if now_mono - self._last_sync_monotonic < AUTO_SYNC_MIN_INTERVAL_S:
                    module_logger.debug(
                        "Site counter sync (%s): throttled (last sync %.1fs ago).",
                        phase,
                        now_mono - self._last_sync_monotonic,
                    )
                    return None
                self._last_sync_monotonic = now_mono

            # Heartbeat before the (internally deadline-bounded) capture/OCR
            # read: the GUI poll watchdog exempts this step while it is the
            # active one, and names it if a single capture call ever hangs.
            self._heartbeat(f"site counter sync ({phase})")
            if self._counter_provider is not None:
                module_logger.debug("Site counter sync (%s): using provider.", phase)
                reading = self._counter_provider(phase)
            elif auto_sync_enabled and not self._custom_mouse_injected:
                module_logger.info("Site counter sync (%s): reading screen...", phase)
                reading = read_site_pixel_counter(
                    data_manager=self.data_manager,
                    phase=phase,
                )
                if reading is not None:
                    module_logger.info(
                        "Site counter sync (%s): read %d/%d (%s).",
                        phase,
                        reading.available,
                        reading.maximum,
                        reading.source_label,
                    )
                else:
                    module_logger.info(
                        "Site counter sync (%s): no counter detected on screen.",
                        phase,
                    )
        except Exception as exc:
            module_logger.warning(
                "Site pixel counter sync failed during phase=%s: %s",
                phase,
                exc,
                exc_info=True,
            )
            return None

        if reading is not None:
            message = {
                "type": "site_limit_synced",
                "reading": reading,
                "phase": phase,
            }
            if generation is not None:
                message["generation"] = generation
            message_queue.put(message)
        return reading

    def _get_mouse(self) -> MouseController:
        """Lazily resolve the mouse controller, defaulting to ``pyautogui``."""
        if self._mouse_controller is None:
            import pyautogui

            backend: Any = pyautogui
            self._mouse_controller = backend
        return self._mouse_controller

    def _apply_paint_mode_to_backend(self) -> None:
        """Apply the active painting mode to the mouse backend globals."""
        try:
            mouse = self._mouse_controller if self._custom_mouse_injected else self._get_mouse()
        except (ImportError, KeyError, OSError, RuntimeError):
            module_logger.debug(
                "No mouse backend available; skipping painting mode backend tuning."
            )
            return
        try:
            apply_painting_mode(mouse, self._paint_mode)
        except Exception:
            module_logger.debug(
                "Painting mode %s could not be applied to mouse backend.",
                self._paint_mode.id,
                exc_info=True,
            )

    def _try_get_mouse_for_dry_run(self) -> Any | None:
        """Return mouse controller for Dry-Run cursor tracing if a display is available."""
        if self._mouse_controller is not None:
            return self._mouse_controller
        try:
            return self._get_mouse()
        except (ImportError, KeyError, OSError, RuntimeError):
            module_logger.debug(
                "No GUI mouse backend available in headless environment; skipping Dry-Run cursor movement."
            )
            return None

    def _resolve_display_bounds(
        self, *, dry_run: bool = False
    ) -> tuple[Sequence[MonitorInfo] | None, tuple[int, int] | None]:
        """Resolve active multi-monitor topology or fallback single-screen resolution."""
        if self._monitors_provider is not None:
            provided = self._monitors_provider()
            if provided:
                return (provided, None)

        mouse = self._mouse_controller if dry_run else self._get_mouse()
        if mouse is not None:
            monitors_fn = getattr(mouse, "monitors", None)
            if callable(monitors_fn):
                mouse_monitors = monitors_fn()
                if mouse_monitors:
                    return (mouse_monitors, None)

        if not self._custom_mouse_injected:
            detected = detect_monitors()
            if detected:
                return (detected, None)

        if mouse is not None:
            size_fn = getattr(mouse, "size", None)
            if callable(size_fn):
                raw_size = size_fn()
                if isinstance(raw_size, (tuple, list)) and len(raw_size) >= 2:
                    return (None, (int(raw_size[0]), int(raw_size[1])))
                width = getattr(raw_size, "width", None)
                height = getattr(raw_size, "height", None)
                if width is not None and height is not None:
                    return (None, (int(width), int(height)))

        return (None, None)

    def start_bot(
        self,
        message_queue: queue.Queue[dict[str, Any]],
        config: dict[str, Any],
    ) -> None:
        """Start live painting or Dry-Run simulation in a daemon background thread.

        ``config`` is a plain dict snapshotted on the Tkinter main thread by
        ``ControlTab._execute_bot_start``. It contains every value the worker
        needs (limits, speeds, regions, pixel map, color map). The worker
        thread never reads CTk widgets / ``ctk.*Var`` — doing so from a
        background thread causes a hard Tcl/Tk deadlock.

        A previously stuck run (thread still alive) is superseded by a fresh
        generation token instead of being silently ignored, so the UI can always
        recover and retry.
        """
        if self.thread is not None and self.thread.is_alive():
            module_logger.warning(
                "BotWorker thread is still alive; superseding stuck run with a fresh one."
            )
            self._stop_event.set()

        self._cancel_watchdog()
        self._paint_mode = resolve_painting_mode(
            config.get("paint_mode", DEFAULT_PAINT_MODE_ID)
        )
        self._move_duration_s = self._paint_mode.move_duration_s
        # NOTE: mouse backend init/tuning is NOT done here (main thread).
        # ``import pyautogui`` and ``apply_painting_mode`` can block (first-use
        # backend init), which would freeze the Tkinter main thread — the UI
        # would stop responding to Stop and never reset. The worker thread
        # performs backend init + mode tuning before its first blocking call.

        self._generation += 1
        generation = self._generation
        # Reset ALL stop flags (stop_event, mouse_moved, stopped_by_user,
        # mouse-cancel baseline) so the new run starts clean and never
        # inherits a stale cancel from the previous emergency stop.
        self.reset_stop_state()
        self.is_running = True
        self._heartbeat("run starting", force=True)
        # Pixel-progress watchdog clock starts at launch (v1.0.35).
        self.last_pixel_progress_time = time.monotonic()
        self._last_progress_monotonic = time.monotonic()
        # The mouse-movement-cancel baseline is captured in the worker thread
        # (see _bot_worker), NOT here: self._get_mouse().position() is a
        # blocking call, and start_bot runs on the Tkinter main thread via
        # enable_start_button -> _execute_bot_start. A blocked position() would
        # freeze the UI (no "Analysis completed successfully", no bot start).
        # (reset_stop_state already set last_bot_mouse_pos = None.)
        self.thread = threading.Thread(
            target=self._bot_worker,
            args=(message_queue, config, generation),
            daemon=True,
        )
        self.thread.start()
        self._arm_watchdog(message_queue, generation)

    def _arm_watchdog(
        self, message_queue: queue.Queue[dict[str, Any]], generation: int
    ) -> None:
        """Force-stop the bot if no progress is made for BOT_STALL_SECONDS."""
        self._cancel_watchdog()
        self._watchdog = threading.Timer(
            BOT_STALL_SECONDS,
            self._watchdog_fire,
            args=(message_queue, generation),
        )
        self._watchdog.daemon = True
        self._watchdog.start()

    def _cancel_watchdog(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

    def _watchdog_fire(
        self, message_queue: queue.Queue[dict[str, Any]], generation: int
    ) -> None:
        """Watchdog callback: abort a run that has made no progress for the stall budget."""
        if not self.is_running or self._generation != generation:
            return
        elapsed = time.monotonic() - self._started_monotonic
        module_logger.error(
            "Bot made no progress for %.0fs (run elapsed %.0fs); forcing stop.",
            BOT_STALL_SECONDS,
            elapsed,
        )
        self.stopped_by_user = True
        self.is_running = False
        self._stop_event.set()
        message_queue.put(
            {
                "type": "bot_error",
                "error": (
                    f"Bot stalled (no progress for {BOT_STALL_SECONDS:.0f}s) "
                    "and was stopped."
                ),
                "generation": generation,
            }
        )

    def stop_bot(self) -> None:
        """Request immediate stop of the painting bot or Dry-Run simulation (Emergency Stop)."""
        self._cancel_watchdog()
        self.stopped_by_user = True
        self.is_running = False
        self._stop_event.set()

    def supersede(self) -> None:
        """Mark any currently-running bot run as superseded by a newer one.

        Bumps the generation token immediately (before a new run's worker
        thread is started) so that messages still being emitted by a
        slow/stuck previous run — e.g. a delayed ``bot_complete`` from its
        after-paint site-counter sync — are treated as stale by the main
        thread and cannot clear the pending state of the new run.
        """
        self._cancel_watchdog()
        self._generation += 1
        self._stop_event.set()

    def reset_stop_state(self) -> None:
        """Clear ALL stop flags so a new run starts from a clean slate.

        Called at the very start of a new run (before the worker thread is
        started and before reanalysis) so stale flags from a previous
        emergency stop (Stop button / ESC / mouse-move cancel) can never
        make the new run cancel itself instantly. ``start_bot`` also calls
        this right before spawning the thread; the control tab calls it at
        the beginning of ``_launch_run`` so the flags are clean even during
        the reanalysis window.
        """
        self._cancel_watchdog()
        self._stop_event.clear()
        self.mouse_moved = False
        self.stopped_by_user = False
        # Reset the mouse-cancel baseline so the new run captures a fresh
        # baseline inside its own paint loop (cancel disabled until then).
        self.last_bot_mouse_pos = None

    def _should_stop(self) -> bool:
        """Check whether execution was halted by Emergency Stop, flag, or superseded."""
        my_gen = getattr(self._tls, "generation", None)
        if my_gen is not None and self._generation != my_gen:
            return True
        return not self.is_running or self._stop_event.is_set()

    def _heartbeat(self, step: str, *, force: bool = False) -> None:
        """Publish liveness + the step about to run (GUI stall watchdog).

        Called immediately BEFORE every potentially blocking external call
        (mouse move/click/position, checkpoint flush, site-counter sync).
        Plain attribute writes are GIL-atomic; the GUI poll thread reads
        them without touching the worker's locks.

        Only the worker thread itself may publish (``force=True`` is used by
        ``start_bot`` on the main thread at launch): background threads that
        share this worker object (e.g. a site-counter sync) must not keep
        the heartbeat fresh / overwrite ``last_step`` while the paint loop
        is frozen — that masking is exactly what defeated the v1.0.34
        watchdog at 60% (user-reported).
        """
        if (
            not force
            and self.thread is not None
            and threading.current_thread() is not self.thread
        ):
            return
        self.last_step = step
        self.last_heartbeat = time.monotonic()

    def _note_progress(self) -> None:
        """Record that the bot made progress, resetting the stall watchdog.

        Called on every real painted/simulated pixel increment (and at each
        color-entry start), so it is the single source of truth for
        ``last_pixel_progress_time`` — background sync/queue events never
        touch it.
        """
        self._last_progress_monotonic = time.monotonic()
        self.last_pixel_progress_time = time.monotonic()
        self._heartbeat("painted pixel")

    def _sleep_interruptibly(self, duration_seconds: float) -> bool:
        """Wait up to ``duration_seconds``; return ``True`` immediately if stop was requested."""
        if duration_seconds <= 0:
            return self._should_stop()
        return self._stop_event.wait(timeout=duration_seconds)

    def _check_mouse_movement(self) -> bool:
        """Check if mouse has moved from last bot target position (user cancellation)."""
        if self.last_bot_mouse_pos is None:
            return False

        # position() is a blocking OS call made twice per pixel; bound it so
        # a frozen backend/OS call abandons within the timeout instead of
        # freezing the paint loop forever (the GUI poll watchdog reports
        # this exact step via last_step if it ever gets that far).
        self._heartbeat("mouse.position (movement check)")
        try:
            current_pos = _call_with_timeout(
                lambda: self._get_mouse().position(),
                timeout=MOUSE_CALL_TIMEOUT_SECONDS,
            )
        except TimeoutError as timeout_exc:
            self.logger.warning(
                "Mouse position() timed out during movement check "
                f"({timeout_exc}); assuming no user movement."
            )
            return False
        moved = (
            abs(current_pos.x - self.last_bot_mouse_pos.x) > MOUSE_CANCEL_THRESHOLD_PX
            or abs(current_pos.y - self.last_bot_mouse_pos.y)
            > MOUSE_CANCEL_THRESHOLD_PX
        )

        if moved and not self.mouse_moved:
            # Only set the cancel flags if THIS thread is still the active
            # run. A superseded/old worker thread lingering in the background
            # must never flip mouse_moved / is_running / stop_event for the
            # new run (it would make the new run cancel itself instantly).
            my_gen = getattr(self._tls, "generation", None)
            if my_gen is None or self._generation == my_gen:
                self.mouse_moved = True
                self.is_running = False
                self._stop_event.set()
                self.logger.info("User mouse movement detected - canceling bot")

        return moved

    def _ensure_mouse_baseline(self) -> None:
        """Read the mouse-movement-cancel baseline lazily, with a hard timeout.

        The baseline is read right before the first paint action (inside the
        paint loop) rather than at the very start of the worker thread: a
        blocking ``position()`` call before any visible log is the exact place
        the painting thread used to stall silently. If the read times out or
        fails, mouse-cancel is disabled (baseline stays ``None``) and painting
        proceeds — the stall is logged and bounded instead of hanging forever.
        """
        if self.last_bot_mouse_pos is not None:
            return
        try:
            _forced_log(module_logger, "reading mouse baseline position...")
            self._heartbeat("mouse.position (baseline)")
            pos = _call_with_timeout(
                self._get_mouse().position,
                timeout=MOUSE_CALL_TIMEOUT_SECONDS,
            )
            self.last_bot_mouse_pos = pos
            _forced_log(
                module_logger,
                f"mouse baseline position = ({pos.x}, {pos.y}).",
            )
        except TimeoutError as exc:
            _forced_log(
                module_logger,
                f"mouse baseline position() timed out: {exc}; "
                "disabling move-to-cancel for this run.",
            )
            self.last_bot_mouse_pos = None
        except Exception as exc:  # noqa: BLE001 - non-fatal: disable cancel
            _forced_log(
                module_logger,
                f"mouse baseline position() failed: {exc}; "
                "disabling move-to-cancel for this run.",
            )
            self.last_bot_mouse_pos = None

    def _sync_bot_mouse_pos(self, mouse: Any, x: int, y: int) -> None:
        """Record the ACTUAL cursor position as the movement-cancel baseline.

        Reads ``mouse.position()`` after a move so the cancellation check compares
        real-vs-real. Recording the *intended* ``(x, y)`` *before* ``moveTo`` made the
        bot's own movement look like a user move whenever the backend reported the
        cursor in a different coordinate space (multi-monitor offset, DPI rounding)
        or a ``moveTo`` call was swallowed — triggering a false
        "User mouse movement detected - canceling bot" cancel.
        """
        self._heartbeat("mouse.position (sync baseline)")
        try:
            pos = _call_with_timeout(
                lambda: mouse.position(),
                timeout=MOUSE_CALL_TIMEOUT_SECONDS,
            )
            self.last_bot_mouse_pos = types.SimpleNamespace(x=pos.x, y=pos.y)
            return
        except TimeoutError as timeout_exc:
            self.logger.warning(
                "Mouse position() timed out while syncing baseline "
                f"({timeout_exc}); falling back to the intended position."
            )
            self.last_bot_mouse_pos = types.SimpleNamespace(x=x, y=y)
        except Exception:  # noqa: BLE001 - backend unavailable; fall back to intended
            self.last_bot_mouse_pos = types.SimpleNamespace(x=x, y=y)

    def _bot_click(self, x: int, y: int) -> None:
        """Perform a click and record the real cursor position as the expected baseline.

        Uses an explicit ``moveTo`` + ``click`` sequence with ``_pause=False`` so
        PyAutoGUI does not add its default global ``PAUSE`` sleep after every
        call. The cursor movement duration follows the active painting mode.
        """
        mouse = self._get_mouse()

        move_fn = getattr(mouse, "moveTo", None)
        if callable(move_fn):

            def _move() -> None:
                try:
                    move_fn(x, y, duration=self._move_duration_s, _pause=False)  # type: ignore[misc]
                except TypeError:
                    move_fn(x, y)  # type: ignore[misc]

            # moveTo is a blocking OS/pyautogui call: run it in a bounded
            # daemon thread so a frozen call (observed mid-run at 63%) can
            # never freeze the paint loop forever.
            self._heartbeat("mouse.moveTo")
            try:
                _call_with_timeout(_move, timeout=MOUSE_CALL_TIMEOUT_SECONDS)
            except TimeoutError as timeout_exc:
                self.logger.warning(
                    "Mouse moveTo timed out "
                    f"({timeout_exc}); skipping click at ({x}, {y})."
                )
                return
            # moveTo happened: record the REAL cursor position so the bot's own
            # moveTo is never misread as a user move (coordinate-space mismatch,
            # DPI rounding, or a swallowed moveTo). See _sync_bot_mouse_pos.
            self._sync_bot_mouse_pos(mouse, x, y)
        else:
            # No moveTo available: record the intended target as the baseline.
            self.last_bot_mouse_pos = types.SimpleNamespace(x=x, y=y)

        click_fn = getattr(mouse, "click", None)
        if callable(click_fn):

            def _click() -> None:
                try:
                    click_fn(_pause=False)  # type: ignore[misc]
                except TypeError:
                    click_fn(x, y)  # type: ignore[misc]

            self._heartbeat("mouse.click")
            try:
                _call_with_timeout(_click, timeout=MOUSE_CALL_TIMEOUT_SECONDS)
            except TimeoutError as timeout_exc:
                self.logger.warning(
                    f"Mouse click timed out ({timeout_exc}); continuing."
                )

    def _bot_move(self, x: int, y: int) -> bool:
        """Move cursor to ``(x, y)`` WITHOUT clicking; return ``True`` if cursor was moved."""
        mouse = self._try_get_mouse_for_dry_run()
        if mouse is None:
            return False
        move_fn = getattr(mouse, "moveTo", None)
        if not callable(move_fn):
            return False

        def _move() -> None:
            try:
                move_fn(x, y, duration=self._move_duration_s, _pause=False)  # type: ignore[misc]
            except TypeError:
                move_fn(x, y)  # type: ignore[misc]

        # Bounded like the live-paint moveTo (see _bot_click).
        self._heartbeat("mouse.moveTo (dry-run)")
        try:
            _call_with_timeout(_move, timeout=MOUSE_CALL_TIMEOUT_SECONDS)
        except TimeoutError as timeout_exc:
            self.logger.warning(
                f"Dry-run mouse moveTo timed out ({timeout_exc}); skipping move."
            )
            return False
        # Record the REAL position after moving (see _sync_bot_mouse_pos).
        self._sync_bot_mouse_pos(mouse, x, y)
        return True

    def _flush_checkpoint(self, status: str) -> None:
        """Persist current session progress checkpoint if supported by data_manager."""
        save_fn = getattr(self.data_manager, "save_progress_checkpoint", None)
        if callable(save_fn):
            save_fn(status=status)

    def _run_dry_run_simulation(
        self,
        plan: PaintPlan,
        config: dict[str, Any],
        message_queue: queue.Queue[dict[str, Any]],
        generation: int,
    ) -> None:
        """Render visual diff map and trace planned palette/canvas targets without clicking."""
        # config takes priority; data_manager (pure data) is the fallback for
        # tests/callers that pass a minimal config.
        pixel_map = config.get("pixel_map")
        if pixel_map is None:
            pixel_map = getattr(self.data_manager, "pixel_map", None)
        pixel_size = config.get("pixel_size")
        if pixel_size is None:
            pixel_size = getattr(self.data_manager, "pixel_size", None)
        canvas_image_rgb = config.get("canvas_image_rgb")
        if canvas_image_rgb is None:
            canvas_image_rgb = getattr(self.data_manager, "canvas_image_rgb", None)
        diff_rgb = build_dry_run_diff_rgb(
            plan=plan,
            pixel_map=cast("Any", pixel_map),
            pixel_size=int(pixel_size or 10),
            canvas_image_rgb=canvas_image_rgb,
        )

        diff_output = config.get("diff_output_path") or DEFAULT_DRY_RUN_IMAGE
        saved_diff_path: str | None = None
        if diff_output:
            try:
                saved_diff_path = save_rgb_image(str(diff_output), diff_rgb)
            except OSError:
                module_logger.exception(
                    "Could not write Dry-Run diff image to %s; using in-memory preview.",
                    diff_output,
                )

        report = format_paint_plan_report(plan)
        total_simulated = 0

        try:
            for entry in plan.color_entries:
                if entry.planned_count <= 0:
                    continue
                if (
                    self._should_stop()
                    or total_simulated >= plan.total_planned_pixels
                    or self._check_mouse_movement()
                ):
                    break

                total_simulated = self._simulate_planned_entry(
                    entry=entry,
                    total_simulated=total_simulated,
                    total_planned=max(1, plan.total_planned_pixels),
                    delay_ms=get_effective_click_delay_ms(
                        self._paint_mode, plan.click_delay_ms
                    ),
                    message_queue=message_queue,
                    generation=generation,
                )
        except Exception as exc:
            if _is_failsafe_exception(exc):
                self.mouse_moved = True
                self.is_running = False
                self._stop_event.set()
                self.logger.warning(
                    "PyAutoGUI fail-safe triggered during Dry-Run - stopping cursor preview"
                )
            else:
                raise

        cancelled_by_mouse = self.mouse_moved
        stopped_user = self.stopped_by_user and not cancelled_by_mouse

        end_phase = "stopped" if (stopped_user or cancelled_by_mouse) else "after_paint"
        # Enqueue completion BEFORE the (best-effort, potentially slow)
        # site-counter sync so a hung capture/OCR call can never block the UI
        # from learning the dry-run finished and re-enabling the controls.
        message_queue.put(
            {
                "type": "dry_run_complete",
                "plan": plan,
                "report": report,
                "diff_image_path": saved_diff_path,
                "diff_image_rgb": diff_rgb,
                "simulated_pixels": total_simulated,
                "stopped_by_user": stopped_user,
                "cancelled_by_mouse": cancelled_by_mouse,
                "generation": generation,
            }
        )
        self._sync_site_counter(
            end_phase,
            message_queue,
            auto_sync_enabled=bool(config.get("auto_sync_site_limit", False)),
            generation=generation,
        )

        self.logger.info(
            f"Dry-run complete: traced {total_simulated}/{plan.total_planned_pixels} pixels "
            f"across {plan.active_color_switches} colors "
            f"(ETA {format_duration(plan.estimated_seconds)}, 0 mouse clicks)"
        )

    def _simulate_planned_entry(
        self,
        entry: ColorPlanEntry,
        total_simulated: int,
        total_planned: int,
        delay_ms: int,
        message_queue: queue.Queue[dict[str, Any]],
        generation: int,
    ) -> int:
        """Move cursor over a palette swatch and its planned canvas pixels with 0 clicks."""
        px, py = entry.swatch_point
        moved_palette = self._bot_move(px, py)
        if self._sleep_interruptibly(self._palette_switch_delay):
            return total_simulated
        if self._should_stop() or (moved_palette and self._check_mouse_movement()):
            return total_simulated

        progress_pct = (total_simulated / total_planned) * 100.0
        self._note_progress()
        message_queue.put(
            {
                "type": "progress",
                "progress": progress_pct,
                "status": (
                    f"Dry-Run (0 clicks): tracing {entry.color_name}... "
                    f"({total_simulated}/{total_planned})"
                ),
                "generation": generation,
            }
        )

        target_len = len(entry.targets)
        for pos_i, (_map_pos, (target_x, target_y)) in enumerate(entry.targets):
            if self._should_stop() or (
                self.last_bot_mouse_pos is not None and self._check_mouse_movement()
            ):
                break

            moved_pixel = self._bot_move(target_x, target_y)
            total_simulated += 1

            if (pos_i + 1) % PROGRESS_UPDATE_INTERVAL == 0 or pos_i == target_len - 1:
                pct = (total_simulated / total_planned) * 100.0
                self._note_progress()
                message_queue.put(
                    {
                        "type": "progress",
                        "progress": pct,
                        "status": (
                            f"Dry-Run (0 clicks): tracing {entry.color_name}... "
                            f"({total_simulated}/{total_planned})"
                        ),
                        "generation": generation,
                    }
                )

            if total_simulated >= total_planned:
                break

            if moved_pixel and self._check_mouse_movement():
                break

            if delay_ms > 0 and self._sleep_interruptibly(delay_ms / 1000.0):
                break

        return total_simulated

    def _bot_worker(
        self,
        message_queue: queue.Queue[dict[str, Any]],
        config: dict[str, Any],
        generation: int,
    ) -> None:
        """Execute Dry-Run simulation or live painting loop in a background thread.

        Every value is taken from the ``config`` dict snapshotted on the main
        thread — no CTk widget / ``ctk.*Var`` is touched here (that would deadlock
        Tcl/Tk). Each start step is force-logged to console + file so the exact
        blocking line is identifiable. The whole body is wrapped in
        ``try ... except BaseException`` with a traceback and a ``finally`` that
        enqueues a UI reset, so a hang/crash can never leave the UI stuck.
        """
        total_pixels_painted = 0
        is_dry_run = bool(config.get("dry_run", False))
        auto_sync_enabled = bool(config.get("auto_sync_site_limit", False))
        self._started_monotonic = time.monotonic()
        self._tls.generation = generation
        self._heartbeat("worker starting")
        try:
            _forced_log(
                module_logger,
                f"starting (dry_run={is_dry_run}, auto_sync={auto_sync_enabled}, "
                f"limit={config.get('pixel_limit')}).",
            )
            # Backend init + painting-mode tuning run on the worker thread, NOT
            # on the main thread: import pyautogui / apply_painting_mode can
            # block on first use and would freeze the Tkinter UI if done here.
            # Bounded by a hard timeout so a hung backend init is abandoned
            # with a visible error instead of stalling the worker silently.
            _forced_log(module_logger, "initializing mouse backend...")
            self._heartbeat("mouse backend init")
            try:
                _call_with_timeout(
                    self._apply_paint_mode_to_backend,
                    timeout=MOUSE_CALL_TIMEOUT_SECONDS,
                )
                _forced_log(module_logger, "mouse backend ready.")
            except TimeoutError as exc:
                self.logger.error(
                    f"Mouse backend init timed out: {exc}. "
                    "Painting cannot continue without a mouse backend."
                )
                message_queue.put(
                    {
                        "type": "bot_error",
                        "error": f"Mouse backend init timed out: {exc}",
                        "generation": generation,
                    }
                )
                return
            # The mouse-movement-cancel baseline is read lazily inside the paint
            # loop (see _ensure_mouse_baseline) — a blocking position() at the
            # very start of the worker, before any visible log, is the exact
            # place the painting thread used to stall. Reading it here with a
            # timeout + log makes the stall visible and bounded.
            _forced_log(module_logger, "before-paint site counter sync...")
            pre_reading = self._sync_site_counter(
                "before_paint",
                message_queue,
                auto_sync_enabled=auto_sync_enabled,
                generation=generation,
            )
            _forced_log(module_logger, "before-paint sync complete.")
            effective_limit = config.get("pixel_limit")
            manual_override = bool(config.get("manual_limit_override", False))

            if pre_reading is not None:
                if (
                    pre_reading.available <= 0
                    and not is_dry_run
                    and not manual_override
                ):
                    self.logger.warning(
                        f"Site pixel counter is 0/{pre_reading.maximum} "
                        f"({pre_reading.source_label}) — waiting for charges."
                    )
                    self._sync_site_counter(
                        "after_paint",
                        message_queue,
                        auto_sync_enabled=auto_sync_enabled,
                        generation=generation,
                    )
                    message_queue.put(
                        {
                            "type": "bot_complete",
                            "total_painted": 0,
                            "limit_reached": True,
                            "cancelled_by_mouse": False,
                            "stopped_by_user": False,
                            "generation": generation,
                        }
                    )
                    return

                if pre_reading.available > 0:
                    if manual_override and effective_limit is not None:
                        effective_limit = min(
                            int(effective_limit), pre_reading.effective_limit()
                        )
                    else:
                        effective_limit = pre_reading.effective_limit()
                elif manual_override and effective_limit is not None:
                    # Manual limit explicitly set: honor it even if the on-screen
                    # site counter reports 0 available (it may be a stale/misread
                    # reading). Without a manual override we refuse above.
                    self.logger.warning(
                        "Site pixel counter reports 0 available, but a manual "
                        "pixel limit is set — painting the manual limit anyway."
                    )

            monitors, screen_size = self._resolve_display_bounds(dry_run=is_dry_run)
            # Build a lightweight plan context from the config snapshot so the
            # worker never touches CTk widgets. config values take priority;
            # data_manager (pure data + lock, never CTk) is the fallback for
            # tests/callers that pass a minimal config.
            def _ctx_attr(name: str) -> Any:
                if name in config:
                    return config.get(name)
                return getattr(self.data_manager, name, None)

            plan_ctx = types.SimpleNamespace(
                canvas_region=_ctx_attr("canvas_region"),
                palette_region=_ctx_attr("palette_region"),
                pixel_map=_ctx_attr("pixel_map"),
                color_position_map=_ctx_attr("color_position_map"),
                canvas_scale=_ctx_attr("canvas_scale") or (1.0, 1.0),
                is_color_bought=lambda color: bool(
                    config.get("color_bought", {}).get(
                        str(color.get("id", color.get("name", ""))), False
                    )
                    or _data_manager_color_bought(self.data_manager, color)
                ),
            )
            _forced_log(
                module_logger,
                f"building paint plan (pixel_limit={effective_limit}, dry_run={is_dry_run})...",
            )
            plan = build_paint_plan(
                data_manager=plan_ctx,
                enabled_colors=config.get("enabled_colors", []),
                pixel_limit=effective_limit,
                tolerance=int(config.get("tolerance", 0)),
                click_delay_ms=int(config.get("delay", 0)),
                palette_switch_delay_s=self._palette_switch_delay,
                screen_size=screen_size,
                monitors=monitors,
            )
            _forced_log(
                module_logger,
                f"paint plan built: {len(plan.color_entries)} color entr(y/ies), "
                f"{plan.total_planned_pixels} planned pixel(s).",
            )

            # Apply the selected Painting Type INSIDE each color group: the
            # planner's palette-switch optimization (one swatch click per
            # color) is unchanged, only the per-color click sequence is
            # reordered. This single plan feeds live painting, the Dry-Run
            # simulation and Resume (the planner already excluded painted
            # positions), so all three honor the chosen order.
            paint_order_id = normalize_paint_order(config.get("paint_order"))
            if plan.color_entries:
                plan = apply_paint_order_to_plan(plan, paint_order_id)
                _forced_log(module_logger, f"paint order: {paint_order_id}.")
                self.logger.info(
                    f"Painting order: {resolve_paint_order(paint_order_id).name}"
                )

            if (
                not plan.color_entries
                and plan.skipped_unbought_colors
                and len(plan.skipped_unbought_colors)
                == len(config.get("enabled_colors", []))
            ):
                self.logger.warning(
                    "No available colors to paint: all enabled colors are unbought premium colors."
                )

            if is_dry_run:
                self._run_dry_run_simulation(
                    plan=plan,
                    config=config,
                    message_queue=message_queue,
                    generation=generation,
                )
                return

            self.logger.bot_start(plan.pixel_limit)
            _forced_log(
                module_logger,
                f"painting mode: {self._paint_mode.name} "
                f"(move duration {self._move_duration_s:.2f}s, "
                f"click delay {get_effective_click_delay_ms(self._paint_mode, plan.click_delay_ms)}ms)",
            )

            # Expose thread-safe progress state for the UI poll timer. The
            # UI reads painted_count/total_to_paint on its own 100-150ms timer
            # instead of being spammed with per-pixel after(0) calls.
            self.total_to_paint = max(1, int(plan.pixel_limit))
            self.painted_count = 0

            # Capture the mouse-movement-cancel baseline lazily, right before
            # the first paint action, with a hard timeout + log. This is the
            # exact call that used to stall the worker before any visible log.
            self._ensure_mouse_baseline()

            for entry in plan.color_entries:
                if entry.planned_count <= 0:
                    continue
                if (
                    self._should_stop()
                    or total_pixels_painted >= plan.pixel_limit
                    or self._check_mouse_movement()
                ):
                    break

                total_pixels_painted = self._paint_planned_entry(
                    entry=entry,
                    total_pixels_painted=total_pixels_painted,
                    pixel_limit=plan.pixel_limit,
                    delay_ms=plan.click_delay_ms,
                    message_queue=message_queue,
                    generation=generation,
                )

            limit_reached = total_pixels_painted >= plan.pixel_limit
            cancelled_by_mouse = self.mouse_moved
            stopped_user = self.stopped_by_user and not cancelled_by_mouse

            if total_pixels_painted > 0:
                if cancelled_by_mouse:
                    checkpoint_status = "canceled_by_mouse"
                elif stopped_user:
                    checkpoint_status = "stopped_by_user"
                elif limit_reached:
                    checkpoint_status = "limit_reached"
                else:
                    checkpoint_status = "completed"
            else:
                checkpoint_status = "completed"

            end_phase = (
                "stopped" if (stopped_user or cancelled_by_mouse) else "after_paint"
            )
            # Every loop exit must name its exact reason in the Log
            # (v1.0.35): pixel limit, site charge exhausted is reported via
            # the pre-paint sync branch, mouse cancel, user Stop, supersede,
            # nothing planned, or normal completion. A silent exit here is
            # what left the UI frozen at 60% with no explanation.
            if cancelled_by_mouse:
                exit_reason = "cancelled by mouse movement"
            elif stopped_user:
                exit_reason = "stopped by user"
            elif self._generation != generation:
                exit_reason = "superseded by a new run"
            elif limit_reached:
                exit_reason = "pixel limit reached"
            elif plan.total_planned_pixels <= 0 or total_pixels_painted <= 0:
                exit_reason = "nothing to paint (no planned pixels)"
            else:
                exit_reason = "all planned pixels painted"
            finish_msg = (
                f"Painting finished: {exit_reason} "
                f"(painted={total_pixels_painted}/{plan.pixel_limit})"
            )
            if cancelled_by_mouse or stopped_user or self._generation != generation:
                self.logger.warning(finish_msg)
            else:
                self.logger.info(finish_msg)
            # Enqueue completion FIRST — before any best-effort, potentially
            # slow disk work (checkpoint flush) or site-counter sync. A hung
            # fsync (AV scan, slow/synced volume) or a hung capture/OCR call
            # must never block the UI from learning the run finished and
            # re-enabling the Start button — otherwise painting appears to
            # complete but the app cannot be restarted (is_running stays True,
            # Start disabled, and the next run never starts).
            message_queue.put(
                {
                    "type": "bot_complete",
                    "total_painted": total_pixels_painted,
                    "limit_reached": limit_reached,
                    "cancelled_by_mouse": cancelled_by_mouse,
                    "stopped_by_user": stopped_user,
                    "generation": generation,
                }
            )
            # The painting loop is done — cancel the stall watchdog now so a
            # hung best-effort disk flush / site-counter sync below cannot
            # trigger a spurious "Bot stalled" bot_error after the run already
            # completed and delivered bot_complete.
            self._cancel_watchdog()
            # Best-effort checkpoint flush AFTER completion is delivered.
            # Bounded by a hard timeout: the watchdog is already cancelled, so
            # an unbounded fsync (AV scan, slow/synced volume) would keep the
            # worker thread alive forever and it would never reach the
            # ``finally`` block / enqueue the guaranteed UI reset.
            if total_pixels_painted > 0:
                try:
                    _call_with_timeout(
                        lambda: self._flush_checkpoint(checkpoint_status),
                        timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                    )
                except TimeoutError as exc:
                    self.logger.warning(
                        "Checkpoint flush after painting timed out "
                        f"({exc}); continuing to site-counter sync."
                    )
            # Best-effort site-counter sync, also bounded so a stalled
            # capture/OCR cannot keep the worker thread alive past the
            # completion message.
            try:
                _call_with_timeout(
                    lambda: self._sync_site_counter(
                        end_phase,
                        message_queue,
                        auto_sync_enabled=auto_sync_enabled,
                        generation=generation,
                    ),
                    timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                )
            except TimeoutError as exc:
                self.logger.warning(
                    "Site-counter sync after painting timed out "
                    f"({exc}); the run is already complete."
                )
            _forced_log(module_logger, "[DEBUG] Loop finished")
            # Also route the marker through the PlaceBotLogger GUI callback:
            # _forced_log writes to print + the stdlib "core.bot_worker"
            # logger, which never reaches the on-screen Log widget queue.
            self.logger.info("[DEBUG] Loop finished")

        except BaseException as exc:  # noqa: BLE001 - catch everything incl. SystemExit
            # Catch BaseException so even non-Exception crashes (e.g. a Tcl
            # abort) are reported with a full traceback instead of vanishing
            # silently and leaving the UI stuck on "Painting...".
            tb = traceback.format_exc()
            _forced_log(module_logger, f"unhandled error in BotWorker:\n{tb}")
            self.logger.error(f"BotWorker crashed: {exc}")
            if _is_failsafe_exception(exc):
                self.mouse_moved = True
                self.is_running = False
                self._stop_event.set()
                self.logger.warning(
                    "PyAutoGUI fail-safe triggered - emergency stopping bot"
                )
                # Enqueue completion BEFORE any best-effort disk work (checkpoint
                # flush) or site-counter sync (see normal-path comment) so a
                # hung fsync/capture cannot block restart.
                message_queue.put(
                    {
                        "type": "bot_complete",
                        "total_painted": total_pixels_painted,
                        "limit_reached": False,
                        "cancelled_by_mouse": True,
                        "stopped_by_user": False,
                        "generation": generation,
                    }
                )
                if total_pixels_painted > 0:
                    try:
                        _call_with_timeout(
                            lambda: self._flush_checkpoint("canceled_by_mouse"),
                            timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                        )
                    except TimeoutError as timeout_exc:
                        self.logger.warning(
                            "Checkpoint flush after fail-safe timed out "
                            f"({timeout_exc}); the run is already complete."
                        )
                try:
                    _call_with_timeout(
                        lambda: self._sync_site_counter(
                            "stopped",
                            message_queue,
                            auto_sync_enabled=auto_sync_enabled,
                            generation=generation,
                        ),
                        timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                    )
                except TimeoutError as timeout_exc:
                    self.logger.warning(
                        "Site-counter sync after fail-safe timed out "
                        f"({timeout_exc}); the run is already complete."
                    )
            else:
                message_queue.put(
                    {
                        "type": "bot_error",
                        "error": f"{exc}\n{tb}",
                        "generation": generation,
                    }
                )
                if total_pixels_painted > 0:
                    try:
                        _call_with_timeout(
                            lambda: self._flush_checkpoint("error"),
                            timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                        )
                    except TimeoutError as timeout_exc:
                        self.logger.warning(
                            "Checkpoint flush after error timed out "
                            f"({timeout_exc}); the run already reported its error."
                        )
        finally:
            _forced_log(module_logger, "[DEBUG] Entering finally")
            # Route the marker to the GUI Log as well (see Loop finished note).
            self.logger.info("[DEBUG] Entering finally")
            # Guaranteed cleanup: cancel the watchdog and reset ALL run flags
            # so a finished run (limit reached, all pixels done, or cancelled
            # by mouse / ESC) never keeps the UI blocked. Clearing stop_event
            # here means a subsequent Start starts from a clean slate instead
            # of inheriting a stale cancel. Capture the completion outcome
            # BEFORE clearing so the safety-net message can carry it.
            self._cancel_watchdog()
            cancelled = self.mouse_moved
            stopped = self.stopped_by_user
            self.is_running = False
            self.stopped_by_user = False
            self.mouse_moved = False
            self._stop_event.clear()
            # If this generation is still the active one, enqueue a UI reset
            # so the Start / Resume / Dry Run buttons and progress bar are
            # restored even if the worker was killed by a BaseException /
            # hang. The actual button re-enabling happens on the Tkinter main
            # thread via the queue handlers.
            if self._generation == generation:
                message_queue.put(
                    {
                        "type": "bot_worker_finished",
                        "generation": generation,
                        "total_painted": total_pixels_painted,
                        "cancelled_by_mouse": cancelled,
                        "stopped_by_user": stopped,
                    }
                )

    def _paint_planned_entry(
        self,
        entry: ColorPlanEntry,
        total_pixels_painted: int,
        pixel_limit: int,
        delay_ms: int,
        message_queue: queue.Queue[dict[str, Any]],
        generation: int,
    ) -> int:
        """Select a palette swatch and click all planned canvas coordinates for one color.

        Per-pixel work is kept minimal: the worker only updates the
        thread-safe ``painted_count`` (read by the UI poll timer) and logs /
        enqueues a progress message every ``PER_PIXEL_LOG_INTERVAL`` pixels.
        The stop event is checked before every action so Emergency Stop and
        ESC interrupt the run instantly.
        """
        px, py = entry.swatch_point
        self.current_color_name = entry.color_name
        _forced_log(
            module_logger,
            f"painting {entry.color_name} (swatch at ({px}, {py}), "
            f"{len(entry.targets)} pixel(s) planned).",
        )
        _forced_log(
            module_logger,
            f"selecting palette color (clicking swatch at ({px}, {py}))...",
        )
        self._bot_click(px, py)
        _forced_log(module_logger, "palette swatch clicked.")

        if self._sleep_interruptibly(self._palette_switch_delay):
            return total_pixels_painted
        if self._should_stop() or self._check_mouse_movement():
            return total_pixels_painted

        effective_delay_ms = get_effective_click_delay_ms(
            self._paint_mode, delay_ms
        )

        # Initial progress + status for this color entry.
        progress = (total_pixels_painted / pixel_limit) * 100
        self._note_progress()
        message_queue.put(
            {
                "type": "progress",
                "progress": progress,
                "status": (
                    f"Painting {entry.color_name}... "
                    f"({total_pixels_painted}/{pixel_limit})"
                ),
                "generation": generation,
            }
        )

        record_fn = getattr(self.data_manager, "record_painted_pixel", None)
        target_bgr = (entry.rgb[2], entry.rgb[1], entry.rgb[0])
        target_len = len(entry.targets)
        for pos_i, (map_pos, (click_x, click_y)) in enumerate(entry.targets):
            # Check stop BEFORE every action so Stop/ESC interrupts instantly.
            if self._should_stop() or self._check_mouse_movement():
                break

            self._bot_click(click_x, click_y)
            self._heartbeat("record painted pixel")
            if callable(record_fn):
                record_fn(map_pos, target_bgr)
            total_pixels_painted += 1
            # Thread-safe progress state for the UI poll timer (no per-pixel
            # after(0) spam). GIL-atomic int assignment.
            self.painted_count = total_pixels_painted
            self._note_progress()

            # Throttled per-pixel logging + progress message (every N pixels)
            # to avoid flooding file/console I/O and the message queue.
            if (pos_i + 1) % PER_PIXEL_LOG_INTERVAL == 0 or pos_i == target_len - 1:
                self._heartbeat("progress log")
                _forced_log(
                    module_logger,
                    f"painted pixel {pos_i + 1} ({total_pixels_painted}/{pixel_limit}).",
                )
                pct = (total_pixels_painted / pixel_limit) * 100
                message_queue.put(
                    {
                        "type": "progress",
                        "progress": pct,
                        "status": (
                            f"Painting {entry.color_name}... "
                            f"({total_pixels_painted}/{pixel_limit})"
                        ),
                        "generation": generation,
                    }
                )
                self.logger.bot_progress(
                    total_pixels_painted, pixel_limit, entry.color_name
                )

            if total_pixels_painted % CHECKPOINT_INTERVAL_PIXELS == 0:
                # Bounded in-loop checkpoint flush: an unbounded fsync here
                # (AV lock, slow/synced volume) stalls the paint loop AFTER
                # painted_count was already updated, so the UI would sit at
                # that percentage (possibly 100%) forever — never reaching the
                # loop-exit path, bot_complete, or the finally reset.
                self._heartbeat("checkpoint flush")
                try:
                    _call_with_timeout(
                        lambda: self._flush_checkpoint("in_progress"),
                        timeout=POST_LOOP_BEST_EFFORT_TIMEOUT_S,
                    )
                except TimeoutError as timeout_exc:
                    self.logger.warning(
                        "In-progress checkpoint flush timed out "
                        f"({timeout_exc}); continuing to paint."
                    )

            if total_pixels_painted >= pixel_limit:
                break

            if self._check_mouse_movement():
                break

            if effective_delay_ms > 0 and self._sleep_interruptibly(
                effective_delay_ms / 1000.0
            ):
                break

        return total_pixels_painted
