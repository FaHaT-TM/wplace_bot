"""Bot control tab for pixel limits, live painting, session resume, Dry-Run, and logs."""

from __future__ import annotations

import logging
import threading
import time
import tkinter as tk
from tkinter import messagebox
from typing import Any

import customtkinter as ctk

logger = logging.getLogger(__name__)

from core.config import (
    DEFAULT_PIXEL_LIMIT,
    MAX_PIXEL_LIMIT,
    MIN_PIXEL_LIMIT,
    clamp_pixel_limit,
    get_config,
    validate_pixel_limit,
)
from core.exceptions import ConfigError
from core.paint_order import (
    PaintOrderMode,
    list_paint_order_modes,
    resolve_paint_order,
)
from core.paint_planner import format_duration
from core.paint_speed import (
    PaintingMode,
    list_painting_modes,
    resolve_painting_mode,
)
from core.site_counter import SITE_COUNTER_TIMEOUT_SECONDS, read_site_pixel_counter

# Hard backstop for the sync worker: the inner read is internally
# deadline-bounded, but this extra buffer guarantees the worker abandons a
# fully stalled read and reports an error instead of leaving the UI stuck.
SITE_COUNTER_SYNC_BACKSTOP_SECONDS: float = SITE_COUNTER_TIMEOUT_SECONDS + 30.0
from gui.theme import (
    CARD_STYLE,
    COLORS,
    OPTION_MENU_STYLE,
    PRIMARY_BUTTON_STYLE,
    SECONDARY_BUTTON_STYLE,
    SLIDER_STYLE,
    TITLE_LABEL_STYLE,
)

DEBOUNCE_SAVE_MS: int = 500

# Interval (ms) at which the Tkinter main thread polls thread-safe worker
# state (painted_count / total_to_paint / current_color_name) to refresh the
# progress bar and status. The worker never touches CTk widgets; it only
# writes plain int/str attributes, and the main thread reads them here on a
# 100 ms timer. This replaces the old per-pixel ``after(0)`` progress spam
# that starved the UI main thread during long painting runs.
UI_POLL_INTERVAL_MS: int = 100
# GUI stall watchdog (v1.0.34, reworked v1.0.35): if a run is active but
# the last REAL painted-pixel increase (BotWorker.last_pixel_progress_time,
# mirrored by the poll's own painted-change clock) is older than this, the
# poll declares the worker stalled (frozen inside a blocking call, or
# finished without delivering bot_complete), logs the last step it froze
# on, and force-unlocks the controls instead of waiting for a manual Stop.
# Background auto-sync / queue activity NEVER resets this clock — that
# masking defeated the heartbeat-based v1.0.34 watchdog at 60%.
STALL_WATCHDOG_SECONDS: float = 4.0
# Exact worker steps that only occur BEFORE the first pixel of a run and
# may legitimately exceed the watchdog (internally deadline-bounded
# startup phases). The poll must not declare a stall while one of these is
# the worker's active step. Mid-run steps (mouse.*, checkpoint flush,
# generic site sync) are deliberately NOT exempt: a stall there with
# painted already advanced must fire.
STALL_WATCHDOG_EXEMPT_STEPS: tuple[str, ...] = (
    "worker starting",
    "run starting",
    "mouse backend init",
    "site counter sync (before_paint)",
    "mouse.position (baseline)",
)


class ControlTab:
    """Control tab for running, resuming, simulating (Dry-Run), and stopping the bot."""

    status_label: Any = None
    session_info_label: Any = None
    progress_var: Any = None
    progress_bar: Any = None
    start_btn: Any = None
    resume_btn: Any = None
    reset_progress_btn: Any = None
    dry_run_btn: Any = None
    stop_btn: Any = None
    log_text: Any = None
    pixel_limit_var: Any = None
    pixel_limit_entry: Any = None
    pixel_limit_scale: Any = None
    site_sync_label: Any = None
    sync_limit_btn: Any = None
    reanalyze_var: Any = None
    dry_run_var: Any = None
    auto_sync_var: Any = None
    paint_mode_var: Any = None
    paint_mode_combo: Any = None
    paint_mode_desc_label: Any = None
    paint_order_var: Any = None
    paint_order_combo: Any = None
    paint_order_desc_label: Any = None
    _manual_limit_override: bool = False
    _sync_in_progress: bool = False
    _pending_start_after_analysis: bool = False
    _pending_dry_run_after_analysis: bool = False
    _ui_poll_id: Any = None
    _ui_poll_running: bool = False
    _poll_saw_incomplete: bool = False
    _poll_full_since: float | None = None
    _painting_completed_reported: bool = False
    _poll_last_painted: int | None = None
    _poll_last_painted_change: float | None = None

    def __init__(self, parent: Any, main_window: Any) -> None:
        """Initialize the bot control tab."""
        self.parent = parent
        self.main_window = main_window
        self.data_manager = main_window.data_manager
        self.bot_worker = main_window.bot_worker
        self.message_queue = main_window.message_queue

        self.max_pixel_limit: int = int(
            get_config().get("bot.max_pixel_limit", MAX_PIXEL_LIMIT)
        )
        self._syncing_pixel_limit: bool = False
        self._manual_limit_override: bool = False
        self._sync_in_progress: bool = False
        self._last_valid_pixel_limit: int = DEFAULT_PIXEL_LIMIT
        self._save_timer: Any = None
        self._pending_start_after_analysis: bool = False
        self._pending_dry_run_after_analysis: bool = False
        self._ui_poll_id: Any = None
        self._ui_poll_running: bool = False
        self._poll_saw_incomplete: bool = False
        self._poll_full_since: float | None = None
        self._painting_completed_reported: bool = False
        self._poll_last_painted: int | None = None
        self._poll_last_painted_change: float | None = None

        self.frame = ctk.CTkFrame(parent, fg_color="transparent")

        self.status_label = None
        self.session_info_label = None
        self.progress_var = None
        self.progress_bar = None
        self.start_btn = None
        self.resume_btn = None
        self.reset_progress_btn = None
        self.dry_run_btn = None
        self.stop_btn = None
        self.log_text = None
        self.pixel_limit_var = None
        self.pixel_limit_entry = None
        self.pixel_limit_scale = None
        self.site_sync_label = None
        self.sync_limit_btn = None
        self.reanalyze_var = None
        self.dry_run_var = None
        self.auto_sync_var = None
        self.paint_mode_var = None
        self.paint_mode_combo = None
        self.paint_mode_desc_label = None
        self.paint_order_var = None
        self.paint_order_combo = None
        self.paint_order_desc_label = None

        self._create_ui()

    @property
    def auto_sync_enabled(self) -> bool:
        """Return whether automatic site pixel counter sync is enabled."""
        if self.auto_sync_var is None:
            return True
        return bool(self.auto_sync_var.get())

    def _create_ui(self) -> None:
        """Create control tab UI."""
        self._create_status_frame()
        self._add_separator()
        self._create_bot_settings()
        self._add_separator()
        self._create_log_frame()

    def _card(self, title: str) -> ctk.CTkFrame:
        """Create a rounded section card with a bold accent title."""
        card = ctk.CTkFrame(self.frame, **CARD_STYLE)  # type: ignore[arg-type]
        card.pack(fill="x", padx=10, pady=5)
        title_label = ctk.CTkLabel(
            card, text=title, **TITLE_LABEL_STYLE  # type: ignore[arg-type]
        )
        title_label.configure(font=("Segoe UI", 10, "bold"))
        title_label.pack(anchor="w", padx=12, pady=(10, 4))
        return card

    def _create_status_frame(self) -> None:
        """Create status, session progress, and Start / Resume / Dry Run / Stop controls."""
        status_frame = self._card("Status")

        self.status_label = ctk.CTkLabel(
            status_frame, text="Ready", text_color=COLORS["text"], font=("Segoe UI", 12, "bold")
        )
        self.status_label.pack(anchor="w", padx=12, pady=(0, 4))

        self.progress_var = tk.DoubleVar()
        self.progress_bar = ctk.CTkProgressBar(
            status_frame,
            variable=self.progress_var,
            mode="determinate",
            progress_color=COLORS["element"],
            corner_radius=6,
        )
        self.progress_bar.pack(fill="x", padx=12, pady=5)

        button_frame = ctk.CTkFrame(
            status_frame, fg_color="transparent", corner_radius=0
        )
        button_frame.pack(fill="x", padx=12, pady=8)

        self.start_btn = ctk.CTkButton(
            button_frame,
            text="Start Painting",
            command=self._start_bot,
            state="disabled",
            **PRIMARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.start_btn.pack(side="left", padx=4, pady=4)
        # Created in the disabled state: render it muted grey, not bright
        # PRIMARY blue (see _set_start_button_enabled).
        self._set_start_button_enabled(False)

        self.resume_btn = ctk.CTkButton(
            button_frame,
            text="Resume Session",
            command=self._resume_bot,
            state="disabled",
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.resume_btn.pack(side="left", padx=4, pady=4)

        self.dry_run_btn = ctk.CTkButton(
            button_frame,
            text="Dry Run (Preview)",
            command=self._start_dry_run,
            state="disabled",
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.dry_run_btn.pack(side="left", padx=4, pady=4)

        self.stop_btn = ctk.CTkButton(
            button_frame,
            text="Stop",
            command=self._stop_bot,
            state="disabled",
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.stop_btn.pack(side="left", padx=4, pady=4)

        session_frame = ctk.CTkFrame(
            status_frame, fg_color="transparent", corner_radius=0
        )
        session_frame.pack(fill="x", padx=12, pady=(2, 2))
        self.session_info_label = ctk.CTkLabel(
            session_frame,
            text="Session progress: No saved progress",
            text_color=COLORS["text_muted"],
            anchor="w",
        )
        self.session_info_label.pack(side="left")

        self.reset_progress_btn = ctk.CTkButton(
            session_frame,
            text="Reset Progress",
            command=self._reset_progress,
            state="disabled",
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.reset_progress_btn.pack(side="right")

        scaled_font = self.main_window.get_scaled_font(9, "italic")
        self.cancel_info = ctk.CTkLabel(
            status_frame,
            text="Press Stop, ESC, or move mouse to cancel bot",
            text_color=COLORS["info"],
            font=scaled_font,
        )
        self.cancel_info.pack(anchor="w", padx=12, pady=(5, 10))

    def _create_bot_settings(self) -> None:
        """Create bot settings frame."""
        bot_settings_frame = self._card("Bot Settings")

        limit_frame = ctk.CTkFrame(
            bot_settings_frame, fg_color="transparent", corner_radius=0
        )
        limit_frame.pack(fill="x", padx=12, pady=(0, 6))

        ctk.CTkLabel(
            limit_frame,
            text="Pixel Limit (stop after painting):",
            text_color=COLORS["text"],
        ).pack(side="left")

        raw_saved_limit = self.data_manager.user_settings["preferences"].get(
            "pixel_limit", DEFAULT_PIXEL_LIMIT
        )
        saved_pixel_limit = clamp_pixel_limit(
            raw_saved_limit,
            default=DEFAULT_PIXEL_LIMIT,
            min_limit=MIN_PIXEL_LIMIT,
            max_limit=self.max_pixel_limit,
        )
        self._last_valid_pixel_limit = saved_pixel_limit
        self.pixel_limit_var = tk.IntVar(value=saved_pixel_limit)

        # Unit label is packed first so it sits to the right of the entry
        # (pack(side="right") fills right-to-left in pack order): [ entry ] pixels
        ctk.CTkLabel(
            limit_frame, text="pixels", text_color=COLORS["text_muted"]
        ).pack(side="right", padx=(0, 5))

        self.pixel_limit_entry = ctk.CTkEntry(
            limit_frame,
            textvariable=self.pixel_limit_var,
            width=95,
            justify="center",
            fg_color=COLORS["control_fg"],
            border_color=COLORS["border_strong"],
            corner_radius=6,
        )
        self.pixel_limit_entry.pack(side="right", padx=(8, 8))
        self.pixel_limit_entry.bind("<KeyRelease>", self._on_pixel_limit_entry_change)
        self.pixel_limit_entry.bind("<FocusOut>", self._on_pixel_limit_entry_change)

        slider_frame = ctk.CTkFrame(
            bot_settings_frame, fg_color="transparent", corner_radius=0
        )
        slider_frame.pack(fill="x", padx=12, pady=2)

        ctk.CTkLabel(
            slider_frame, text="Quick Select:", text_color=COLORS["text"]
        ).pack(side="left")
        self.pixel_limit_scale = ctk.CTkSlider(
            slider_frame,
            from_=MIN_PIXEL_LIMIT,
            to=self.max_pixel_limit,
            command=self._update_pixel_limit_from_slider,
            **SLIDER_STYLE,  # type: ignore[arg-type]
        )
        self._syncing_pixel_limit = True
        try:
            self.pixel_limit_scale.set(saved_pixel_limit)
        finally:
            self._syncing_pixel_limit = False
        self.pixel_limit_scale.pack(side="right", fill="x", expand=True, padx=(10, 0))

        sync_frame = ctk.CTkFrame(
            bot_settings_frame, fg_color="transparent", corner_radius=0
        )
        sync_frame.pack(fill="x", padx=12, pady=(6, 2))

        saved_auto_sync = self.data_manager.user_settings["preferences"].get(
            "auto_sync_site_limit", True
        )
        self.auto_sync_var = tk.BooleanVar(value=bool(saved_auto_sync))
        auto_sync_switch = ctk.CTkSwitch(
            sync_frame,
            text="Auto-sync site pixel counter",
            variable=self.auto_sync_var,
            command=self._on_auto_sync_change,
            button_color=COLORS["element"],
            text_color=COLORS["text"],
        )
        auto_sync_switch.pack(side="left")

        self.site_sync_label = ctk.CTkLabel(
            sync_frame,
            text="Site Counter: Checking wplace.live...",
            text_color=COLORS["text_muted"],
        )
        self.site_sync_label.pack(side="left", padx=(10, 0))

        self.sync_limit_btn = ctk.CTkButton(
            sync_frame,
            text="Sync with Site",
            command=lambda: self.request_site_limit_sync(phase="manual"),
            **PRIMARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.sync_limit_btn.pack(side="right")

        options_frame = ctk.CTkFrame(
            bot_settings_frame, fg_color="transparent", corner_radius=0
        )
        options_frame.pack(fill="x", padx=12, pady=(10, 0))

        saved_reanalyze = self.data_manager.user_settings["preferences"].get(
            "reanalyze_before_start", True
        )
        self.reanalyze_var = tk.BooleanVar(value=saved_reanalyze)

        reanalyze_switch = ctk.CTkSwitch(
            options_frame,
            text="Reanalyze before starting",
            variable=self.reanalyze_var,
            command=self._on_reanalyze_change,
            button_color=COLORS["element"],
            text_color=COLORS["text"],
        )
        reanalyze_switch.pack(side="left")

        self.dry_run_var = tk.BooleanVar(value=False)
        dry_run_switch = ctk.CTkSwitch(
            options_frame,
            text="Dry-run mode (no mouse clicks)",
            variable=self.dry_run_var,
            command=self._on_dry_run_mode_toggle,
            button_color=COLORS["element"],
            text_color=COLORS["text"],
        )
        dry_run_switch.pack(side="left", padx=(20, 0))

        self._create_paint_mode_section(bot_settings_frame)
        self._create_paint_order_section(bot_settings_frame)

        self._update_start_button_state()
        self.refresh_session_status()

    def _create_paint_mode_section(self, parent: Any) -> None:
        """Create the painting speed mode selector section."""
        speed_frame = ctk.CTkFrame(
            parent, fg_color="transparent", corner_radius=0
        )
        speed_frame.pack(fill="x", pady=(10, 0))

        ctk.CTkLabel(
            speed_frame, text="Painting Speed:", text_color=COLORS["text"]
        ).pack(side="left")

        saved_mode = str(
            self.data_manager.user_settings["preferences"].get(
                "paint_mode", "balanced"
            )
        )
        resolved_mode = resolve_painting_mode(saved_mode)
        self.paint_mode_var = tk.StringVar(value=resolved_mode.name)
        self.paint_mode_combo = ctk.CTkOptionMenu(
            speed_frame,
            values=[mode.name for mode in list_painting_modes()],
            command=lambda _value: self._on_paint_mode_change(),
            # Bind the option menu to paint_mode_var: without this the menu
            # keeps its own internal StringVar and the user's selection is
            # never written back, so the selected mode is silently ignored
            # (description label never updates and the worker always receives
            # the initial/saved mode).
            variable=self.paint_mode_var,
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        self.paint_mode_combo.set(resolved_mode.name)
        self.paint_mode_combo.pack(side="left", padx=(8, 0))

        self.paint_mode_desc_label = ctk.CTkLabel(
            speed_frame,
            text=resolved_mode.description,
            text_color=COLORS["text_muted"],
        )
        self.paint_mode_desc_label.pack(side="left", padx=(10, 0))

    def _selected_paint_mode(self) -> PaintingMode:
        """Resolve the currently selected painting mode from the combobox."""
        selected_name = (
            self.paint_mode_var.get() if self.paint_mode_var is not None else ""
        )
        for mode in list_painting_modes():
            if mode.name == selected_name:
                return mode
        return resolve_painting_mode("balanced")

    def _on_paint_mode_change(self) -> None:
        """Update mode description and persist the new selection."""
        mode = self._selected_paint_mode()
        if self.paint_mode_desc_label is not None:
            self.paint_mode_desc_label.configure(text=mode.description)
        self._debounced_save()

    def _create_paint_order_section(self, parent: Any) -> None:
        """Create the Painting Type (pixel order) selector section.

        Placed directly below Painting Speed, in the same style. The saved
        preference may contain a legacy value (``"Bottom to Top"`` or
        ``"(Default)"`` from old settings files) — it is normalized to the
        canonical ``"Bottom to Top (Default)"`` display name here.
        """
        order_frame = ctk.CTkFrame(parent, fg_color="transparent", corner_radius=0)
        order_frame.pack(fill="x", pady=(10, 0))

        ctk.CTkLabel(
            order_frame, text="Painting Type:", text_color=COLORS["text"]
        ).pack(side="left")

        saved_order = str(
            self.data_manager.user_settings["preferences"].get(
                "paint_order", "bottom_to_top"
            )
        )
        resolved_order = resolve_paint_order(saved_order)
        self.paint_order_var = tk.StringVar(value=resolved_order.name)
        self.paint_order_combo = ctk.CTkOptionMenu(
            order_frame,
            values=[mode.name for mode in list_paint_order_modes()],
            command=lambda _value: self._on_paint_order_change(),
            variable=self.paint_order_var,
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        self.paint_order_combo.set(resolved_order.name)
        self.paint_order_combo.pack(side="left", padx=(8, 0))

        self.paint_order_desc_label = ctk.CTkLabel(
            order_frame,
            text=resolved_order.description,
            text_color=COLORS["text_muted"],
        )
        self.paint_order_desc_label.pack(side="left", padx=(10, 0))

    def _selected_paint_order(self) -> PaintOrderMode:
        """Resolve the currently selected Painting Type from the combobox.

        Returns the canonical mode (by id) passed to the worker in the run
        config. Legacy display values are normalized, so old settings such
        as ``"Bottom to Top"`` resolve to the default mode.
        """
        selected_name = (
            self.paint_order_var.get()
            if getattr(self, "paint_order_var", None) is not None
            else ""
        )
        return resolve_paint_order(selected_name)

    def _on_paint_order_change(self) -> None:
        """Update order description and persist the new selection."""
        mode = self._selected_paint_order()
        if getattr(self, "paint_order_desc_label", None) is not None:
            self.paint_order_desc_label.configure(text=mode.description)
        self._debounced_save()

    def _create_log_frame(self) -> None:
        """Create log frame."""
        log_frame = self._card("Log")
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)

        self.log_text = ctk.CTkTextbox(
            log_frame,
            state="disabled",
            fg_color=COLORS["control_fg"],
            text_color=COLORS["text"],
            border_color=COLORS["border_strong"],
            corner_radius=6,
        )
        self.log_text.pack(side="left", fill="both", expand=True)

    def get_pixel_limit_or_last_valid(self) -> int:
        """Return validated pixel limit, or last valid value if Entry is temporarily invalid."""
        try:
            raw_value = self.pixel_limit_var.get()
            valid_value = validate_pixel_limit(
                raw_value,
                min_limit=MIN_PIXEL_LIMIT,
                max_limit=self.max_pixel_limit,
            )
            self._last_valid_pixel_limit = valid_value
            return valid_value
        except (tk.TclError, ConfigError, ValueError, TypeError):
            return self._last_valid_pixel_limit

    def refresh_session_status(self) -> None:
        """Refresh saved session progress indicator and Resume / Reset button states."""
        has_resume_fn = getattr(self.data_manager, "has_resumable_progress", None)
        can_resume = bool(has_resume_fn()) if callable(has_resume_fn) else False
        is_busy = bool(getattr(self.main_window, "is_running", False))

        btn_state = "normal" if (can_resume and not is_busy) else "disabled"
        if self.resume_btn is not None:
            self.resume_btn.configure(state=btn_state)
        if self.reset_progress_btn is not None:
            self.reset_progress_btn.configure(state=btn_state)

        if self.session_info_label is not None:
            if can_resume:
                summary_fn = getattr(self.data_manager, "get_progress_summary", None)
                summary = (
                    summary_fn()
                    if callable(summary_fn)
                    else {"painted": 0, "total_grid": 0}
                )
                self.session_info_label.configure(
                    text=(
                        f"Saved session: {summary['painted']} pixels painted "
                        f"({summary['total_grid']} grid cells) — ready to resume"
                    ),
                    text_color=COLORS["success"],
                )
            else:
                self.session_info_label.configure(
                    text="Session progress: No saved progress",
                    text_color=COLORS["text_muted"],
                )

    def _update_pixel_limit_from_slider(self, value: str | float) -> None:
        """Update pixel limit Entry when slider changes."""
        if self._syncing_pixel_limit:
            return

        new_value = clamp_pixel_limit(
            round(float(value)),
            default=self._last_valid_pixel_limit,
            min_limit=MIN_PIXEL_LIMIT,
            max_limit=self.max_pixel_limit,
        )
        self._last_valid_pixel_limit = new_value
        self._manual_limit_override = True

        self._syncing_pixel_limit = True
        try:
            self.pixel_limit_var.set(new_value)
        finally:
            self._syncing_pixel_limit = False

        if self.pixel_limit_entry is not None:
            self._set_entry_valid()

        self._debounced_save()

    def _validate_digit_input(self, value: str) -> bool:
        """Validate that input contains only digits (or is temporarily empty while editing)."""
        if value == "":
            return True
        return value.isdigit()

    def _set_entry_valid(self) -> None:
        """Reset the entry to the valid styling."""
        if self.pixel_limit_entry is not None:
            try:
                self.pixel_limit_entry.configure(style="TEntry")
            except (tk.TclError, AttributeError):
                pass
            self.pixel_limit_entry.configure(
                border_color=COLORS["border_strong"],
                text_color=COLORS["text"],
            )

    def _set_entry_warning(self) -> None:
        """Highlight the entry with a warning styling."""
        if self.pixel_limit_entry is not None:
            try:
                self.pixel_limit_entry.configure(style="Warning.TEntry")
            except (tk.TclError, AttributeError):
                pass
            self.pixel_limit_entry.configure(
                border_color=COLORS["warning"],
                text_color=COLORS["warning"],
            )

    def _debounced_save(self) -> None:
        """Save settings with debouncing to prevent UI freezing."""
        if getattr(self, "_save_timer", None) is not None:
            self.main_window.root.after_cancel(self._save_timer)
        self._save_timer = self.main_window.root.after(
            DEBOUNCE_SAVE_MS, self.main_window.save_user_settings
        )

    def _on_pixel_limit_entry_change(self, event: Any = None) -> None:
        """Handle manual entry changes for pixel limit with validation and slider sync."""
        _ = event
        if self._syncing_pixel_limit:
            return

        try:
            raw_value = self.pixel_limit_var.get()
        except tk.TclError:
            self._set_entry_warning()
            return

        try:
            valid_value = validate_pixel_limit(
                raw_value,
                min_limit=MIN_PIXEL_LIMIT,
                max_limit=self.max_pixel_limit,
            )
        except ConfigError:
            self._set_entry_warning()
            return

        self._last_valid_pixel_limit = valid_value
        self._manual_limit_override = True
        self._set_entry_valid()
        self._syncing_pixel_limit = True
        try:
            self.pixel_limit_scale.set(valid_value)
        finally:
            self._syncing_pixel_limit = False
        self._debounced_save()

    def request_site_limit_sync(self, phase: str = "manual") -> None:
        """Asynchronously read the wplace.live pixel counter without blocking the GUI."""
        if getattr(self, "_sync_in_progress", False):
            return
        if phase != "manual" and self.site_sync_label is None:
            return
        msg_queue = getattr(self, "message_queue", None) or getattr(
            self.main_window, "message_queue", None
        )
        if msg_queue is None:
            return

        self._sync_in_progress = True
        if self.site_sync_label is not None and phase == "manual":
            self.site_sync_label.configure(
                text="Site Counter: Reading screen...", text_color=COLORS["text_muted"]
            )

        def _worker() -> None:
            result_holder: dict[str, Any] = {}

            def _read() -> None:
                try:
                    result_holder["reading"] = read_site_pixel_counter(
                        data_manager=self.data_manager,
                        phase=phase,
                    )
                except Exception as exc:  # noqa: BLE001 - never crash the worker
                    result_holder["error"] = str(exc)

            try:
                # Run the (already internally deadline-bounded) read in an inner
                # daemon thread with a hard backstop timeout. If anything inside
                # still stalls, we abandon it and report an error instead of
                # leaving the label stuck on "Reading screen..." forever.
                inner = threading.Thread(target=_read, daemon=True)
                inner.start()
                inner.join(timeout=SITE_COUNTER_SYNC_BACKSTOP_SECONDS)
                if inner.is_alive():
                    self.log_message(
                        "Site counter sync timed out and was stopped."
                    )
                    msg_queue.put(
                        {
                            "type": "site_limit_synced",
                            "reading": None,
                            "phase": phase,
                            "error": "Site counter sync timed out.",
                        }
                    )
                else:
                    reading = result_holder.get("reading")
                    error = result_holder.get("error")
                    if error is not None:
                        self.log_message(f"Site counter sync failed: {error}")
                        msg_queue.put(
                            {
                                "type": "site_limit_synced",
                                "reading": None,
                                "phase": phase,
                                "error": error,
                            }
                        )
                    else:
                        msg_queue.put(
                            {
                                "type": "site_limit_synced",
                                "reading": reading,
                                "phase": phase,
                            }
                        )
            finally:
                # Always clear the in-progress flag so a later sync/stop is not
                # blocked by a worker that errored or was abandoned.
                self._sync_in_progress = False

        threading.Thread(target=_worker, daemon=True).start()

    def apply_site_counter_reading(
        self, reading: Any, phase: str = "manual"
    ) -> None:
        """Apply a ``SiteCounterReading`` on the Tkinter main thread."""
        if reading is None:
            if self.site_sync_label is not None:
                self.site_sync_label.configure(
                    text="Site Counter: Not detected on screen (using manual limit)",
                    text_color=COLORS["text_muted"],
                )
            if phase == "manual":
                self.log_message(
                    "Site pixel counter not detected on screen — keeping current limit."
                )
            return

        slider_max = clamp_pixel_limit(
            int(reading.maximum),
            default=self.max_pixel_limit,
            min_limit=MIN_PIXEL_LIMIT,
            max_limit=self.max_pixel_limit,
        )
        synced_limit = reading.effective_limit(
            min_limit=MIN_PIXEL_LIMIT,
            max_limit=self.max_pixel_limit,
        )

        self._syncing_pixel_limit = True
        try:
            if self.pixel_limit_scale is not None:
                self.pixel_limit_scale.configure(to=slider_max)
                self.pixel_limit_scale.set(min(synced_limit, slider_max))
            if self.pixel_limit_var is not None:
                self.pixel_limit_var.set(synced_limit)
            if self.pixel_limit_entry is not None:
                self._set_entry_valid()
        finally:
            self._syncing_pixel_limit = False

        self._last_valid_pixel_limit = synced_limit
        self._manual_limit_override = False

        if self.site_sync_label is not None:
            if int(reading.available) > 0:
                self.site_sync_label.configure(
                    text=(
                        f"Site Counter: {reading.available} / {reading.maximum} "
                        f"available ({reading.source_label})"
                    ),
                    text_color=COLORS["success"],
                )
            else:
                self.site_sync_label.configure(
                    text=(
                        f"Site Counter: 0 / {reading.maximum} "
                        f"(recharging — {reading.source_label})"
                    ),
                    text_color=COLORS["warning"],
                )

        # Force the Entry/Slider widgets to repaint the synced value on the
        # next Tk loop turn (v1.0.35): setting the IntVar alone left the old
        # manual number (e.g. 92) visible after a sync to 1125.
        self._schedule_pixel_limit_visual_refresh(synced_limit, slider_max)
        # The saved-session label must show the actual painted count after
        # every session/sync (reads in-memory painted_positions).
        try:
            self.refresh_session_status()
        except Exception:
            logger.debug(
                "Failed to refresh session status after site sync", exc_info=True
            )
        self._debounced_save()

    def _schedule_pixel_limit_visual_refresh(
        self, synced_limit: int, slider_max: int
    ) -> None:
        """Repaint Pixel Limit entry + Quick Select slider with synced value.

        Scheduled via ``root.after(0, ...)`` so it runs on the next Tk loop
        turn after the variable/slider state was set. Skipped entirely while
        the user is editing the entry (``focus_get() == entry``) so a manual
        sync never fights in-progress typing. Runs directly only when no Tk
        root/after is available (headless contexts).
        """

        def _refresh() -> None:
            entry = self.pixel_limit_entry
            if entry is not None:
                focus_get = getattr(entry, "focus_get", None)
                if callable(focus_get):
                    try:
                        if focus_get() is entry:
                            return
                    except Exception:
                        logger.debug("focus_get failed in pixel refresh", exc_info=True)
            self._syncing_pixel_limit = True
            try:
                if entry is not None:
                    delete_fn = getattr(entry, "delete", None)
                    insert_fn = getattr(entry, "insert", None)
                    if callable(delete_fn) and callable(insert_fn):
                        delete_fn(0, "end")
                        insert_fn(0, str(synced_limit))
                if self.pixel_limit_scale is not None:
                    self.pixel_limit_scale.configure(to=slider_max)
                    self.pixel_limit_scale.set(min(synced_limit, slider_max))
            finally:
                self._syncing_pixel_limit = False

        root = getattr(self.main_window, "root", None)
        after_fn = getattr(root, "after", None) if root is not None else None
        if callable(after_fn):
            try:
                after_fn(0, _refresh)
                return
            except Exception:
                logger.debug(
                    "Failed to schedule pixel-limit visual refresh", exc_info=True
                )
        _refresh()

    def _validate_pixel_limit_for_start(self) -> int | None:
        """Validate pixel limit before starting bot and show user feedback on error."""
        try:
            raw_value = self.pixel_limit_var.get()
        except tk.TclError:
            messagebox.showerror(
                "Invalid Input",
                f"Please enter a valid number for pixel limit.\n\n"
                f"• Only numbers are allowed ({MIN_PIXEL_LIMIT}-{self.max_pixel_limit})\n"
                f"• Clear the field and enter a new value\n"
                f"• Use the slider for quick selection",
            )
            self.pixel_limit_entry.focus_set()
            return None

        try:
            return validate_pixel_limit(
                raw_value,
                min_limit=MIN_PIXEL_LIMIT,
                max_limit=self.max_pixel_limit,
            )
        except ConfigError:
            messagebox.showerror(
                "Invalid Pixel Limit",
                f"Pixel limit must be between {MIN_PIXEL_LIMIT} and {self.max_pixel_limit}.\n\n"
                f"Current value: {raw_value}\n\n"
                f"Please adjust the value and try again.",
            )
            self.pixel_limit_entry.focus_set()
            return None

    def _start_bot(self) -> None:
        """Validate inputs and start live painting (or Dry-Run if dry_run_var is checked)."""
        # First line of every Start click, written before any validation or
        # early return, so a click can never again fail silently: the Log
        # shows the click happened and which run state it observed. Any
        # downstream rejection logs an explicit "blocked by:" reason (see
        # _launch_run / _execute_bot_start).
        self.log_message(
            "[DEBUG] Start clicked "
            f"(gui_running={getattr(self.main_window, 'is_running', False)}, "
            f"worker_running={getattr(self.bot_worker, 'is_running', False)}, "
            f"painted={getattr(self.bot_worker, 'painted_count', 0)}/"
            f"{getattr(self.bot_worker, 'total_to_paint', 0)})"
        )
        if self.dry_run_var is not None and bool(self.dry_run_var.get()):
            self._start_dry_run()
            return
        self._launch_run(dry_run=False, force_no_reanalyze=False)

    def _resume_bot(self) -> None:
        """Resume painting directly from saved session progress without reanalyzing."""
        is_dry = bool(self.dry_run_var.get()) if self.dry_run_var is not None else False
        self._launch_run(dry_run=is_dry, force_no_reanalyze=True)

    def _reset_progress(self) -> None:
        """Clear saved session progress after user confirmation."""
        ask_fn = getattr(messagebox, "askyesno", None)
        if callable(ask_fn) and not ask_fn(
            "Reset Session Progress",
            "Clear saved painting progress for the current session?\n\n"
            "Previously painted pixels will no longer be tracked locally.",
        ):
            return

        clear_fn = getattr(self.data_manager, "clear_progress", None)
        if callable(clear_fn):
            clear_fn(keep_analysis=True)
        self.refresh_session_status()
        self._update_start_button_state()
        self.log_message("Saved painting progress has been reset.")

    def _start_dry_run(self) -> None:
        """Validate inputs and execute a non-clicking Dry-Run plan and diff preview."""
        self._launch_run(dry_run=True, force_no_reanalyze=False)

    def _launch_run(self, *, dry_run: bool, force_no_reanalyze: bool) -> None:
        """Shared launch pipeline for live painting, session resume, and Dry-Run.

        No analysis is triggered here. Analysis is always manual via the
        Setup tab's ``Analyze Canvas & Palette`` button. This handler only
        force-clears stale stop flags, validates the pixel limit, and — if
        analysis data is missing — logs a clear instruction and returns
        without starting any worker thread (which would hang the UI).
        """
        # --- 0. Force-clear ALL stop flags at the very start of a new run.
        # A stale cancel from a previous emergency stop (Stop / ESC /
        # mouse-move) or a leftover analysis stop-flag must never make this
        # run cancel itself instantly at startup. reset_stop_state() clears
        # the bot worker's stop_event / mouse_moved / stopped_by_user; we
        # also defensively clear the analysis worker's stop_event when no
        # analysis is running.
        reset_stop_fn = getattr(self.bot_worker, "reset_stop_state", None)
        if callable(reset_stop_fn):
            reset_stop_fn()
        analysis_worker = getattr(self.main_window, "analysis_worker", None)
        if analysis_worker is not None and not getattr(analysis_worker, "is_running", False):
            stop_event = getattr(analysis_worker, "_stop_event", None)
            if stop_event is not None:
                stop_event.clear()

        # If the previous painting thread already finished (not alive) but the
        # is_running flag was not reset (e.g. its completion message was lost),
        # clear it here so a stale flag can never block this new start. A live
        # thread is left alone — it is superseded below instead.
        bot_thread = getattr(self.bot_worker, "thread", None)
        if bot_thread is not None and not bot_thread.is_alive():
            self.main_window.is_running = False
        elif bot_thread is not None and bot_thread.is_alive():
            # The previous thread is still alive, but if the run already
            # reached 100% (painted >= total) it is hung in post-loop teardown
            # (checkpoint flush / site-counter sync) and will never deliver its
            # completion message — so ``on_bot_complete`` / ``bot_worker_finished``
            # never fire and the Start button stays blocked. Force-clear the
            # stale session state now (same reset the Stop button performs) so
            # this Start click is not blocked by a completion that will never
            # come. The stale thread is superseded below.
            worker_painted = int(getattr(self.bot_worker, "painted_count", 0) or 0)
            worker_total = int(getattr(self.bot_worker, "total_to_paint", 0) or 0)
            if worker_total > 0 and worker_painted >= worker_total:
                self.log_message(
                    "Previous run reached 100% but its worker thread is still "
                    "alive (hung in post-loop teardown); force-clearing stale "
                    "run state to start a new run."
                )
                self._reset_after_stop_or_finish()

        if getattr(self, "_save_timer", None) is not None:
            self.main_window.root.after_cancel(self._save_timer)
            self._save_timer = None
        self.main_window.save_user_settings()

        if self._validate_pixel_limit_for_start() is None:
            self.log_message(
                "[DEBUG] Start clicked, blocked by: invalid pixel limit"
            )
            return

        # Supersede any still-running previous bot run immediately so its
        # late messages (e.g. a delayed bot_complete) cannot clear the
        # pending state of this new run.
        self.bot_worker.supersede()

        # --- 1. Simple analysis-readiness check: do NOT run analysis here
        # and do NOT start a paint loop when analysis data is missing. Just
        # log a clear instruction + status and return.
        if not self._has_ready_analysis_data():
            self.log_message(
                "[DEBUG] Start clicked, blocked by: no analysis data "
                "(pixel_map/color_position_map/pixel_size missing)"
            )
            self.log_message(
                "Please click 'Analyze Canvas & Palette' on the Setup tab first."
            )
            self.status_label.configure(
                text="Please click 'Analyze Canvas & Palette' on the Setup tab first"
            )
            self._update_start_button_state()
            self.refresh_session_status()
            return

        # --- 2. Analysis data is ready -> paint directly (no reanalysis).
        if force_no_reanalyze:
            self.log_message(
                "Resuming from saved session progress without reanalysis..."
            )
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False
        self._prepare_bot_start(dry_run=dry_run)
        self._execute_bot_start(dry_run=dry_run)

    def _has_ready_analysis_data(self) -> bool:
        """Return True if pixel map, pixel size and palette colors are ready."""
        dm = self.data_manager
        return (
            getattr(dm, "pixel_map", None) is not None
            and getattr(dm, "color_position_map", None) is not None
            and getattr(dm, "pixel_size", None) is not None
        )

    def _reset_after_stop_or_finish(self) -> None:
        """Unified UI reset after Stop or paint-loop completion/finish.

        Runs on the Tkinter main thread. Resets EVERY piece of session state
        so the Start / Resume / Dry Run / Reset Progress buttons, the
        progress bar, the UI poll timer and the running flag are restored
        identically whether the run ended via the Stop button, a normal
        completion (100% / pixel limit), a mouse/ESC cancel, or the worker's
        guaranteed ``finally`` reset. Keeping this in one place prevents the
        Stop path and the completion handlers from drifting apart — a state
        that Stop resets but a finish handler forgot would leave the UI stuck
        (e.g. Start disabled, progress bar frozen at 100%).
        """
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False
        self.main_window.is_running = False
        if self.stop_btn is not None:
            self.stop_btn.configure(state="disabled")
        self._set_start_button_enabled(True)
        if self.resume_btn is not None:
            self.resume_btn.configure(state="normal")
        if self.reset_progress_btn is not None:
            self.reset_progress_btn.configure(state="normal")
        if self.dry_run_btn is not None:
            self.dry_run_btn.configure(state="normal")
        # A failure here (e.g. data_manager getter raising) must never abort
        # the reset before the completion handlers can set the final status
        # and write the [INFO] completion line to the Log.
        try:
            self.refresh_session_status()
        except Exception:
            logger.debug(
                "Failed to refresh session status during reset", exc_info=True
            )
        self._update_start_button_state()
        self._reset_progress_bar()
        self._stop_ui_poll()
        self._poll_saw_incomplete = False
        self._poll_full_since = None
        self._poll_last_painted = None
        self._poll_last_painted_change = None

    def _report_painting_completed(self, total_painted: int) -> None:
        """Guaranteed 100%-completion report: [INFO] Log line + Completed status.

        Called either by ``on_bot_complete`` (worker delivered its completion
        message) or by ``_poll_ui_state`` (worker reached 100% but its thread
        is stuck before it can deliver ``bot_complete``). The status is set
        first so it survives even if the Log widget write were to fail; the
        log line is emitted only once per run. Re-arming happens in
        ``_prepare_bot_start``.
        """
        if self.status_label is not None:
            self.status_label.configure(text="Completed")
        if not getattr(self, "_painting_completed_reported", False):
            self._painting_completed_reported = True
            self.log_message(
                f"[INFO] Painting completed. Total pixels painted: {total_painted}"
            )

    def _stop_bot(self) -> None:
        """Immediately halt reanalysis and/or active painting (Emergency Stop).

        Sets the stop flags on every active worker and resets the UI on the
        main thread right away, regardless of whether a worker thread is still
        alive (it may be stuck inside a blocking capture/OCR call that the stop
        event cannot interrupt). Superseding the bot generation drops any late
        messages from the stuck run so they cannot re-stick the UI.
        """
        was_pending_analysis = bool(
            getattr(self, "_pending_start_after_analysis", False)
            or getattr(self, "_pending_dry_run_after_analysis", False)
        )
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False

        if self.stop_btn is not None:
            self.stop_btn.configure(state="disabled")

        # Signal all workers to stop. supersede() bumps the bot generation so
        # late/stuck worker messages are treated as stale and dropped.
        analysis_worker = getattr(self.main_window, "analysis_worker", None)
        if analysis_worker is not None and hasattr(analysis_worker, "stop_analysis"):
            analysis_worker.stop_analysis()
        self.bot_worker.supersede()
        self.bot_worker.stop_bot()

        # Stop the UI poll (the worker is stopping; do not keep refreshing).
        self._stop_ui_poll()

        # Reflect the requested stop immediately on the UI. The status must
        # NOT stay on "Stopping..." — if the worker's completion message is
        # dropped (superseded generation) the UI would otherwise be stuck on
        # "Stopping..." forever. Set "Stopped" now; the worker's
        # bot_complete/bot_worker_finished handlers may refine it to a more
        # specific "Stopped by user (N pixels)" when they fire.
        self.status_label.configure(text="Stopped")

        # Reset the UI immediately on the main thread. A worker thread stuck in
        # a blocking call cannot be interrupted, so we must not wait for it to
        # finish before unblocking the controls and the progress bar. The
        # unified reset restores every button / flag / timer / progress state.
        self._reset_after_stop_or_finish()

        # Status is already "Stopped" (set above). Log the reason for the stop;
        # the worker's completion/finished handlers may refine the status to a
        # more specific "Stopped by user (N pixels)" when they fire.
        if was_pending_analysis:
            self.log_message("Operation canceled by user before painting started.")
        else:
            self.log_message("Emergency Stop requested - bot halted.")
        if self.auto_sync_enabled:
            self.request_site_limit_sync(phase="stopped")

    def _prepare_bot_start(self, *, dry_run: bool = False) -> None:
        """Prepare UI controls for active bot or Dry-Run execution."""
        # Re-arm the 100%-completion reporting for this new run (see
        # _report_painting_completed / _poll_ui_state finalization).
        self._painting_completed_reported = False
        self._poll_saw_incomplete = False
        self._poll_full_since = None
        self._poll_last_painted = None
        self._poll_last_painted_change = None
        self.main_window.is_running = True
        self._set_start_button_enabled(False)
        if self.resume_btn is not None:
            self.resume_btn.configure(state="disabled")
        if self.reset_progress_btn is not None:
            self.reset_progress_btn.configure(state="disabled")
        if self.dry_run_btn is not None:
            self.dry_run_btn.configure(state="disabled")
        if self.stop_btn is not None:
            self.stop_btn.configure(state="normal")
        mode_name = self._selected_paint_mode().name if not dry_run else "Dry-Run"
        if dry_run:
            self.status_label.configure(
                text="Dry-Run: moving cursor without clicking (Stop / ESC / move mouse to cancel)"
            )
            self.log_message(
                "Starting Dry-Run cursor simulation (0 mouse clicks)... "
                "Press Stop, ESC, or move mouse to cancel."
            )
        else:
            self.status_label.configure(
                text=f"Painting ({mode_name} mode)... (press Stop or move mouse to cancel)"
            )
            self.log_message(
                f"Starting painting bot in {mode_name} mode... "
                "Press Stop or move mouse to cancel."
            )

    def _execute_bot_start(self, *, dry_run: bool = False) -> None:
        """Execute live painting or Dry-Run planning after validation/reanalysis.

        All values the worker thread needs (limits, speeds, regions, pixel
        map, color map) are snapshotted into a plain ``config`` dict HERE, on
        the Tkinter main thread, BEFORE ``threading.Thread`` is started. The
        worker thread never touches CTk widgets / ``ctk.*Var`` — reading
        ``.get()`` on a CTk widget from a background thread causes a hard
        Tcl/Tk deadlock, so every widget value is read once here and passed
        as immutable data.
        """
        pixel_limit = self._validate_pixel_limit_for_start()
        if pixel_limit is None:
            self._pending_start_after_analysis = False
            self._pending_dry_run_after_analysis = False
            self.main_window.is_running = False
            if self.stop_btn is not None:
                self.stop_btn.configure(state="disabled")
            self._update_start_button_state()
            self.refresh_session_status()
            self.log_message(
                "[DEBUG] Start clicked, blocked by: invalid pixel limit"
            )
            self.status_label.configure(text="Ready")
            return

        # Snapshot every value the worker needs from the main thread. No CTk
        # widget/variable is read inside the worker thread.
        data_manager = self.data_manager
        enabled_colors = self.main_window.get_enabled_colors()
        color_bought: dict[str, bool] = {}
        is_color_bought_fn = getattr(data_manager, "is_color_bought", None)
        for color in enabled_colors:
            color_id = str(color.get("id", color.get("name", "")))
            if callable(is_color_bought_fn):
                color_bought[color_id] = bool(is_color_bought_fn(color))
            else:
                color_bought[color_id] = bool(color.get("bought", False))

        config: dict[str, Any] = {
            "pixel_limit": pixel_limit,
            "tolerance": int(self.main_window.setup_tab.tolerance_var.get()),
            "delay": int(self.main_window.setup_tab.delay_var.get()),
            "dry_run": dry_run,
            "paint_mode": self._selected_paint_mode().id,
            "paint_order": self._selected_paint_order().id,
            "auto_sync_site_limit": self.auto_sync_enabled,
            "manual_limit_override": bool(
                getattr(self, "_manual_limit_override", False)
            ),
            "enabled_colors": enabled_colors,
            "color_bought": color_bought,
            # Regions / maps snapshotted in the main thread.
            "canvas_region": getattr(data_manager, "canvas_region", None),
            "palette_region": getattr(data_manager, "palette_region", None),
            "pixel_map": getattr(data_manager, "pixel_map", None),
            "color_position_map": getattr(data_manager, "color_position_map", None),
            "canvas_scale": getattr(data_manager, "canvas_scale", (1.0, 1.0)),
            "pixel_size": getattr(data_manager, "pixel_size", None),
            "canvas_image_rgb": getattr(data_manager, "canvas_image_rgb", None),
            "diff_output_path": getattr(
                self, "_dry_run_diff_path", None
            ),
        }
        self.bot_worker.start_bot(self.message_queue, config)

        # Start the UI state poll timer: the worker writes thread-safe state
        # (painted_count / total_to_paint), and the main thread refreshes the
        # progress bar + status on a 100 ms timer instead of being spammed
        # with per-pixel after(0) progress messages.
        self._start_ui_poll()

        # Bot thread is now running — the pending-start flag must not survive
        # into a later Stop, otherwise a cancelled/errored run after the
        # start would still print "Operation canceled by user before painting
        # started." even though painting was actually dispatched.
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False

    def _on_reanalyze_change(self) -> None:
        """Handle reanalyze checkbox change."""
        self._debounced_save()
        self._update_start_button_state()

    def _on_auto_sync_change(self) -> None:
        """Handle auto-sync checkbox change."""
        self._debounced_save()

    def _on_dry_run_mode_toggle(self) -> None:
        """Update primary Start button text when Dry-run mode checkbox is toggled."""
        if self.start_btn is not None and self.dry_run_var is not None:
            label = "Run Dry-Run" if self.dry_run_var.get() else "Start Painting"
            self.start_btn.configure(text=label)

    def _update_start_button_state(self) -> None:
        """Keep Start and Dry Run buttons clickable; the click handlers validate.

        The buttons must never be left in a dead/disabled state when the user
        can still act: after an app restart the in-memory analysis data is gone
        and, if "Reanalyze before starting" is unchecked, the old logic would
        disable Start and pressing it would do nothing at all. Keeping the
        buttons enabled lets ``_launch_run`` show the "No Analysis Data" (or
        "Regions Not Selected") messagebox instead of a silent no-op. Active
        runs still disable the buttons via ``_prepare_bot_start`` and restore
        them via ``on_bot_complete`` / ``on_bot_error``.
        """
        self._set_start_button_enabled(True)
        if self.dry_run_btn is not None:
            self.dry_run_btn.configure(state="normal")

    def _set_start_button_enabled(self, enabled: bool) -> None:
        """Set Start Painting state WITH a matching visual appearance (v1.0.34).

        A disabled CTkButton keeps its bright PRIMARY fg_color, so a blocked
        Start button looked clickable while clicks were silently swallowed —
        exactly the confusion reported after hung runs. Disabled now renders
        muted grey (#2B323B / #6E7681); enabled restores PRIMARY_BUTTON_STYLE
        (fg/hover/text colors), so active vs blocked is visible at a glance.
        """
        if self.start_btn is None:
            return
        if enabled:
            self.start_btn.configure(
                state="normal",
                fg_color=PRIMARY_BUTTON_STYLE.get("fg_color"),
                hover_color=PRIMARY_BUTTON_STYLE.get("hover_color"),
                text_color=PRIMARY_BUTTON_STYLE.get("text_color"),
            )
        else:
            self.start_btn.configure(
                state="disabled",
                fg_color="#2B323B",
                text_color="#6E7681",
            )

    def log_message(self, message: str) -> None:
        """Append a message line to the log widget (must be called on main thread)."""
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, f"{message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def update_progress(self, progress: float, status_text: str) -> None:
        """Update progress bar and status."""
        # CTkProgressBar expects a 0..1 fraction; callers pass a 0..100 percentage.
        self.progress_var.set(max(0.0, min(1.0, float(progress) / 100.0)))
        self.status_label.configure(text=status_text)

    def _reset_progress_bar(self) -> None:
        """Reset the progress bar to zero (used on stop/complete/error)."""
        if getattr(self, "progress_var", None) is not None:
            self.progress_var.set(0.0)
        if getattr(self, "progress_bar", None) is not None:
            # Ensure determinate mode (never leave an indeterminate spinner).
            try:
                self.progress_bar.configure(mode="determinate")
            except Exception:
                logger.debug("Failed to set progress bar to determinate mode", exc_info=True)
            try:
                self.progress_bar.stop()
            except Exception:
                logger.debug("Failed to stop progress bar", exc_info=True)

    def _poll_ui_state(self) -> None:
        """Read thread-safe worker state and refresh the progress bar + status.

        Runs on the Tkinter main thread on a 100 ms timer. The worker only
        writes plain ``painted_count`` / ``total_to_paint`` /
        ``current_color_name`` attributes (GIL-atomic); no CTk widget is
        touched from the paint thread. This avoids per-pixel ``after(0)``
        spam that previously starved the UI during long runs.
        """
        # Re-entrancy guard: a Tk ``after`` callback must not re-enter before
        # the previous poll completes (some test doubles invoke the callback
        # synchronously, which would otherwise recurse infinitely).
        if self._ui_poll_running:
            return
        if not getattr(self.main_window, "is_running", False):
            return
        self._ui_poll_running = True
        try:
            worker = self.bot_worker
            painted = int(getattr(worker, "painted_count", 0) or 0)
            total = int(getattr(worker, "total_to_paint", 0) or 0)
            color = str(getattr(worker, "current_color_name", "") or "")

            if self.progress_bar is not None:
                try:
                    # Ensure determinate mode; set a 0..1 fraction.
                    self.progress_bar.configure(mode="determinate")
                    fraction = min(1.0, max(0.0, painted / total)) if total > 0 else 0.0
                    self.progress_bar.set(fraction)
                except Exception:
                    logger.debug("Failed to update progress bar in poll", exc_info=True)

            pct = (painted / total * 100.0) if total > 0 else 0.0
            if self.status_label is not None:
                try:
                    prefix = f"Painting {color}... " if color else "Painting... "
                    self.status_label.configure(
                        text=f"{prefix}Session progress: {painted} / {total} pixels ({pct:.0f}%)"
                    )
                except Exception:
                    logger.debug("Failed to update status label in poll", exc_info=True)

            # --- 100% completion finalization (v1.0.33) ---
            # painted_count only reaches total AFTER the final click has
            # returned, so a sustained 100% means the painting itself is
            # done. If the worker thread then stalls anywhere before
            # delivering bot_complete (in-loop checkpoint fsync, post-loop
            # teardown, blocking mouse call), the UI would otherwise sit on
            # "Painting ... (100%)" forever with Start unreachable. Finalize
            # here instead: [INFO] line + Completed status + full UI reset,
            # exactly as on_bot_complete would. Guards: this run must have
            # been observed below 100% first (ignores stale counts from a
            # previous run before the new worker resets them), 100% must be
            # sustained for >=1s, and the worker must have made no progress
            # for >=1s (a live, actively finishing worker delivers
            # bot_complete itself).
            if total > 0 and painted < total:
                self._poll_saw_incomplete = True
                self._poll_full_since = None
            elif (
                total > 0
                and painted >= total
                and getattr(self, "_poll_saw_incomplete", False)
            ):
                now = time.monotonic()
                full_since: float | None = getattr(self, "_poll_full_since", None)
                if full_since is None:
                    self._poll_full_since = now
                    full_since = now
                last_progress = float(
                    getattr(worker, "_last_progress_monotonic", 0.0) or 0.0
                )
                if now - full_since >= 1.0 and now - last_progress >= 1.0:
                    self._report_painting_completed(painted)
                    self._reset_after_stop_or_finish()
                    return

            # --- Stall watchdog (v1.0.34, reworked v1.0.35) ---
            # Keyed ONLY on the last REAL painted-pixel increase, never on
            # heartbeat/queue/sync activity (background auto-sync kept those
            # fresh while painted froze at 60% in the user report, defeating
            # the v1.0.34 heartbeat condition). Two clocks, same semantics:
            # the worker's last_pixel_progress_time (set per real pixel in
            # _note_progress, reset at launch) and this poll's own
            # painted-change clock. If neither advanced for
            # STALL_WATCHDOG_SECONDS while painted < total, supersede/stop
            # the stuck worker and unlock the controls here — no manual
            # Stop needed. Only exact pre-first-pixel startup steps (which
            # occur solely before painting begins) are exempt.
            now_mono = time.monotonic()
            if getattr(self, "_poll_last_painted", None) != painted:
                self._poll_last_painted = painted
                self._poll_last_painted_change = now_mono
            poll_change: float | None = getattr(
                self, "_poll_last_painted_change", None
            )
            if poll_change is None:
                poll_change = now_mono
                self._poll_last_painted_change = now_mono
            worker_pixel_time = float(
                getattr(worker, "last_pixel_progress_time", 0.0) or 0.0
            )
            last_pixel_progress = max(worker_pixel_time, poll_change)
            last_step = str(getattr(worker, "last_step", "") or "")
            exempt_step = last_step.startswith(STALL_WATCHDOG_EXEMPT_STEPS)
            if (
                total > 0
                and painted < total
                and not exempt_step
                and now_mono - last_pixel_progress >= STALL_WATCHDOG_SECONDS
            ):
                self.log_message(
                    f"[WARN] Painting stopped: no pixel progress for "
                    f"{STALL_WATCHDOG_SECONDS:.0f}s "
                    f"(last step: {last_step or 'unknown'})"
                )
                supersede_fn = getattr(worker, "supersede", None)
                if callable(supersede_fn):
                    supersede_fn()
                stop_fn = getattr(worker, "stop_bot", None)
                if callable(stop_fn):
                    stop_fn()
                self._reset_after_stop_or_finish()
                return

            # Re-arm the poll while the run is active.
            root = getattr(self.main_window, "root", None)
            after_fn = getattr(root, "after", None) if root is not None else None
            if callable(after_fn):
                self._ui_poll_id = after_fn(UI_POLL_INTERVAL_MS, self._poll_ui_state)
        finally:
            self._ui_poll_running = False

    def _start_ui_poll(self) -> None:
        """Start the UI state poll timer for an active painting run."""
        self._stop_ui_poll()
        # Fresh 100%-finalization + stall-watchdog tracking for this run
        # (see _poll_ui_state).
        self._poll_saw_incomplete = False
        self._poll_full_since = None
        self._poll_last_painted = None
        self._poll_last_painted_change = None
        # Determine mode + reset to a clean 0 baseline before painting.
        if self.progress_bar is not None:
            try:
                self.progress_bar.configure(mode="determinate")
            except Exception:
                logger.debug("Failed to set progress bar to determinate mode", exc_info=True)
            try:
                self.progress_bar.stop()
            except Exception:
                logger.debug("Failed to stop progress bar", exc_info=True)
        if self.progress_var is not None:
            self.progress_var.set(0.0)
        if self.progress_bar is not None:
            try:
                self.progress_bar.set(0.0)
            except Exception:
                logger.debug("Failed to reset progress bar in poll start", exc_info=True)
        root = getattr(self.main_window, "root", None)
        after_fn = getattr(root, "after", None) if root is not None else None
        if not callable(after_fn):
            # No live Tk root (e.g. headless tests): skip scheduling the poll.
            return
        self._ui_poll_id = after_fn(UI_POLL_INTERVAL_MS, self._poll_ui_state)

    def _stop_ui_poll(self) -> None:
        """Stop the UI state poll timer (called on stop/complete/error)."""
        poll_id = getattr(self, "_ui_poll_id", None)
        if poll_id is not None:
            root = getattr(self.main_window, "root", None)
            after_cancel_fn = getattr(root, "after_cancel", None) if root is not None else None
            if callable(after_cancel_fn):
                try:
                    after_cancel_fn(poll_id)
                except Exception:
                    logger.debug("Failed to cancel UI poll timer", exc_info=True)
        self._ui_poll_id = None

    def on_analysis_error(self, error_message: str) -> None:
        """Reset running state and controls if reanalysis fails."""
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False
        self.main_window.is_running = False
        if self.stop_btn is not None:
            self.stop_btn.configure(state="disabled")
        self._stop_ui_poll()
        self._update_start_button_state()
        self.refresh_session_status()
        self._reset_progress_bar()
        self.status_label.configure(text=f"Analysis failed: {error_message}")
        self.log_message(f"Analysis failed: {error_message}")

    def on_dry_run_complete(
        self,
        plan: Any,
        report: str,
        diff_image_path: str | None = None,
        *,
        simulated_pixels: int | None = None,
        stopped_by_user: bool = False,
        cancelled_by_mouse: bool = False,
    ) -> None:
        """Handle Dry-Run completion, display per-color report, and restore controls."""
        _ = diff_image_path
        self._pending_start_after_analysis = False
        self._pending_dry_run_after_analysis = False
        self.main_window.is_running = False
        if self.stop_btn is not None:
            self.stop_btn.configure(state="disabled")
        self._update_start_button_state()
        self.refresh_session_status()

        traced = (
            plan.total_planned_pixels
            if simulated_pixels is None
            else int(simulated_pixels)
        )
        if self.progress_var is not None:
            pct = (
                (traced / plan.total_planned_pixels) * 100.0
                if plan.total_planned_pixels > 0
                else 100.0
            )
            self.progress_var.set(pct / 100.0)

        eta = format_duration(plan.estimated_seconds)
        if stopped_by_user:
            self.status_label.configure(
                text=(
                    f"Dry-run stopped by user ({traced}/{plan.total_planned_pixels} "
                    f"pixels traced, 0 clicks)"
                )
            )
        elif cancelled_by_mouse:
            self.status_label.configure(
                text=(
                    f"Dry-run canceled by mouse ({traced}/{plan.total_planned_pixels} "
                    f"pixels traced, 0 clicks)"
                )
            )
        else:
            self.status_label.configure(
                text=(
                    f"Dry-run complete: {traced} pixels traced, "
                    f"ETA {eta} (0 clicks)"
                )
            )
        self.log_message(report)

    def on_bot_complete(
        self,
        total_painted: int,
        limit_reached: bool,
        stopped_by_user: bool = False,
        cancelled_by_mouse: bool = False,
    ) -> None:
        """Handle bot completion and restore Start / Resume / Dry Run / Stop states."""
        self._reset_after_stop_or_finish()

        if stopped_by_user:
            self.status_label.configure(text=f"Stopped by user ({total_painted} pixels)")
            self.log_message(
                f"Bot stopped by Emergency Stop. Total pixels painted: {total_painted}"
            )
        elif cancelled_by_mouse:
            self.status_label.configure(
                text=f"Canceled by mouse ({total_painted} pixels)"
            )
            self.log_message(
                f"Bot canceled by mouse movement. Total pixels painted: {total_painted}"
            )
        elif limit_reached:
            self.status_label.configure(
                text=f"Pixel limit reached! ({total_painted} pixels)"
            )
            self.log_message(
                f"Bot stopped - pixel limit reached! Total pixels painted: {total_painted}"
            )
        else:
            # Guaranteed completion report: "[INFO] Painting completed." in
            # the Log and "Completed" status (deduplicated with the poll
            # finalizer in case it fired first).
            self._report_painting_completed(total_painted)

    def on_bot_error(self, error_message: str) -> None:
        """Handle bot error and restore Start / Resume / Dry Run / Stop states."""
        self._reset_after_stop_or_finish()
        self.status_label.configure(text=f"Error: {error_message}")
        self.log_message(f"Bot error: {error_message}")

    def on_bot_worker_finished(
        self,
        generation: int | None,
        cancelled_by_mouse: bool = False,
        stopped_by_user: bool = False,
    ) -> None:
        """Safety-net reset fired by the worker's ``finally`` block.

        The worker enqueues this after every run (normal, error, or crash) so
        the Start / Resume / Dry Run buttons and progress bar are restored even
        if the matching ``bot_complete``/``bot_error`` message was lost or the
        worker was killed by a non-Exception ``BaseException``. Idempotent: it
        only acts when the run generation is still the active one.
        """
        if getattr(self.main_window, "is_running", False):
            # Only reset if this generation is still the active run; a newer
            # run superseded this one and must not be reset by a stale message.
            active_gen = getattr(self.bot_worker, "_generation", None)
            if active_gen is not None and active_gen != generation:
                return
        self._reset_after_stop_or_finish()

        # Safety net for the status: if the run was stopped via _stop_bot and
        # its bot_complete was dropped as stale (superseded generation), the
        # status may still read "Stopping...". The worker's ``finally`` must
        # guarantee the UI never stays stuck on "Stopping..." — reset it to
        # "Stopped" here (only if it is the stuck value, so a more specific
        # completion status set by on_bot_complete/on_bot_error is preserved).
        if self.status_label is not None:
            try:
                current_text = str(self.status_label.cget("text"))
                if current_text and "Stopping" in current_text:
                    self.status_label.configure(text="Stopped")
                # If the run finished but on_bot_complete was lost and the
                # status is still the active "Painting..." state, set a clear
                # completion status: "Stopped" for mouse/ESC cancel, otherwise
                # "Completed". A more specific status from on_bot_complete is
                # preserved (it no longer reads as a running state). Match both
                # the "Painting (mode)..." launch format and the UI-poll
                # format "Painting <color>... Session progress: N / M pixels
                # (P%)" — the latter does not contain "Painting (" and was
                # previously missed, leaving the status stuck on the last
                # progress line after a hung completion.
                elif current_text and (
                    "Painting (" in current_text
                    or "Session progress:" in current_text
                    or "Dry-Run: moving" in current_text
                ):
                    final_status = (
                        "Stopped"
                        if (cancelled_by_mouse or stopped_by_user)
                        else "Completed"
                    )
                    self.status_label.configure(text=final_status)
            except Exception:
                logger.debug("Failed to reset stuck status", exc_info=True)

    def enable_start_button(self) -> None:
        """Enable buttons after successful analysis and continue pending run if any."""
        self._set_start_button_enabled(True)
        if self.dry_run_btn is not None:
            self.dry_run_btn.configure(state="normal")
        self.refresh_session_status()

        if getattr(self, "_pending_dry_run_after_analysis", False):
            self._pending_dry_run_after_analysis = False
            if self.main_window.is_running:
                self._execute_bot_start(dry_run=True)
        elif getattr(self, "_pending_start_after_analysis", False):
            self._pending_start_after_analysis = False
            if self.main_window.is_running:
                self._execute_bot_start(dry_run=False)

    def refresh_fonts(self) -> None:
        """Refresh fonts when scaling changes."""
        if hasattr(self, "cancel_info"):
            font = self.main_window.get_scaled_font(9, "italic")
            self.cancel_info.configure(font=font)

    def _add_separator(self) -> None:
        """Add visual separator."""
        ctk.CTkFrame(
            self.frame,
            height=1,
            fg_color=COLORS["border"],
            corner_radius=0,
        ).pack(fill="x", padx=20, pady=8)
