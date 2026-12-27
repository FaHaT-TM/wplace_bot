"""Background worker for automated pixel painting and cursor-tracing Dry-Run simulation."""

from __future__ import annotations

import logging
import queue
import threading
import time
import types
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from .image_io import save_rgb_image
from .logger import get_logger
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

MOUSE_CANCEL_THRESHOLD_PX: int = 10
PALETTE_SWITCH_DELAY_SECONDS: float = 0.2
PROGRESS_UPDATE_INTERVAL: int = 10
BOT_STALL_SECONDS: float = 90.0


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
        # Monotonic generation token: bumped on every start so a stuck
        # previous run can be superseded instead of silently blocking the UI.
        self._generation: int = 0
        self._started_monotonic: float = 0.0
        self._last_progress_monotonic: float = 0.0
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
        enabled_colors: list[dict[str, Any]],
        settings: dict[str, Any],
    ) -> None:
        """Start live painting or Dry-Run simulation in a daemon background thread.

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
            settings.get("paint_mode", DEFAULT_PAINT_MODE_ID)
        )
        self._move_duration_s = self._paint_mode.move_duration_s
        # NOTE: mouse backend init/tuning is NOT done here (main thread).
        # ``import pyautogui`` and ``apply_painting_mode`` can block (first-use
        # backend init), which would freeze the Tkinter main thread — the UI
        # would stop responding to Stop and never reset. The worker thread
        # performs backend init + mode tuning before its first blocking call.

        self._generation += 1
        generation = self._generation
        self._stop_event.clear()
        self.is_running = True
        self.stopped_by_user = False
        self.mouse_moved = False
        self._last_progress_monotonic = time.monotonic()
        # The mouse-movement-cancel baseline is captured in the worker thread
        # (see _bot_worker), NOT here: self._get_mouse().position() is a
        # blocking call, and start_bot runs on the Tkinter main thread via
        # enable_start_button -> _execute_bot_start. A blocked position() would
        # freeze the UI (no "Analysis completed successfully", no bot start).
        self.last_bot_mouse_pos = None
        self.thread = threading.Thread(
            target=self._bot_worker,
            args=(message_queue, enabled_colors, settings, generation),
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

    def _should_stop(self) -> bool:
        """Check whether execution was halted by Emergency Stop, flag, or superseded."""
        my_gen = getattr(self._tls, "generation", None)
        if my_gen is not None and self._generation != my_gen:
            return True
        return not self.is_running or self._stop_event.is_set()

    def _note_progress(self) -> None:
        """Record that the bot made progress, resetting the stall watchdog."""
        self._last_progress_monotonic = time.monotonic()

    def _sleep_interruptibly(self, duration_seconds: float) -> bool:
        """Wait up to ``duration_seconds``; return ``True`` immediately if stop was requested."""
        if duration_seconds <= 0:
            return self._should_stop()
        return self._stop_event.wait(timeout=duration_seconds)

    def _check_mouse_movement(self) -> bool:
        """Check if mouse has moved from last bot target position (user cancellation)."""
        if self.last_bot_mouse_pos is None:
            return False

        current_pos = self._get_mouse().position()
        moved = (
            abs(current_pos.x - self.last_bot_mouse_pos.x) > MOUSE_CANCEL_THRESHOLD_PX
            or abs(current_pos.y - self.last_bot_mouse_pos.y)
            > MOUSE_CANCEL_THRESHOLD_PX
        )

        if moved and not self.mouse_moved:
            self.mouse_moved = True
            self.is_running = False
            self._stop_event.set()
            self.logger.info("User mouse movement detected - canceling bot")

        return moved

    def _sync_bot_mouse_pos(self, mouse: Any, x: int, y: int) -> None:
        """Record the ACTUAL cursor position as the movement-cancel baseline.

        Reads ``mouse.position()`` after a move so the cancellation check compares
        real-vs-real. Recording the *intended* ``(x, y)`` *before* ``moveTo`` made the
        bot's own movement look like a user move whenever the backend reported the
        cursor in a different coordinate space (multi-monitor offset, DPI rounding)
        or a ``moveTo`` call was swallowed — triggering a false
        "User mouse movement detected - canceling bot" cancel.
        """
        try:
            pos = mouse.position()
            self.last_bot_mouse_pos = types.SimpleNamespace(x=pos.x, y=pos.y)
            return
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
            try:
                move_fn(x, y, duration=self._move_duration_s, _pause=False)
            except TypeError:
                move_fn(x, y)
            # moveTo happened: record the REAL cursor position so the bot's own
            # moveTo is never misread as a user move (coordinate-space mismatch,
            # DPI rounding, or a swallowed moveTo). See _sync_bot_mouse_pos.
            self._sync_bot_mouse_pos(mouse, x, y)
        else:
            # No moveTo available: record the intended target as the baseline.
            self.last_bot_mouse_pos = types.SimpleNamespace(x=x, y=y)

        click_fn = getattr(mouse, "click", None)
        if callable(click_fn):
            try:
                click_fn(_pause=False)
            except TypeError:
                click_fn(x, y)

    def _bot_move(self, x: int, y: int) -> bool:
        """Move cursor to ``(x, y)`` WITHOUT clicking; return ``True`` if cursor was moved."""
        mouse = self._try_get_mouse_for_dry_run()
        if mouse is None:
            return False
        move_fn = getattr(mouse, "moveTo", None)
        if not callable(move_fn):
            return False

        try:
            move_fn(x, y, duration=self._move_duration_s, _pause=False)
        except TypeError:
            move_fn(x, y)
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
        settings: dict[str, Any],
        message_queue: queue.Queue[dict[str, Any]],
        generation: int,
    ) -> None:
        """Render visual diff map and trace planned palette/canvas targets without clicking."""
        diff_rgb = build_dry_run_diff_rgb(
            plan=plan,
            pixel_map=self.data_manager.pixel_map,
            pixel_size=int(self.data_manager.pixel_size or 10),
            canvas_image_rgb=getattr(self.data_manager, "canvas_image_rgb", None),
        )

        diff_output = settings.get("diff_output_path", DEFAULT_DRY_RUN_IMAGE)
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
            auto_sync_enabled=bool(settings.get("auto_sync_site_limit", False)),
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
        enabled_colors: list[dict[str, Any]],
        settings: dict[str, Any],
        generation: int,
    ) -> None:
        """Execute Dry-Run simulation or live painting loop in a background thread."""
        total_pixels_painted = 0
        is_dry_run = bool(settings.get("dry_run", False))
        auto_sync_enabled = bool(settings.get("auto_sync_site_limit", False))
        self._started_monotonic = time.monotonic()
        self._tls.generation = generation
        try:
            module_logger.info(
                "BotWorker: starting (dry_run=%s, auto_sync=%s, limit=%s).",
                is_dry_run,
                auto_sync_enabled,
                settings.get("pixel_limit"),
            )
            # Backend init + painting-mode tuning run on the worker thread, NOT
            # on the main thread: import pyautogui / apply_painting_mode can
            # block on first use and would freeze the Tkinter UI if done here.
            module_logger.info("BotWorker: initializing mouse backend...")
            self._apply_paint_mode_to_backend()
            module_logger.info("BotWorker: mouse backend ready.")
            # Capture the mouse-movement-cancel baseline here (worker thread)
            # rather than in start_bot (main thread): position() is blocking
            # and must not run on the Tkinter main thread.
            if not is_dry_run:
                module_logger.info("BotWorker: reading initial mouse position...")
                self.last_bot_mouse_pos = self._get_mouse().position()
                module_logger.info(
                    "BotWorker: initial mouse position = (%s, %s).",
                    self.last_bot_mouse_pos.x,
                    self.last_bot_mouse_pos.y,
                )
            module_logger.info("BotWorker: before-paint site counter sync...")
            pre_reading = self._sync_site_counter(
                "before_paint",
                message_queue,
                auto_sync_enabled=auto_sync_enabled,
                generation=generation,
            )
            module_logger.info("BotWorker: before-paint sync complete.")
            effective_limit = settings.get("pixel_limit")
            manual_override = bool(settings.get("manual_limit_override", False))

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
            module_logger.info(
                "Building paint plan (pixel_limit=%s, dry_run=%s)...",
                effective_limit,
                is_dry_run,
            )
            plan = build_paint_plan(
                data_manager=self.data_manager,
                enabled_colors=enabled_colors,
                pixel_limit=effective_limit,
                tolerance=int(settings["tolerance"]),
                click_delay_ms=int(settings["delay"]),
                palette_switch_delay_s=self._palette_switch_delay,
                screen_size=screen_size,
                monitors=monitors,
            )
            module_logger.info(
                "Paint plan built: %d color entr(y/ies), %d planned pixel(s).",
                len(plan.color_entries),
                plan.total_planned_pixels,
            )

            if (
                not plan.color_entries
                and plan.skipped_unbought_colors
                and len(plan.skipped_unbought_colors) == len(enabled_colors)
            ):
                self.logger.warning(
                    "No available colors to paint: all enabled colors are unbought premium colors."
                )

            if is_dry_run:
                self._run_dry_run_simulation(
                    plan=plan,
                    settings=settings,
                    message_queue=message_queue,
                    generation=generation,
                )
                return

            self.logger.bot_start(plan.pixel_limit)
            self.logger.info(
                f"Painting mode: {self._paint_mode.name} "
                f"(move duration {self._move_duration_s:.2f}s, "
                f"click delay {get_effective_click_delay_ms(self._paint_mode, plan.click_delay_ms)}ms)"
            )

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
            if total_pixels_painted > 0:
                self._flush_checkpoint(checkpoint_status)
            self._sync_site_counter(
                end_phase,
                message_queue,
                auto_sync_enabled=auto_sync_enabled,
                generation=generation,
            )

        except Exception as exc:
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
                    self._flush_checkpoint("canceled_by_mouse")
                self._sync_site_counter(
                    "stopped",
                    message_queue,
                    auto_sync_enabled=auto_sync_enabled,
                    generation=generation,
                )
            else:
                module_logger.exception("Unhandled error in BotWorker")
                message_queue.put(
                    {"type": "bot_error", "error": str(exc), "generation": generation}
                )
                if total_pixels_painted > 0:
                    self._flush_checkpoint("error")
        finally:
            self._cancel_watchdog()
            if self._generation == generation:
                self.is_running = False

    def _paint_planned_entry(
        self,
        entry: ColorPlanEntry,
        total_pixels_painted: int,
        pixel_limit: int,
        delay_ms: int,
        message_queue: queue.Queue[dict[str, Any]],
        generation: int,
    ) -> int:
        """Select a palette swatch and click all planned canvas coordinates for one color."""
        px, py = entry.swatch_point
        module_logger.info(
            "BotWorker: painting %s (swatch at (%d, %d), %d pixel(s) planned).",
            entry.color_name,
            px,
            py,
            len(entry.targets),
        )
        module_logger.info(
            "BotWorker: selecting palette color (clicking swatch at (%d, %d))...",
            px,
            py,
        )
        self._bot_click(px, py)
        module_logger.info("BotWorker: palette swatch clicked.")

        if self._sleep_interruptibly(self._palette_switch_delay):
            return total_pixels_painted
        if self._should_stop() or self._check_mouse_movement():
            return total_pixels_painted

        effective_delay_ms = get_effective_click_delay_ms(
            self._paint_mode, delay_ms
        )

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
            if self._should_stop() or self._check_mouse_movement():
                break

            module_logger.info(
                "BotWorker: clicking canvas pixel %d at (%d, %d)...",
                pos_i + 1,
                click_x,
                click_y,
            )
            self._bot_click(click_x, click_y)
            if callable(record_fn):
                record_fn(map_pos, target_bgr)
            total_pixels_painted += 1
            module_logger.info(
                "BotWorker: painted pixel %d (%d/%d).",
                pos_i + 1,
                total_pixels_painted,
                pixel_limit,
            )

            if total_pixels_painted % CHECKPOINT_INTERVAL_PIXELS == 0:
                self._flush_checkpoint("in_progress")

            if (pos_i + 1) % PROGRESS_UPDATE_INTERVAL == 0 or pos_i == target_len - 1:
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
                self.logger.bot_progress(
                    total_pixels_painted, pixel_limit, entry.color_name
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
