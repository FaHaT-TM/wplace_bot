"""Setup tab for multi-monitor region selection, analysis, and core parameters."""

from __future__ import annotations

import threading
import tkinter as tk
from collections.abc import Sequence
from typing import Any

import customtkinter as ctk

from core.analysis_worker import MAX_ANALYSIS_SECONDS
from core.config import MIN_COUNTER_REGION_DIMENSION
from core.exceptions import RegionError
from core.screen_capture import (
    MonitorInfo,
    compute_virtual_screen_bounds,
    detect_monitors,
    find_monitors_for_region,
    format_monitor_summary,
    validate_region,
)
from gui.region_selector import RegionSelector
from gui.theme import (
    CARD_STYLE,
    COLORS,
    PRIMARY_BUTTON_STYLE,
    SECONDARY_BUTTON_STYLE,
    SLIDER_STYLE,
    TITLE_LABEL_STYLE,
)


class SetupTab:
    """Setup tab for region selection and analysis."""

    def __init__(self, parent: Any, main_window: Any) -> None:
        self.parent = parent
        self.main_window = main_window
        self.data_manager = main_window.data_manager
        self.analysis_worker = main_window.analysis_worker
        self.message_queue = main_window.message_queue

        self.frame = ctk.CTkFrame(parent, fg_color="transparent")

        self.monitor_status: Any = None
        self.canvas_status: Any = None
        self.palette_status: Any = None
        self.counter_idle_status: Any = None
        self.counter_paint_status: Any = None
        self.analyze_btn: Any = None
        self.analysis_status: Any = None
        self.tolerance_var: Any = None
        self.delay_var: Any = None
        self.tolerance_label: Any = None
        self.delay_label: Any = None
        self._save_timer: Any = None

        self._create_ui()
        self._load_saved_regions()

    def _create_ui(self) -> None:
        """Create setup tab UI."""
        self._create_instructions()
        self._add_separator()
        self._create_region_selection()
        self._add_separator()
        self._create_analysis_frame()
        self._add_separator()
        self._create_settings_frame()

    def _card(self, parent: Any, title: str) -> ctk.CTkFrame:
        """Create a rounded section card with a bold accent title."""
        card = ctk.CTkFrame(parent, **CARD_STYLE)  # type: ignore[arg-type]
        card.pack(fill="x", padx=10, pady=5)
        title_label = ctk.CTkLabel(
            card, text=title, **TITLE_LABEL_STYLE  # type: ignore[arg-type]
        )
        title_label.configure(font=("Segoe UI", 10, "bold"))
        title_label.pack(anchor="w", padx=12, pady=(10, 4))
        return card

    def _create_instructions(self) -> None:
        """Create instructions card."""
        instructions_frame = self._card(self.frame, "Instructions")

        instructions_text = """How to select regions (multi-monitor supported):
1. Click 'Select Canvas', 'Select Palette', or a 'Select Counter' button
2. All connected displays will show a dark selection overlay
3. Click and drag on any monitor to select the desired region
4. Release mouse to confirm selection (regions can be on different monitors)
5. Press ESC or right-click to cancel selection

Two counter regions are optional (they override the built-in presets):
- Counter (Before Painting): the first on-screen pixel counter
- Counter (After Painting): the second on-screen pixel counter"""

        self.instructions_label = ctk.CTkLabel(
            instructions_frame,
            text=instructions_text,
            text_color=COLORS["text_muted"],
            anchor="w",
            wraplength=760,
        )
        self.instructions_label.pack(anchor="w", padx=12, pady=(0, 10))

    def _create_region_selection(self) -> None:
        """Create region selection card with display topology indicator."""
        region_frame = self._card(self.frame, "Region Selection")

        # Connected displays indicator
        displays_frame = ctk.CTkFrame(
            region_frame, fg_color="transparent", corner_radius=0
        )
        displays_frame.pack(fill="x", padx=12, pady=(0, 5))
        ctk.CTkLabel(
            displays_frame, text="Connected Displays:", text_color=COLORS["text"]
        ).pack(side="left")
        self.monitor_status = ctk.CTkLabel(
            displays_frame, text="Detecting...", text_color=COLORS["text_muted"]
        )
        self.monitor_status.pack(side="left", padx=(10, 0))
        refresh_btn = ctk.CTkButton(
            displays_frame,
            text="Refresh Displays",
            command=self._refresh_displays,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        refresh_btn.pack(side="right")
        self._create_tooltip(
            refresh_btn,
            "Re-detect connected monitors and validate selected regions",
        )

        # Canvas region
        canvas_frame = ctk.CTkFrame(
            region_frame, fg_color="transparent", corner_radius=0
        )
        canvas_frame.pack(fill="x", padx=12, pady=5)
        ctk.CTkLabel(
            canvas_frame, text="Canvas Region:", text_color=COLORS["text"]
        ).pack(side="left")
        self.canvas_status = ctk.CTkLabel(
            canvas_frame, text="Not selected", text_color=COLORS["error"]
        )
        self.canvas_status.pack(side="left", padx=(10, 0))
        canvas_btn = ctk.CTkButton(
            canvas_frame,
            text="Select Canvas",
            command=self._select_canvas_region,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        canvas_btn.pack(side="right")
        self._create_tooltip(
            canvas_btn, "Click to select the drawing area on any connected monitor"
        )

        # Palette region
        palette_frame = ctk.CTkFrame(
            region_frame, fg_color="transparent", corner_radius=0
        )
        palette_frame.pack(fill="x", padx=12, pady=5)
        ctk.CTkLabel(
            palette_frame, text="Palette Region:", text_color=COLORS["text"]
        ).pack(side="left")
        self.palette_status = ctk.CTkLabel(
            palette_frame, text="Not selected", text_color=COLORS["error"]
        )
        self.palette_status.pack(side="left", padx=(10, 0))
        palette_btn = ctk.CTkButton(
            palette_frame,
            text="Select Palette",
            command=self._select_palette_region,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        palette_btn.pack(side="right")
        self._create_tooltip(
            palette_btn,
            "Click to select the color palette area on any connected monitor",
        )

        # Counter region (before painting)
        counter_idle_frame = ctk.CTkFrame(
            region_frame, fg_color="transparent", corner_radius=0
        )
        counter_idle_frame.pack(fill="x", padx=12, pady=5)
        ctk.CTkLabel(
            counter_idle_frame,
            text="Counter Region (Before Painting):",
            text_color=COLORS["text"],
        ).pack(side="left")
        self.counter_idle_status = ctk.CTkLabel(
            counter_idle_frame, text="Not selected", text_color=COLORS["error"]
        )
        self.counter_idle_status.pack(side="left", padx=(10, 0))
        counter_idle_btn = ctk.CTkButton(
            counter_idle_frame,
            text="Select Counter (Before Painting)",
            command=self._select_counter_idle_region,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        counter_idle_btn.pack(side="right")
        self._create_tooltip(
            counter_idle_btn,
            "Click to select the first on-screen pixel counter (idle mode)",
        )

        # Counter region (after painting)
        counter_paint_frame = ctk.CTkFrame(
            region_frame, fg_color="transparent", corner_radius=0
        )
        counter_paint_frame.pack(fill="x", padx=12, pady=5)
        ctk.CTkLabel(
            counter_paint_frame,
            text="Counter Region (After Painting):",
            text_color=COLORS["text"],
        ).pack(side="left")
        self.counter_paint_status = ctk.CTkLabel(
            counter_paint_frame, text="Not selected", text_color=COLORS["error"]
        )
        self.counter_paint_status.pack(side="left", padx=(10, 0))
        counter_paint_btn = ctk.CTkButton(
            counter_paint_frame,
            text="Select Counter (After Painting)",
            command=self._select_counter_paint_region,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        counter_paint_btn.pack(side="right")
        self._create_tooltip(
            counter_paint_btn,
            "Click to select the second on-screen pixel counter (painting mode)",
        )

    def _create_analysis_frame(self) -> None:
        """Create analysis card."""
        analysis_frame = self._card(self.frame, "Analysis")

        self.analyze_btn = ctk.CTkButton(
            analysis_frame,
            text="Analyze Canvas & Palette",
            command=self._analyze_regions,
            state="disabled",
            **PRIMARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.analyze_btn.pack(padx=12, pady=(0, 5))
        self._create_tooltip(
            self.analyze_btn, "Analyze selected regions to detect pixels and colors"
        )
        self.analysis_status = ctk.CTkLabel(
            analysis_frame, text="Select regions first", text_color=COLORS["text_muted"]
        )
        self.analysis_status.pack(padx=12, pady=(0, 10))

    def _create_settings_frame(self) -> None:
        """Create settings card with sliders."""
        settings_frame = self._card(self.frame, "Settings")

        saved_tolerance = self.data_manager.user_settings["preferences"][
            "color_tolerance"
        ]
        saved_delay = self.data_manager.user_settings["preferences"]["click_delay"]

        tolerance_frame = ctk.CTkFrame(
            settings_frame, fg_color="transparent", corner_radius=0
        )
        tolerance_frame.pack(fill="x", padx=12, pady=2)
        ctk.CTkLabel(
            tolerance_frame, text="Color Tolerance:", text_color=COLORS["text"]
        ).pack(side="left")
        self.tolerance_var = tk.IntVar(value=saved_tolerance)
        tolerance_scale = ctk.CTkSlider(
            tolerance_frame,
            from_=1,
            to=20,
            variable=self.tolerance_var,
            command=self._update_tolerance_label,
            **SLIDER_STYLE,  # type: ignore[arg-type]
        )
        tolerance_scale.pack(side="right", fill="x", expand=True, padx=(10, 0))
        self._create_tooltip(
            tolerance_scale, "How closely colors must match (1=exact, 20=loose)"
        )
        self.tolerance_label = ctk.CTkLabel(
            tolerance_frame, text=str(saved_tolerance), text_color=COLORS["text"]
        )
        self.tolerance_label.pack(side="right", padx=(5, 10))

        delay_frame = ctk.CTkFrame(
            settings_frame, fg_color="transparent", corner_radius=0
        )
        delay_frame.pack(fill="x", padx=12, pady=2)
        ctk.CTkLabel(
            delay_frame, text="Click Delay (ms):", text_color=COLORS["text"]
        ).pack(side="left")
        self.delay_var = tk.IntVar(value=saved_delay)
        delay_scale = ctk.CTkSlider(
            delay_frame,
            from_=10,
            to=100,
            variable=self.delay_var,
            command=self._update_delay_label,
            **SLIDER_STYLE,  # type: ignore[arg-type]
        )
        delay_scale.pack(side="right", fill="x", expand=True, padx=(10, 0))
        self._create_tooltip(
            delay_scale, "Delay between mouse clicks in milliseconds (lower=faster)"
        )
        self.delay_label = ctk.CTkLabel(
            delay_frame, text=str(saved_delay), text_color=COLORS["text"]
        )
        self.delay_label.pack(side="right", padx=(5, 10))

    def refresh_fonts(self) -> None:
        """Refresh fonts when scaling changes."""
        if hasattr(self, "instructions_label"):
            font = self.main_window.get_scaled_font(9)
            self.instructions_label.configure(font=font)

    def _query_monitors(self) -> list[MonitorInfo]:
        """Query connected monitors and update the display status indicator."""
        monitors = detect_monitors()
        monitor_label = getattr(self, "monitor_status", None)
        if monitor_label is not None:
            if monitors:
                _, _, vw, vh = compute_virtual_screen_bounds(monitors)
                count = len(monitors)
                noun = "display" if count == 1 else "displays"
                monitor_label.configure(
                    text=f"{count} {noun} detected (Virtual desktop: {vw}x{vh})",
                    text_color=COLORS["success"] if count > 1 else COLORS["info"],
                )
            else:
                sw = self.main_window.root.winfo_screenwidth()
                sh = self.main_window.root.winfo_screenheight()
                monitor_label.configure(
                    text=f"Primary display ({sw}x{sh})", text_color=COLORS["info"]
                )
        return monitors

    def _format_region_text(
        self,
        prefix: str,
        region: tuple[int, int, int, int],
        monitors: Sequence[MonitorInfo],
    ) -> str:
        """Format region coordinates with an optional monitor badge."""
        badge = format_monitor_summary(region, monitors) if monitors else ""
        if badge:
            return f"{prefix}: {region} [{badge}]"
        return f"{prefix}: {region}"

    def _refresh_displays(self) -> None:
        """Re-query display topology and re-validate current regions."""
        self._load_saved_regions()
        self.main_window.log_message("Refreshed connected display layout")

    def _load_saved_regions(self) -> None:
        """Load and validate saved regions against all connected monitors."""
        monitors = self._query_monitors()
        fallback_screen = (
            None
            if monitors
            else (
                self.main_window.root.winfo_screenwidth(),
                self.main_window.root.winfo_screenheight(),
            )
        )

        if self.data_manager.canvas_region is not None:
            try:
                valid_canvas = validate_region(
                    self.data_manager.canvas_region,
                    name="Canvas region",
                    screen_size=fallback_screen,
                    monitors=monitors or None,
                )
                self.data_manager.canvas_region = valid_canvas
                self.canvas_status.configure(
                    text=self._format_region_text("Loaded", valid_canvas, monitors),
                    text_color=COLORS["info"],
                )
            except RegionError:
                self.data_manager.canvas_region = None
                self.canvas_status.configure(
                    text="Saved region is on a disconnected monitor - reselect",
                    text_color=COLORS["warning"],
                )

        if self.data_manager.palette_region is not None:
            try:
                valid_palette = validate_region(
                    self.data_manager.palette_region,
                    name="Palette region",
                    screen_size=fallback_screen,
                    monitors=monitors or None,
                )
                self.data_manager.palette_region = valid_palette
                self.palette_status.configure(
                    text=self._format_region_text("Loaded", valid_palette, monitors),
                    text_color=COLORS["info"],
                )
            except RegionError:
                self.data_manager.palette_region = None
                self.palette_status.configure(
                    text="Saved region is on a disconnected monitor - reselect",
                    text_color=COLORS["warning"],
                )

        if self.data_manager.counter_idle_region is not None:
            try:
                valid_idle = validate_region(
                    self.data_manager.counter_idle_region,
                    name="Counter (before painting) region",
                    screen_size=fallback_screen,
                    monitors=monitors or None,
                    min_dimension=MIN_COUNTER_REGION_DIMENSION,
                )
                self.data_manager.counter_idle_region = valid_idle
                self.counter_idle_status.configure(
                    text=self._format_region_text("Loaded", valid_idle, monitors),
                    text_color=COLORS["info"],
                )
            except RegionError:
                self.data_manager.counter_idle_region = None
                self.counter_idle_status.configure(
                    text="Saved region is on a disconnected monitor - reselect",
                    text_color=COLORS["warning"],
                )

        if self.data_manager.counter_paint_region is not None:
            try:
                valid_paint = validate_region(
                    self.data_manager.counter_paint_region,
                    name="Counter (after painting) region",
                    screen_size=fallback_screen,
                    monitors=monitors or None,
                    min_dimension=MIN_COUNTER_REGION_DIMENSION,
                )
                self.data_manager.counter_paint_region = valid_paint
                self.counter_paint_status.configure(
                    text=self._format_region_text("Loaded", valid_paint, monitors),
                    text_color=COLORS["info"],
                )
            except RegionError:
                self.data_manager.counter_paint_region = None
                self.counter_paint_status.configure(
                    text="Saved region is on a disconnected monitor - reselect",
                    text_color=COLORS["warning"],
                )

        self._check_ready_for_analysis()

    def _select_canvas_region(self) -> None:
        """Start canvas region selection across all connected monitors."""
        monitors = self._query_monitors()
        self.main_window.root.withdraw()
        RegionSelector(self._on_canvas_region_selected, monitors=monitors)

    def _select_palette_region(self) -> None:
        """Start palette region selection across all connected monitors."""
        monitors = self._query_monitors()
        self.main_window.root.withdraw()
        RegionSelector(self._on_palette_region_selected, monitors=monitors)

    def _on_canvas_region_selected(
        self, region: tuple[int, int, int, int] | None
    ) -> None:
        """Handle canvas region selection."""
        self.main_window.root.deiconify()
        monitors = self._query_monitors()
        if region:
            self.data_manager.set_canvas_region(region)
            self.canvas_status.configure(
                text=self._format_region_text("Selected", region, monitors),
                text_color=COLORS["success"],
            )
            if len(find_monitors_for_region(region, monitors)) > 1:
                self.main_window.log_message(
                    "Warning: Canvas region spans multiple monitors; ensure identical display scaling."
                )
        else:
            self.main_window.log_message("Canvas region selection canceled")
        self._check_ready_for_analysis()
        control_tab = getattr(self.main_window, "control_tab", None)
        if control_tab is not None and hasattr(control_tab, "refresh_session_status"):
            control_tab.refresh_session_status()

    def _on_palette_region_selected(
        self, region: tuple[int, int, int, int] | None
    ) -> None:
        """Handle palette region selection."""
        self.main_window.root.deiconify()
        monitors = self._query_monitors()
        if region:
            self.data_manager.set_palette_region(region)
            self.palette_status.configure(
                text=self._format_region_text("Selected", region, monitors),
                text_color=COLORS["success"],
            )
            if len(find_monitors_for_region(region, monitors)) > 1:
                self.main_window.log_message(
                    "Warning: Palette region spans multiple monitors; ensure identical display scaling."
                )
        else:
            self.main_window.log_message("Palette region selection canceled")
        self._check_ready_for_analysis()
        control_tab = getattr(self.main_window, "control_tab", None)
        if control_tab is not None and hasattr(control_tab, "refresh_session_status"):
            control_tab.refresh_session_status()

    def _select_counter_idle_region(self) -> None:
        """Start counter (before painting) region selection across all monitors."""
        monitors = self._query_monitors()
        self.main_window.root.withdraw()
        RegionSelector(self._on_counter_idle_region_selected, monitors=monitors)

    def _select_counter_paint_region(self) -> None:
        """Start counter (after painting) region selection across all monitors."""
        monitors = self._query_monitors()
        self.main_window.root.withdraw()
        RegionSelector(self._on_counter_paint_region_selected, monitors=monitors)

    def _on_counter_idle_region_selected(
        self, region: tuple[int, int, int, int] | None
    ) -> None:
        """Handle counter (before painting) region selection."""
        self.main_window.root.deiconify()
        monitors = self._query_monitors()
        if region:
            self.data_manager.set_counter_idle_region(region)
            self.counter_idle_status.configure(
                text=self._format_region_text("Selected", region, monitors),
                text_color=COLORS["success"],
            )
            self.main_window.log_message(
                "Counter (before painting) region selected - saved to settings."
            )
        else:
            self.main_window.log_message("Counter (before painting) selection canceled")

    def _on_counter_paint_region_selected(
        self, region: tuple[int, int, int, int] | None
    ) -> None:
        """Handle counter (after painting) region selection."""
        self.main_window.root.deiconify()
        monitors = self._query_monitors()
        if region:
            self.data_manager.set_counter_paint_region(region)
            self.counter_paint_status.configure(
                text=self._format_region_text("Selected", region, monitors),
                text_color=COLORS["success"],
            )
            self.main_window.log_message(
                "Counter (after painting) region selected - saved to settings."
            )
        else:
            self.main_window.log_message("Counter (after painting) selection canceled")

    def _check_ready_for_analysis(self) -> None:
        """Enable analysis button if both regions are selected, otherwise disable it."""
        if self.data_manager.canvas_region and self.data_manager.palette_region:
            self.analyze_btn.configure(state="normal")
        else:
            self.analyze_btn.configure(state="disabled")

    def _analyze_regions(self) -> None:
        """Run analysis in a background thread with a guaranteed UI reset.

        The whole analysis is wrapped in a strict ``try ... except ... finally``
        so that — no matter how the worker thread ends (success, exception, or
        a hang) — the ``finally`` block unblocks the Analyze button and resets
        the flags via ``self.after(0, ...)`` on the Tkinter main thread. All
        widget updates happen on the main thread; the worker never touches
        CustomTkinter widgets directly (which would deadlock the UI).
        """
        if getattr(self, "is_analyzing", False):
            return
        self.is_analyzing = True
        self.analyze_btn.configure(state="disabled", text="Analyzing...")
        self.analysis_status.configure(text="Running analysis...")
        self.main_window.log_message("Starting analysis...")

        worker = self.analysis_worker
        message_queue = self.message_queue
        root = self.main_window.root

        def _supervise() -> None:
            error_text: str | None = None
            try:
                # Spawn the actual analysis worker thread (generation +
                # watchdog are set up inside start_analysis). The worker
                # saves the results (pixel map / pixel size / palette colors)
                # into the data_manager — the same place Start Painting reads
                # them from — before it reports completion.
                worker.start_analysis(message_queue)
                # Wait for the worker thread to finish so the results are saved
                # before we reset the UI. Bounded so a hung worker cannot
                # block this supervisor forever — the finally below still
                # unblocks the button.
                thread = worker.thread
                if thread is not None:
                    thread.join(timeout=MAX_ANALYSIS_SECONDS + 30.0)
                # If the worker is still running after the budget, treat it as
                # a hang so the UI is unblocked with a clear error.
                if getattr(worker, "is_running", False):
                    error_text = (
                        "Analysis did not finish in time and was stopped."
                    )
            except Exception as exc:  # noqa: BLE001 - never let the thread die silently
                error_text = str(exc)
            finally:
                # Guaranteed UI reset on the Tkinter main thread.
                def _reset() -> None:
                    self.is_analyzing = False
                    # Only reset the button if it is still stuck in
                    # "Analyzing..." — the message-driven
                    # on_analysis_complete / on_analysis_error handlers may
                    # have already reset it with a more detailed status.
                    try:
                        current_text = str(self.analyze_btn.cget("text"))
                    except Exception:  # noqa: BLE001 - defensive UI read
                        current_text = ""
                    if current_text == "Analyzing..." or error_text is not None:
                        self.analyze_btn.configure(
                            state="normal", text="Analyze Canvas & Palette"
                        )
                        if error_text is not None:
                            self.analysis_status.configure(
                                text=f"Analysis failed: {error_text}"
                            )
                        else:
                            self.analysis_status.configure(text="Analysis complete!")

                root.after(0, _reset)

        threading.Thread(target=_supervise, daemon=True).start()

    def _update_tolerance_label(self, value: str | float) -> None:
        """Update tolerance value display and save."""
        self.tolerance_label.configure(text=f"{int(float(value))}")
        self._debounced_save()

    def _update_delay_label(self, value: str | float) -> None:
        """Update delay value display and save."""
        self.delay_label.configure(text=f"{int(float(value))}")
        self._debounced_save()

    def _debounced_save(self) -> None:
        """Save settings with debouncing to prevent UI freezing."""
        if getattr(self, "_save_timer", None) is not None:
            self.main_window.root.after_cancel(self._save_timer)
        self._save_timer = self.main_window.root.after(
            500, self.main_window.save_user_settings
        )

    def on_analysis_complete(self, message: dict[str, Any]) -> None:
        """Handle analysis completion from main window."""
        self.analyze_btn.configure(state="normal", text="Analyze Canvas & Palette")
        self.analysis_status.configure(
            text=(
                f"Analysis complete! Pixel size: {message['pixel_size']}, "
                f"Pixels: {message['pixel_count']}, Colors: {message['colors_found']}"
            )
        )

    def _create_tooltip(self, widget: Any, text: str) -> None:
        """Create modern styled tooltip for widget."""

        def on_enter(event: Any) -> None:
            tooltip = tk.Toplevel()
            tooltip.wm_overrideredirect(True)
            tooltip.wm_geometry(f"+{event.x_root + 15}+{event.y_root + 10}")
            tooltip.configure(bg="#11131B")

            shadow_frame = tk.Frame(tooltip, bg="#0B0D14", bd=0)
            shadow_frame.pack(fill="both", expand=True, padx=(2, 0), pady=(2, 0))

            main_frame = tk.Frame(shadow_frame, bg="#11131B", bd=1, relief="solid")
            main_frame.pack(fill="both", expand=True, padx=(0, 2), pady=(0, 2))

            label = tk.Label(
                main_frame,
                text=text,
                bg="#11131B",
                fg="#ffffff",
                font=("Segoe UI", 9),
                padx=8,
                pady=4,
            )
            label.pack()
            widget.tooltip = tooltip

        def on_leave(_event: Any) -> None:
            if hasattr(widget, "tooltip"):
                widget.tooltip.destroy()
                del widget.tooltip

        widget.bind("<Enter>", on_enter)
        widget.bind("<Leave>", on_leave)

    def _add_separator(self) -> None:
        """Add visual separator."""
        separator = ctk.CTkFrame(
            self.frame,
            height=1,
            fg_color=COLORS["border"],
            corner_radius=0,
        )
        separator.pack(fill="x", padx=20, pady=8)

    def on_analysis_error(self, message: dict[str, Any]) -> None:
        """Handle analysis error from main window."""
        self.analyze_btn.configure(state="normal", text="Analyze Canvas & Palette")
        self.analysis_status.configure(text=f"Analysis failed: {message['error']}")
