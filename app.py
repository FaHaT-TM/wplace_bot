"""Main GUI application entry point for Place Bot."""

from __future__ import annotations

import functools
import logging
import os
import queue
import subprocess
import sys
import tkinter as tk
import traceback
from datetime import datetime
from tkinter import messagebox
from typing import Any, ClassVar

import customtkinter as ctk

from core import (
    DEFAULT_DEBUG_DIR,
    DEFAULT_LOGS_DIR,
    AnalysisWorker,
    BotWorker,
    DataManager,
    format_duration,
    get_config,
    get_logger,
    resolve_writable_path,
)
from gui.tabs import ColorsTab, ControlTab, PreviewTab, SetupTab

config = get_config()

MAX_MESSAGES_PER_CYCLE: int = 50
QUEUE_PROCESS_INTERVAL: int = 100  # milliseconds
WORKER_JOIN_TIMEOUT_SECONDS: float = 1.0


class PlaceBotGUI:
    """Main GUI application for Place Bot."""

    def __init__(self, root: tk.Tk) -> None:
        """Initialize the main window, core workers, tabs, and message queue loop."""
        self.root = root
        self.root.title("Place Bot - Pixel Art Automation")
        self.root.geometry(config.get("ui.window_size", "900x700"))
        self.root.minsize(700, 550)

        try:
            self.root.tk.call("tk", "scaling", 1.0)
        except tk.TclError:
            pass

        self._center_window()

        # Thread-safe communication queue MUST exist before attaching logger callback
        self.message_queue: queue.Queue[dict[str, Any]] = queue.Queue()

        # Initialize core components
        self.data_manager = DataManager()
        self.analysis_worker = AnalysisWorker(self.data_manager)
        self.bot_worker = BotWorker(self.data_manager)
        # Generation of the most recent analysis that reported completion.
        # Used to suppress a late watchdog ``analysis_error`` for a run whose
        # ``analysis_complete`` was already delivered (e.g. the analysis worker
        # got stuck in the best-effort debug-image save after enqueuing it).
        self._last_completed_analysis_generation: int | None = None
        self.logger = get_logger()
        self.logger.set_gui_callback(self._gui_log_callback)

        # Font scaling (load from settings, default to Extra Large 125%)
        self.font_scale: float = float(
            self.data_manager.user_settings["preferences"].get("font_scale", 1.25)
        )

        self._setup_styling()

        # State variables
        self.is_running: bool = False

        # Tab references
        self.notebook: ctk.CTkSegmentedButton | None = None
        self.setup_tab: SetupTab | None = None
        self.colors_tab: ColorsTab | None = None
        self.control_tab: ControlTab | None = None
        self.preview_tab: PreviewTab | None = None

        # Setup UI and start processing
        self.setup_ui()
        self.load_saved_regions()
        self._setup_cleanup()
        self._setup_keyboard_shortcuts()
        self.process_queue()
        self.root.after(250, self._trigger_startup_site_sync)
        self._apply_dark_titlebar()

    def _trigger_startup_site_sync(self) -> None:
        """Asynchronously check and sync Pixel Limit from wplace.live on startup.

        Only runs when automatic site counter sync is enabled on the Control tab;
        the manual "Sync with Site" button always stays available.
        """
        if self.control_tab is not None and self.control_tab.auto_sync_enabled:
            self.control_tab.request_site_limit_sync(phase="startup")

    def _center_window(self) -> None:
        """Center the window on screen."""
        self.root.update_idletasks()
        width = self.root.winfo_width()
        height = self.root.winfo_height()
        x = (self.root.winfo_screenwidth() // 2) - (width // 2)
        y = (self.root.winfo_screenheight() // 2) - (height // 2)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    # Neverlose V4 dark palette tokens (CustomTkinter widget defaults).
    _NEVERLOSE_COLORS: ClassVar[dict[str, str]] = {
        "bg": "#080C14",
        "shell": "#0D131F",
        "surface": "#0D131F",
        "surface_alt": "#121927",
        "card": "#0D131F",
        "control": "#1A2436",
        "control_btn": "#1E293B",
        "control_fg": "#131B2B",
        "border": "#1B263B",
        "border_strong": "#26334D",
        "element": "#0095FF",
        "element_hover": "#1C273D",
        "text": "#F0F4F8",
        "text_muted": "#94A3B8",
        "text_faint": "#64748B",
        "success": "#3ECF8E",
        "error": "#F26D6D",
        "warning": "#F0A84F",
        "info": "#66A4FF",
    }

    def _setup_styling(self) -> None:
        """Apply the Neverlose V4 dark theme via CustomTkinter defaults."""
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        colors = self._NEVERLOSE_COLORS
        self.root.configure(bg=colors["bg"], highlightthickness=0)

    def _setup_keyboard_shortcuts(self) -> None:
        """Setup keyboard shortcuts including Ctrl+S and ESC Emergency Stop."""
        self.root.bind("<Control-s>", lambda e: self.save_user_settings())
        self.root.bind("<Escape>", lambda e: self.emergency_stop())

    def emergency_stop(self) -> None:
        """Trigger Emergency Stop if the bot or reanalysis is running."""
        if self.is_running and self.control_tab is not None:
            self.control_tab._stop_bot()

    def _setup_cleanup(self) -> None:
        """Setup window close cleanup handler."""
        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)

    def _on_closing(self) -> None:
        """Gracefully stop background workers, persist settings, and close the window."""
        self.logger.set_gui_callback(None)

        self.analysis_worker.stop_analysis()
        self.bot_worker.stop_bot()

        for worker_thread in (self.analysis_worker.thread, self.bot_worker.thread):
            if worker_thread is not None and worker_thread.is_alive():
                worker_thread.join(timeout=WORKER_JOIN_TIMEOUT_SECONDS)

        self.data_manager.save_progress_checkpoint(status="stopped_by_user")
        self.save_user_settings()
        config.save()
        close_fn = getattr(self.logger, "close", None)
        if callable(close_fn):
            close_fn()
        self.root.destroy()

    def _create_tabs(self, parent: ctk.CTkFrame) -> None:
        """Create all tabs and register their frames for segmented-button switching."""
        tabs: list[tuple[type[Any], str, str]] = [
            (SetupTab, "Setup", "setup_tab"),
            (ColorsTab, "Color Control", "colors_tab"),
            (PreviewTab, "Preview & Debug", "preview_tab"),
            (ControlTab, "Bot Control", "control_tab"),
        ]

        for tab_class, title, attr_name in tabs:
            tab = tab_class(parent, self)
            setattr(self, attr_name, tab)
            frame = tab.frame
            frame._tab_title = title  # type: ignore[attr-defined]
            if title == "Setup":
                frame.pack(fill="both", expand=True)

    def setup_ui(self) -> None:
        """Create the main UI layout."""
        main_frame = ctk.CTkFrame(self.root, fg_color="transparent")
        main_frame.pack(fill="both", expand=True, padx=0, pady=0)

        self._create_menu_bar(main_frame)

        content_frame = ctk.CTkFrame(main_frame, fg_color="transparent")
        content_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self.notebook = ctk.CTkSegmentedButton(
            content_frame,
            values=["Setup", "Color Control", "Preview & Debug", "Bot Control"],
            command=self._on_tab_change,
            fg_color=self._NEVERLOSE_COLORS["shell"],
            unselected_hover_color=self._NEVERLOSE_COLORS["control"],
            selected_color=self._NEVERLOSE_COLORS["element"],
            selected_hover_color=self._NEVERLOSE_COLORS["element"],
            text_color=self._NEVERLOSE_COLORS["text_muted"],
            corner_radius=6,
            height=32,
        )
        self.notebook.pack(fill="x", pady=(0, 8))

        tabs_frame = ctk.CTkFrame(content_frame, fg_color="transparent")
        tabs_frame.pack(fill="both", expand=True)
        self._create_tabs(tabs_frame)

        self._create_status_bar(main_frame)

    def _on_tab_change(self, selected: str) -> None:
        """Show the tab frame matching the selected segmented-button option."""
        for tab in (self.setup_tab, self.colors_tab, self.preview_tab, self.control_tab):
            if tab is None:
                continue
            frame = getattr(tab, "frame", None)
            if frame is None:
                continue
            if getattr(frame, "_tab_title", None) == selected:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()

    def show_preview_tab(self) -> None:
        """Switch the main tab view to the Preview & Debug tab."""
        if self.notebook is not None and self.preview_tab is not None:
            frame = self.preview_tab.frame
            try:
                # CTkSegmentedButton uses set(); a plain notebook-like object
                # exposes select(frame). Support both.
                if hasattr(self.notebook, "select"):
                    self.notebook.select(frame)
                else:
                    self.notebook.set("Preview & Debug")
            except (tk.TclError, AttributeError):
                pass

    def _create_status_bar(self, parent: ctk.CTkFrame) -> None:
        """Create status bar at bottom."""
        separator = ctk.CTkFrame(
            parent, height=1, fg_color=self._NEVERLOSE_COLORS["border"], corner_radius=0
        )
        separator.pack(fill="x", padx=10, pady=(0, 5))

        self.status_frame = ctk.CTkFrame(
            parent, fg_color=self._NEVERLOSE_COLORS["shell"], corner_radius=6
        )
        self.status_frame.pack(fill="x", padx=10, pady=(0, 8))

        self.status_label = ctk.CTkLabel(
            self.status_frame, text="Ready", text_color=self._NEVERLOSE_COLORS["info"]
        )
        self.status_label.pack(side="left", padx=10, pady=6)

    def _create_menu_bar(self, parent: ctk.CTkFrame) -> None:
        """Create a dark custom menu bar with File/View/Tools/Help dropdowns."""
        colors = self._NEVERLOSE_COLORS
        menu_bar = ctk.CTkFrame(
            parent,
            height=28,
            fg_color=colors["bg"],
            corner_radius=0,
        )
        menu_bar.pack(fill="x", side="top")

        def _popup(menu: tk.Menu, widget: ctk.CTkButton) -> None:
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() + widget.winfo_height()
            menu.tk_popup(x, y)

        def _make_menu() -> tk.Menu:
            return tk.Menu(
                self.root,
                bg=colors["shell"],
                fg=colors["text"],
                activebackground=colors["element"],
                activeforeground="#FFFFFF",
                tearoff=0,
                bd=1,
                relief="flat",
            )

        # File menu
        file_menu = _make_menu()
        file_menu.add_command(
            label="Save Settings",
            command=self.save_user_settings,
            accelerator="Ctrl+S",
        )
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_closing)

        # View menu (with Font Size submenu)
        view_menu = _make_menu()
        font_menu = _make_menu()
        view_menu.add_cascade(label="Font Size", menu=font_menu)

        for label, scale in (
            ("Tiny (80%)", 0.8),
            ("Small (90%)", 0.9),
            ("Normal (100%)", 1.0),
            ("Large (120%)", 1.2),
            ("Extra Large (125%)", 1.25),
            ("Huge (150%)", 1.5),
            ("Giant (200%)", 2.0),
        ):
            font_menu.add_command(
                label=label,
                command=functools.partial(self._change_font_size, scale),
            )

        # Tools menu
        tools_menu = _make_menu()
        tools_menu.add_command(label="Open Log File", command=self._open_log_file)
        tools_menu.add_command(label="Open Logs Folder", command=self._open_logs_folder)
        tools_menu.add_command(label="Open Debug Folder", command=self._open_debug_folder)

        # Help menu
        help_menu = _make_menu()
        help_menu.add_command(label="Keyboard Shortcuts", command=self._show_shortcuts)
        help_menu.add_command(label="About", command=self._show_about)

        menus = {
            "File": file_menu,
            "View": view_menu,
            "Tools": tools_menu,
            "Help": help_menu,
        }
        for label, menu in menus.items():
            btn = ctk.CTkButton(
                menu_bar,
                text=label,
                width=45,
                height=24,
                fg_color="transparent",
                hover_color=colors["control"],
                text_color=colors["text_muted"],
                corner_radius=0,
                border_width=0,
            )
            btn.configure(command=lambda m=menu, w=btn: _popup(m, w))
            btn.pack(side="left", padx=2, pady=2)

    def _open_path_in_os(self, target_path: str, label: str) -> None:
        """Open a file or directory in the OS default viewer / file manager."""
        try:
            if os.name == "nt":
                os.startfile(target_path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.call(["open", target_path])
            else:
                subprocess.call(["xdg-open", target_path])
        except OSError as exc:
            self.logger.error(f"Could not open {label}: {exc}")

    def _open_log_file(self) -> None:
        """Open the active daily log file in the OS default viewer."""
        log_file = getattr(self.logger, "log_file_path", None) or resolve_writable_path(
            f"{DEFAULT_LOGS_DIR}/placebot_{datetime.now().strftime('%Y%m%d')}.log"
        )
        if log_file and os.path.exists(log_file):
            self._open_path_in_os(log_file, "log file")
        else:
            self.update_status("Log file not found", "warning")

    def _open_logs_folder(self) -> None:
        """Open the dedicated logs/ directory in the OS file manager."""
        logs_dir = resolve_writable_path(DEFAULT_LOGS_DIR)
        os.makedirs(logs_dir, exist_ok=True)
        self._open_path_in_os(logs_dir, "logs folder")

    def _open_debug_folder(self) -> None:
        """Open the dedicated debug/ directory in the OS file manager."""
        debug_dir = resolve_writable_path(DEFAULT_DEBUG_DIR)
        os.makedirs(debug_dir, exist_ok=True)
        self._open_path_in_os(debug_dir, "debug folder")

    def _show_shortcuts(self) -> None:
        """Show keyboard shortcuts dialog."""
        shortcuts = (
            "Keyboard Shortcuts:\n\n"
            "Ctrl+S - Save Settings\n"
            "ESC - Emergency Stop (when Place Bot window has focus)\n\n"
            "Emergency Stop:\n\n"
            "• Click 'Stop' button in Bot Control tab\n"
            "• Move mouse while bot is running"
        )
        messagebox.showinfo("Keyboard Shortcuts", shortcuts)

    def _show_about(self) -> None:
        """Show about dialog."""
        about_text = (
            "Place Bot v1.6.2\n\n"
            "Pixel Art Automation Tool for Wplace.live\n\n"
            "A Python GUI application for automating\n"
            "pixel art creation on wplace.live canvases."
        )
        messagebox.showinfo("About Place Bot", about_text)

    def _change_font_size(self, scale: float) -> None:
        """Change font size scaling."""
        self.font_scale = scale
        self._setup_styling()

        for tab in (
            self.setup_tab,
            self.colors_tab,
            self.control_tab,
            self.preview_tab,
        ):
            if tab and hasattr(tab, "refresh_fonts"):
                tab.refresh_fonts()

        self.save_user_settings()
        self.update_status(f"Font size changed to {int(scale * 100)}%", "info")

    def get_scaled_font(
        self, base_size: int, weight: str = "normal"
    ) -> tuple[str, int, str]:
        """Get scaled font tuple for tabs to use."""
        scaled_size = int(base_size * self.font_scale)
        return ("Segoe UI", scaled_size, weight)

    def show_spinner(self, widget: Any, text: str = "Loading...") -> None:
        """Show loading spinner on widget."""
        if hasattr(widget, "configure"):
            widget.configure(text=f"⟳ {text}", state="disabled")

    def hide_spinner(self, widget: Any, original_text: str) -> None:
        """Hide loading spinner and restore widget."""
        if hasattr(widget, "configure"):
            widget.configure(text=original_text, state="normal")

    def log_message(self, message: str, level: str = "info") -> None:
        """Log message and update status."""
        self.logger.info(message)
        self.update_status(message, level)

    def update_status(self, message: str, status_type: str = "info") -> None:
        """Update status bar message."""
        if hasattr(self, "status_label"):
            colors = self._NEVERLOSE_COLORS
            color_map = {
                "info": colors["info"],
                "success": colors["success"],
                "error": colors["error"],
                "warning": colors["warning"],
            }
            self.status_label.configure(
                text=message, text_color=color_map.get(status_type, colors["text"])
            )

    def _save_preferences(self) -> None:
        """Save UI preferences to data manager."""
        if self.setup_tab:
            self.data_manager.update_preference(
                "color_tolerance", self.setup_tab.tolerance_var.get()
            )
            self.data_manager.update_preference(
                "click_delay", self.setup_tab.delay_var.get()
            )

        if self.control_tab:
            self.data_manager.update_preference(
                "pixel_limit", self.control_tab.get_pixel_limit_or_last_valid()
            )
            self.data_manager.update_preference(
                "reanalyze_before_start", self.control_tab.reanalyze_var.get()
            )
            if self.control_tab.paint_mode_var is not None:
                self.data_manager.update_preference(
                    "paint_mode", self.control_tab.paint_mode_var.get()
                )

        self.data_manager.update_preference("font_scale", self.font_scale)

    def _save_color_settings(self) -> None:
        """Save color settings from colors tab."""
        if not self.colors_tab:
            return

        for color in self.data_manager.color_palette:
            color_id = str(color["id"])

            if color["name"] in self.colors_tab.color_vars:
                self.data_manager.set_color_setting(
                    color_id,
                    "enabled",
                    self.colors_tab.color_vars[color["name"]].get(),
                )

            if (
                color.get("premium", False)
                and color["name"] in self.colors_tab.bought_vars
            ):
                self.data_manager.set_color_setting(
                    color_id,
                    "bought",
                    self.colors_tab.bought_vars[color["name"]].get(),
                )

    def save_user_settings(self) -> None:
        """Save user settings including UI state."""
        self._save_preferences()
        self._save_color_settings()

    def load_saved_regions(self) -> None:
        """Load and display saved regions."""
        if self.setup_tab:
            self.setup_tab._load_saved_regions()

    def get_enabled_colors(self) -> list[dict[str, Any]]:
        """Get list of enabled and paintable colors from colors tab."""
        if self.colors_tab:
            return self.colors_tab.get_enabled_colors()
        return self.data_manager.get_paintable_colors()

    def _gui_log_callback(self, message: str) -> None:
        """Thread-safe logger callback: enqueue log line for main-thread UI delivery."""
        self.message_queue.put({"type": "log", "message": message})

    def _handle_log(self, message: dict[str, Any]) -> None:
        """Deliver queued log message to ControlTab on the Tkinter main thread."""
        if self.control_tab:
            self.control_tab.log_message(str(message["message"]))

    def _handle_analysis_complete(self, message: dict[str, Any]) -> None:
        """Handle analysis complete message."""
        generation = message.get("generation")
        if generation is not None and generation != self.analysis_worker._generation:
            return  # stale completion from a superseded analysis run
        self._last_completed_analysis_generation = generation
        if self.setup_tab:
            self.setup_tab.on_analysis_complete(message)

        pixel_count = int(message.get("pixel_count", 0) or 0)
        colors_found = int(message.get("colors_found", 0) or 0)

        # If a start is pending and the analysis found no pixels/colors, abort
        # the start cleanly instead of launching an empty paint loop.
        if (
            self.control_tab
            and self.control_tab.has_pending_start()
            and (pixel_count <= 0 or colors_found <= 0)
        ):
            error = (
                f"Analysis completed but found {pixel_count} pixels and "
                f"{colors_found} colors. Cannot start painting without "
                "analysis data."
            )
            self.control_tab.on_analysis_error(error)
            self.logger.analysis_error(error)
            self.update_status(f"Analysis failed: {error}", "error")
            return

        if self.control_tab:
            self.control_tab.enable_start_button()
        if self.preview_tab:
            self.preview_tab.update_stats()
        self.logger.analysis_complete(message["pixel_count"], message["colors_found"])
        self.update_status(
            f"Analysis complete: {message['pixel_count']} pixels, {message['colors_found']} colors",
            "success",
        )

    def _handle_analysis_error(self, message: dict[str, Any]) -> None:
        """Handle analysis error message and reset pending bot state."""
        generation = message.get("generation")
        if generation is not None and generation != self.analysis_worker._generation:
            return  # stale error from a superseded analysis run
        if (
            generation is not None
            and generation == self._last_completed_analysis_generation
        ):
            # Completion for this generation was already delivered; a late
            # watchdog ``analysis_error`` (e.g. the worker got stuck in the
            # best-effort debug-image save after enqueuing the completion) must
            # not overwrite the success state / disable the Start button.
            return
        if self.setup_tab:
            self.setup_tab.on_analysis_error(message)
        if self.control_tab:
            self.control_tab.on_analysis_error(str(message["error"]))
        self.logger.analysis_error(message["error"])
        self.update_status(f"Analysis failed: {message['error']}", "error")

    def _handle_progress(self, message: dict[str, Any]) -> None:
        """Handle progress message."""
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale progress from a superseded bot run
        if self.control_tab:
            self.control_tab.update_progress(message["progress"], message["status"])

    def _handle_bot_complete(self, message: dict[str, Any]) -> None:
        """Handle bot complete message."""
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale completion from a superseded bot run
        total_painted = int(message.get("total_painted", 0))
        limit_reached = bool(message.get("limit_reached", False))
        cancelled_by_mouse = bool(message.get("cancelled_by_mouse", False))
        stopped_by_user = bool(message.get("stopped_by_user", False))

        if self.control_tab:
            self.control_tab.on_bot_complete(
                total_painted,
                limit_reached,
                stopped_by_user=stopped_by_user,
                cancelled_by_mouse=cancelled_by_mouse,
            )

        self.logger.bot_complete(
            total_painted,
            limit_reached,
            stopped_by_user=stopped_by_user,
            cancelled_by_mouse=cancelled_by_mouse,
        )

        if stopped_by_user:
            status_msg = f"Bot stopped by user: {total_painted} pixels painted"
            self.update_status(status_msg, "warning")
        elif cancelled_by_mouse:
            status_msg = (
                f"Bot canceled by mouse movement: {total_painted} pixels painted"
            )
            self.update_status(status_msg, "warning")
        else:
            status_msg = f"Painting complete: {total_painted} pixels" + (
                " (limit reached)" if limit_reached else ""
            )
            self.update_status(status_msg, "success")

    def _handle_bot_error(self, message: dict[str, Any]) -> None:
        """Handle bot error message."""
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale error from a superseded bot run
        if self.control_tab:
            self.control_tab.on_bot_error(message["error"])
        self.logger.bot_error(message["error"])
        self.update_status(f"Bot error: {message['error']}", "error")

    def _handle_bot_worker_finished(self, message: dict[str, Any]) -> None:
        """Handle the worker's guaranteed ``finally`` reset message.

        Safety net: the worker enqueues this after every run so the UI is
        restored even if the matching bot_complete/bot_error was lost or the
        worker died from a non-Exception BaseException. Stale generations are
        dropped.
        """
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale reset from a superseded bot run
        if self.control_tab:
            self.control_tab.on_bot_worker_finished(generation)

    def _handle_dry_run_complete(self, message: dict[str, Any]) -> None:
        """Handle Dry-Run completion message on the Tkinter main thread."""
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale dry-run completion from a superseded bot run
        plan = message["plan"]
        report = str(message["report"])
        diff_image_path = message.get("diff_image_path")
        diff_image_rgb = message.get("diff_image_rgb")
        simulated_pixels = message.get("simulated_pixels")
        stopped_by_user = bool(message.get("stopped_by_user", False))
        cancelled_by_mouse = bool(message.get("cancelled_by_mouse", False))

        if self.control_tab:
            self.control_tab.on_dry_run_complete(
                plan,
                report,
                diff_image_path,
                simulated_pixels=simulated_pixels,
                stopped_by_user=stopped_by_user,
                cancelled_by_mouse=cancelled_by_mouse,
            )
        if self.preview_tab:
            self.preview_tab.show_dry_run_report(
                plan,
                report,
                diff_image_path,
                diff_image_rgb=diff_image_rgb,
            )

        self.show_preview_tab()

        eta = format_duration(plan.estimated_seconds)
        traced = (
            plan.total_planned_pixels
            if simulated_pixels is None
            else int(simulated_pixels)
        )
        if stopped_by_user or cancelled_by_mouse:
            self.update_status(
                f"Dry-run stopped after tracing {traced}/{plan.total_planned_pixels} "
                f"pixels (0 clicks) — showing diff preview",
                "warning",
            )
        else:
            self.update_status(
                f"Dry-run complete: traced {traced} pixels across "
                f"{plan.active_color_switches} colors (ETA {eta}, 0 clicks)",
                "success",
            )

    def _handle_site_limit_synced(self, message: dict[str, Any]) -> None:
        """Handle asynchronous wplace.live pixel counter sync results on main thread."""
        generation = message.get("generation")
        if generation is not None and generation != self.bot_worker._generation:
            return  # stale sync from a superseded bot run
        reading = message.get("reading")
        phase = str(message.get("phase", "manual"))
        if self.control_tab is not None:
            self.control_tab.apply_site_counter_reading(reading, phase=phase)
        if phase == "manual":
            if reading is not None:
                self.update_status(
                    f"Synced Pixel Limit from site: {reading.available}/{reading.maximum} ({reading.source_label})",
                    "success" if int(reading.available) > 0 else "warning",
                )
            else:
                self.update_status(
                    "Site pixel counter not detected on screen — keeping current limit",
                    "warning",
                )

    def process_queue(self) -> None:
        """Process queued worker and log messages on the Tkinter main thread."""
        message_handlers = {
            "log": self._handle_log,
            "analysis_complete": self._handle_analysis_complete,
            "analysis_error": self._handle_analysis_error,
            "progress": self._handle_progress,
            "bot_complete": self._handle_bot_complete,
            "bot_error": self._handle_bot_error,
            "bot_worker_finished": self._handle_bot_worker_finished,
            "dry_run_complete": self._handle_dry_run_complete,
            "site_limit_synced": self._handle_site_limit_synced,
        }

        had_messages = False
        try:
            for _ in range(MAX_MESSAGES_PER_CYCLE):
                message = self.message_queue.get_nowait()
                had_messages = True
                handler = message_handlers.get(message["type"])
                if handler:
                    try:
                        handler(message)
                    except Exception:  # noqa: BLE001 - must not kill the drain loop
                        # Never let a single handler exception kill the drain
                        # loop: it would stop self.root.after(...) from being
                        # re-armed and freeze the whole UI (analysis/bot state,
                        # start button, site counter, etc.) permanently.
                        self.logger.error(
                            "Error handling message '%s': %s",
                            message.get("type"),
                            traceback.format_exc(),
                        )
        except queue.Empty:
            pass

        # All UI updates happen here on the Tkinter main thread. Drain tightly
        # (after(0)) while messages are pending for immediate responsiveness,
        # then fall back to a relaxed interval when idle to avoid a busy-loop.
        delay = 0 if had_messages else QUEUE_PROCESS_INTERVAL
        self.root.after(delay, self.process_queue)


    def _apply_dark_titlebar(self) -> None:
        """Apply the Windows dark title bar (immersive dark mode + caption color)."""
        try:
            self.root.update()
        except tk.TclError:
            return
        _enable_dark_titlebar(self.root)


def _enable_dark_titlebar(window: tk.Tk) -> None:
    """Set the native Windows title bar to dark via DwmSetWindowAttribute.

    Uses DWMWA_USE_IMMERSIVE_DARK_MODE (20) and, on Windows 11,
    DWMWA_CAPTION_COLOR (35) with a BGR value matching the menu bar
    (#080C14 -> 0x00140C08). Safe to call on non-Windows platforms.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        hwnd = window.winfo_id()
        dwmapi = ctypes.windll.dwmapi

        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dark_attr = wintypes.DWORD(20)
        dark_value = wintypes.DWORD(1)
        dwmapi.DwmSetWindowAttribute(
            hwnd, ctypes.byref(dark_attr), ctypes.byref(dark_value), ctypes.sizeof(dark_value)
        )

        # DWMWA_CAPTION_COLOR = 35, BGR 0x00140C08 (#080C14)
        caption_attr = wintypes.DWORD(35)
        caption_value = wintypes.DWORD(0x00140C08)
        dwmapi.DwmSetWindowAttribute(
            hwnd,
            ctypes.byref(caption_attr),
            ctypes.byref(caption_value),
            ctypes.sizeof(caption_value),
        )
    except (AttributeError, OSError, tk.TclError):
        logging.getLogger(__name__).debug(
            "Could not apply dark title bar (unsupported OS or window state).",
            exc_info=True,
        )


def _enable_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness on Windows before creating the Tk root window."""
    import sys

    if sys.platform != "win32":
        return

    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            logging.getLogger(__name__).debug(
                "Could not configure Windows DPI awareness.", exc_info=True
            )


def main() -> int:
    """Main entry point."""
    try:
        _enable_dpi_awareness()
        root = tk.Tk()
        PlaceBotGUI(root)
        root.mainloop()
    except Exception as exc:
        logging.getLogger(__name__).exception("Unhandled error starting GUI")
        logger = get_logger()
        logger.critical(f"Failed to start GUI application: {exc}")
        logger.error(
            "Please ensure tkinter is properly installed and display is available."
        )
        return 1
    return 0


if __name__ == "__main__":
    main()
