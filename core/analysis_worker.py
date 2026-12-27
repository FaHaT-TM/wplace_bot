"""Background worker for canvas and palette analysis across single or multiple monitors."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Sequence
from typing import Any

from .exceptions import PaletteDetectionError, RegionError
from .logger import get_logger
from .screen_capture import (
    MonitorInfo,
    PyAutoGUIScreenCapturer,
    ScreenCapturer,
    compute_region_scale,
    find_monitors_for_region,
    format_monitor_summary,
    get_screen,
    validate_region,
)
from .session_progress import clear_session_progress

module_logger = logging.getLogger(__name__)

MAX_ANALYSIS_SECONDS: float = 120.0
_WATCHDOG_TICK_SECONDS: float = 1.0


class AnalysisWorker:
    """Handles canvas and palette analysis in a separate background thread."""

    def __init__(
        self,
        data_manager: Any,
        screen_capturer: ScreenCapturer | None = None,
    ) -> None:
        """Initialize the analysis worker.

        Args:
            data_manager: Shared application data manager holding regions and palette data.
            screen_capturer: Optional screen capture provider for testing or custom backends.
        """
        self.data_manager = data_manager
        self._screen_capturer = screen_capturer
        self.thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.is_running: bool = False
        # Monotonic generation token: bumped on every start so a stuck
        # previous run can be superseded instead of silently blocking the UI.
        self._generation: int = 0
        self._started_monotonic: float = 0.0
        self._watchdog: threading.Timer | None = None
        self.logger = get_logger()

    def _resolve_display_bounds(
        self, capturer: ScreenCapturer
    ) -> tuple[Sequence[MonitorInfo] | None, tuple[int, int] | None]:
        """Resolve active multi-monitor topology or single-screen size from ``capturer``."""
        monitors_fn = getattr(capturer, "monitors", None)
        if callable(monitors_fn):
            monitors = monitors_fn()
            if monitors:
                return (monitors, None)
        return (None, capturer.screen_size())

    def start_analysis(self, message_queue: queue.Queue[dict[str, Any]]) -> None:
        """Start analysis in a separate daemon thread if not already running.

        A previously stuck run (thread still alive) is superseded by a fresh
        generation token instead of being silently ignored, so the UI can always
        recover and retry.
        """
        if self.thread is not None and self.thread.is_alive():
            module_logger.warning(
                "Analysis thread is still alive; superseding stuck run with a fresh one."
            )
            self._stop_event.set()

        self._cancel_watchdog()
        self._generation += 1
        generation = self._generation
        self._stop_event.clear()
        self.is_running = True
        self._started_monotonic = time.monotonic()
        self.thread = threading.Thread(
            target=self._analyze_worker,
            args=(message_queue, generation),
            daemon=True,
        )
        self.thread.start()
        self._arm_watchdog(message_queue, generation)

    def _arm_watchdog(
        self, message_queue: queue.Queue[dict[str, Any]], generation: int
    ) -> None:
        """Force-stop analysis if it exceeds MAX_ANALYSIS_SECONDS without finishing."""
        self._cancel_watchdog()
        self._watchdog = threading.Timer(
            MAX_ANALYSIS_SECONDS,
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
        """Watchdog callback: abort a run that exceeded the analysis time budget."""
        if not self.is_running or self._generation != generation:
            return
        module_logger.error(
            "Analysis exceeded %.0fs time budget; forcing stop.", MAX_ANALYSIS_SECONDS
        )
        self.is_running = False
        self._stop_event.set()
        message_queue.put(
            {
                "type": "analysis_error",
                "error": f"Analysis timed out after {MAX_ANALYSIS_SECONDS:.0f}s and was stopped.",
                "generation": generation,
            }
        )

    def stop_analysis(self) -> None:
        """Signal the running analysis worker to abort."""
        self._cancel_watchdog()
        self.is_running = False
        self._stop_event.set()

    def _aborted(self, generation: int) -> bool:
        """Return True if the run was stopped or superseded by a newer generation."""
        return self._stop_event.is_set() or self._generation != generation

    def _emit_analysis_error(
        self, message_queue: queue.Queue[dict[str, Any]], generation: int, error: str
    ) -> None:
        """Enqueue an ``analysis_error`` for ``generation`` unless already aborted."""
        if not self._aborted(generation):
            message_queue.put(
                {"type": "analysis_error", "error": error, "generation": generation}
            )

    def _analyze_worker(
        self, message_queue: queue.Queue[dict[str, Any]], generation: int
    ) -> None:
        """Execute screenshot capture and CV analysis in background thread."""
        deadline = time.monotonic() + MAX_ANALYSIS_SECONDS
        try:
            if not self.data_manager.has_regions():
                raise RegionError(
                    "Canvas and palette regions must be selected before analysis."
                )

            if not getattr(self.data_manager, "color_palette", None):
                raise PaletteDetectionError(
                    "Color palette definitions are empty; check colors.json."
                )

            active_capturer: ScreenCapturer = (
                self._screen_capturer
                if self._screen_capturer is not None
                else PyAutoGUIScreenCapturer()
            )
            monitors, screen_size = self._resolve_display_bounds(active_capturer)

            palette_region = validate_region(
                self.data_manager.palette_region,
                name="Palette region",
                screen_size=screen_size,
                monitors=monitors,
            )
            canvas_region = validate_region(
                self.data_manager.canvas_region,
                name="Canvas region",
                screen_size=screen_size,
                monitors=monitors,
            )

            if monitors:
                for label, reg in (
                    ("Palette region", palette_region),
                    ("Canvas region", canvas_region),
                ):
                    matched_mons = find_monitors_for_region(reg, monitors)
                    if len(matched_mons) > 1:
                        summary = format_monitor_summary(reg, monitors)
                        self.logger.warning(
                            f"{label} spans multiple displays ({summary}); "
                            "ensure display scaling is identical across those monitors."
                        )

            import cv2

            from core import (
                build_pixel_map,
                detect_palette_colors,
                estimate_pixel_size,
                get_preview_positions_from_estimation,
                save_palette_debug_image,
            )

            palette_img_rgb = get_screen(
                palette_region, capturer=active_capturer
            )
            self.logger.info("Analysis: captured palette region.")
            if self._aborted(generation) or time.monotonic() > deadline:
                return

            canvas_img_rgb = get_screen(
                canvas_region, capturer=active_capturer
            )
            self.logger.info("Analysis: captured canvas region.")
            if self._aborted(generation) or time.monotonic() > deadline:
                return

            canvas_scale = compute_region_scale(canvas_img_rgb.shape, canvas_region)
            canvas_img_bgr = cv2.cvtColor(canvas_img_rgb, cv2.COLOR_RGB2BGR)

            self.logger.info("Analysis: estimating pixel size...")
            pixel_size = estimate_pixel_size(canvas_img_bgr)
            self.logger.debug(f"Estimated pixel size: {pixel_size}x{pixel_size}")
            if self._aborted(generation) or time.monotonic() > deadline:
                return

            self.logger.info("Analysis: building pixel map...")
            preview_positions = get_preview_positions_from_estimation(
                canvas_img_bgr, pixel_size
            )
            pixel_map = build_pixel_map(canvas_img_bgr, pixel_size, preview_positions)
            self.logger.debug(f"Built pixel map with {len(pixel_map)} pixels")
            if self._aborted(generation):
                return
            if time.monotonic() > deadline:
                self._emit_analysis_error(
                    message_queue,
                    generation,
                    "Analysis timed out after pixel-map build.",
                )
                return

            self.logger.info("Analysis: detecting palette colors...")
            color_position_map = detect_palette_colors(
                palette_img_rgb,
                palette_region,
                self.data_manager.color_palette,
            )
            self.logger.debug(f"Detected {len(color_position_map)} colors in palette")
            if self._aborted(generation):
                return
            if time.monotonic() > deadline:
                self._emit_analysis_error(
                    message_queue,
                    generation,
                    "Analysis timed out during palette detection.",
                )
                return

            if not color_position_map:
                raise PaletteDetectionError(
                    "No colors were detected in the selected palette region. "
                    "Please make sure the Wplace color palette is visible and reselect the palette region."
                )

            self.data_manager.set_analysis_results(
                pixel_size,
                pixel_map,
                color_position_map,
                canvas_scale=canvas_scale,
                canvas_image_rgb=canvas_img_rgb,
            )

            # Enqueue completion BEFORE any best-effort, potentially slow disk
            # work (on-disk progress clear + debug-image save). A hung disk
            # delete/write (AV scan, slow/synced volume) must never block the UI
            # from learning that analysis succeeded and re-enabling the Start
            # button — otherwise the bot appears stuck in "Running analysis..."
            # indefinitely after a cancel, and the pending start never fires.
            message_queue.put(
                {
                    "type": "analysis_complete",
                    "pixel_size": pixel_size,
                    "pixel_count": len(pixel_map),
                    "colors_found": len(color_position_map),
                    "generation": generation,
                }
            )

            # Best-effort on-disk progress clear AFTER completion is delivered.
            try:
                clear_session_progress(self.data_manager.progress_file)
            except Exception as exc:  # noqa: BLE001 - best-effort disk clear
                module_logger.warning("Failed to clear stale session progress: %s", exc)

            try:
                save_palette_debug_image(
                    palette_img_rgb, color_position_map, palette_region
                )
            except Exception as exc:  # noqa: BLE001 - best-effort debug image
                module_logger.warning("Failed to save palette debug image: %s", exc)

        except Exception as exc:
            module_logger.exception("Error during canvas/palette analysis")
            if not self._aborted(generation):
                message_queue.put(
                    {"type": "analysis_error", "error": str(exc), "generation": generation}
                )
        finally:
            self._cancel_watchdog()
            if self._generation == generation:
                self.is_running = False
