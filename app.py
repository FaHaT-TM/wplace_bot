"""Main GUI application entry point for Place Bot."""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import queue
import subprocess
import sys
import tkinter as tk
import traceback
from datetime import datetime
from pathlib import Path
from tkinter import messagebox
from typing import Any, ClassVar

import customtkinter as ctk
from PIL import Image, ImageTk

from core import (
    DEFAULT_DEBUG_DIR,
    DEFAULT_LOGS_DIR,
    AnalysisWorker,
    BotWorker,
    DataManager,
    compute_virtual_screen_bounds,
    detect_monitors,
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

APP_TITLE = "Place Bot - Pixel Art Automation"
APP_USER_MODEL_ID = "placebot.pixelart.automation"
TITLEBAR_HEIGHT = 34
TITLEBAR_BUTTON_WIDTH = 46
TITLEBAR_MIN_WIDTH = 700
TITLEBAR_MIN_HEIGHT = 550
TRANSPARENT_COLOR = "#010101"
WINDOW_CORNER_RADIUS = 14
TITLEBAR_BG = "#161B22"
WINDOW_BG = "#0D1117"
WINDOW_BORDER = "#21262D"
TITLE_TEXT_COLOR = "#E6EDF3"
TITLEBAR_BUTTON_HOVER = "#30363D"
TITLEBAR_CLOSE_HOVER = "#DA3633"
IS_WINDOWS = sys.platform == "win32"

# Tk cursor specs for the frameless-window resize grips, per axis:
# (preferred, fallback). X11-only spec names (the sizee / sizes /
# sizenwse family) raise "bad cursor spec" on Windows Tk and crashed
# startup in v1.0.37-v1.0.39. The scrollbar double-arrow specs are valid
# everywhere; for the diagonal corner we try size_nw_se first and fall
# back to the classic bottom_right_corner spec.
RESIZE_CURSORS: dict[str, tuple[str, str]] = {
    "x": ("sb_h_double_arrow", "sb_h_double_arrow"),
    "y": ("sb_v_double_arrow", "sb_v_double_arrow"),
    "both": ("size_nw_se", "bottom_right_corner"),
}


def app_resource_path(relative: str) -> Path:
    """Resolve a bundled resource path (PyInstaller ``_MEIPASS`` aware)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    candidate = base / relative
    if candidate.exists():
        return candidate
    return Path(__file__).resolve().parent / relative


class PlaceBotGUI:
    """Main GUI application for Place Bot."""

    def __init__(self, root: tk.Tk) -> None:
        """Initialize the main window, core workers, tabs, and message queue loop."""
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry(config.get("ui.window_size", "900x700"))
        self.root.minsize(TITLEBAR_MIN_WIDTH, TITLEBAR_MIN_HEIGHT)

        if IS_WINDOWS:
            # Set the AppUserModelID before the window becomes visible so
            # the taskbar groups the window under our app icon. The
            # frameless style itself is applied later via after(10, ...)
            # (see _setup_custom_window): touching override-redirect/WinAPI
            # during CustomTkinter construction can crash startup on Win10.
            self._set_app_user_model_id()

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

        # Custom Windows frame (frameless title bar) state
        self._use_custom_frame: bool = False
        self._window_frame: ctk.CTkFrame | None = None
        self._titlebar_frame: ctk.CTkFrame | None = None
        self._maximize_button: ctk.CTkButton | None = None
        self._title_icon: ctk.CTkImage | None = None
        self._window_icon_photo: ImageTk.PhotoImage | None = None
        self._is_maximized: bool = False
        self._restore_geometry: str = ""
        self._is_minimized: bool = False
        self._saved_geometry: str = ""
        self._drag_offset_x: int = 0
        self._drag_offset_y: int = 0
        self._virtual_rect: tuple[int, int, int, int] | None = None
        self._resize_start: tuple[int, int, int, int] | None = None
        self._resize_axis: str = "both"

        # Load the app icon (window/taskbar + title-bar glyph). Must run
        # after the attribute defaults above so they don't overwrite it.
        self._setup_app_icon()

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
        if self._use_custom_frame:
            self.root.bind("<Map>", self._on_window_mapped)
            # Deferred: let CustomTkinter finish building the window first.
            self.root.after(10, self._setup_custom_window)
        else:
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
        # With the custom Windows frame the root background must stay the
        # transparent key color (otherwise rounded corners turn square
        # after a font-size change re-runs this styling).
        bg = (
            TRANSPARENT_COLOR
            if getattr(self, "_use_custom_frame", False)
            else colors["bg"]
        )
        self.root.configure(bg=bg, highlightthickness=0)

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
        if IS_WINDOWS:
            # Custom frameless window: rounded shell with a custom title bar
            # (app icon + title + menus + window buttons). Tabs and all
            # other logic below stay untouched.
            self._use_custom_frame = True
            window_frame = self._setup_custom_window_chrome()
            self._create_title_bar(window_frame)
            main_frame = ctk.CTkFrame(window_frame, fg_color="transparent")
            main_frame.pack(fill="both", expand=True)
        else:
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

        if self._use_custom_frame:
            self._create_resize_handles(main_frame)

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

    def _popup_menu(self, menu: tk.Menu, widget: ctk.CTkButton) -> None:
        """Show a ``tk.Menu`` popup anchored below ``widget``."""
        x = widget.winfo_rootx()
        y = widget.winfo_rooty() + widget.winfo_height()
        menu.tk_popup(x, y)

    def _build_menus(self) -> dict[str, tk.Menu]:
        """Build the File/View/Tools/Help ``tk.Menu`` dropdowns."""
        colors = self._NEVERLOSE_COLORS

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

        return {
            "File": file_menu,
            "View": view_menu,
            "Tools": tools_menu,
            "Help": help_menu,
        }

    def _add_menu_buttons(
        self,
        parent: ctk.CTkFrame,
        *,
        height: int,
        text_color: str,
        hover_color: str,
    ) -> None:
        """Add compact File/View/Tools/Help buttons into ``parent``."""
        for label, menu in self._build_menus().items():
            btn = ctk.CTkButton(
                parent,
                text=label,
                width=45,
                height=height,
                fg_color="transparent",
                hover_color=hover_color,
                text_color=text_color,
                corner_radius=0,
                border_width=0,
            )
            btn.configure(command=lambda m=menu, w=btn: self._popup_menu(m, w))
            btn.pack(side="left", padx=2, pady=2)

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
        self._add_menu_buttons(
            menu_bar,
            height=24,
            text_color=colors["text_muted"],
            hover_color=colors["control"],
        )

    # -- Custom Windows window frame (frameless rounded window) -------------

    def _setup_custom_window_chrome(self) -> ctk.CTkFrame:
        """Create the rounded outer shell frame for the custom window.

        Only the shell is built here; the frameless style, transparent key
        color and taskbar pinning are applied deferred in
        ``_setup_custom_window`` once the window fully exists.
        """
        try:
            self.root.configure(bg=TRANSPARENT_COLOR, highlightthickness=0)
        except Exception:
            logging.getLogger(__name__).debug(
                "Could not set transparent root background.", exc_info=True
            )
        frame = ctk.CTkFrame(
            self.root,
            fg_color=WINDOW_BG,
            # Corner areas outside corner_radius are filled with bg_color;
            # it MUST be the exact transparent key color, otherwise CTk
            # guesses a theme grey from the plain tk.Tk parent and the
            # rounded corners show a grey halo instead of transparency.
            bg_color=TRANSPARENT_COLOR,
            corner_radius=WINDOW_CORNER_RADIUS,
            border_width=1,
            border_color=WINDOW_BORDER,
        )
        frame.pack(fill="both", expand=True, padx=2, pady=2)
        self._window_frame = frame
        return frame

    def _set_app_user_model_id(self) -> None:
        """Set the process AppUserModelID so the taskbar groups our icon."""
        if not IS_WINDOWS:
            return
        try:
            shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
            shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
            shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        except Exception:
            logging.getLogger(__name__).debug(
                "Could not set AppUserModelID.", exc_info=True
            )

    def _setup_app_icon(self) -> None:
        """Set the app icon for the window/taskbar and the title-bar glyph."""
        ico_path = app_resource_path("assets/icon.ico")
        if ico_path.exists():
            try:
                self.root.iconbitmap(default=str(ico_path))
            except Exception:  # noqa: BLE001 - icon is cosmetic, never fatal
                try:
                    self.root.iconbitmap(str(ico_path))
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Could not set .ico window icon.", exc_info=True
                    )
        png_path = app_resource_path("assets/icon.png")
        if not png_path.exists():
            return
        try:
            image = Image.open(png_path)
            self._window_icon_photo = ImageTk.PhotoImage(
                image.resize((32, 32), Image.Resampling.LANCZOS)
            )
            self.root.wm_iconphoto(True, self._window_icon_photo)  # type: ignore[arg-type]
            title_image = image.resize((24, 24), Image.Resampling.LANCZOS)
            self._title_icon = ctk.CTkImage(
                light_image=title_image, dark_image=title_image, size=(24, 24)
            )
        except Exception as exc:  # noqa: BLE001 - icon is cosmetic, never fatal
            logging.getLogger(__name__).debug("Could not load app icon: %s", exc)

    def _create_title_bar(self, parent: ctk.CTkFrame) -> None:
        """Create the custom title bar: icon, title, menus, window buttons."""
        bar = ctk.CTkFrame(
            parent,
            height=TITLEBAR_HEIGHT,
            fg_color=TITLEBAR_BG,
            corner_radius=WINDOW_CORNER_RADIUS,
        )
        bar.pack(fill="x", side="top")
        bar.pack_propagate(False)
        self._titlebar_frame = bar

        if self._title_icon is not None:
            ctk.CTkLabel(bar, image=self._title_icon, text="").pack(
                side="left", padx=(10, 4), pady=5
            )
        ctk.CTkLabel(
            bar,
            text=APP_TITLE,
            text_color=TITLE_TEXT_COLOR,
            font=ctk.CTkFont(size=12),
        ).pack(side="left", padx=(0, 8), pady=7)

        # Compact File/View/Tools/Help menus inside the title bar.
        self._add_menu_buttons(
            bar,
            height=24,
            text_color=TITLE_TEXT_COLOR,
            hover_color=TITLEBAR_BUTTON_HOVER,
        )

        # Window control buttons (minimize / maximize-restore / close).
        buttons = ctk.CTkFrame(bar, fg_color="transparent")
        buttons.pack(side="right")

        def _window_button(
            text: str, command: Any, hover: str = TITLEBAR_BUTTON_HOVER
        ) -> ctk.CTkButton:
            btn = ctk.CTkButton(
                buttons,
                text=text,
                width=TITLEBAR_BUTTON_WIDTH,
                height=TITLEBAR_HEIGHT,
                corner_radius=0,
                fg_color="transparent",
                hover_color=hover,
                text_color=TITLE_TEXT_COLOR,
                font=ctk.CTkFont(size=13),
                command=command,
            )
            btn.pack(side="left")
            return btn

        _window_button("—", self._minimize_window)
        self._maximize_button = _window_button("□", self._toggle_maximize)
        _window_button("✕", self._on_closing, hover=TITLEBAR_CLOSE_HOVER)

        # Dragging by empty title-bar areas moves the window; double-click
        # toggles maximize/restore (window buttons excluded).
        self._bind_titlebar_drag(bar)

    def _bind_titlebar_drag(self, widget: tk.Misc) -> None:
        """Bind drag/double-click handlers to ``widget`` and its children.

        Buttons (menus and window controls) are skipped so their clicks keep
        working; CTk widgets are composite, hence the recursive walk.
        """
        if isinstance(widget, ctk.CTkButton):
            return
        widget.bind("<ButtonPress-1>", self._on_titlebar_drag_start)
        widget.bind("<B1-Motion>", self._on_titlebar_drag_motion)
        widget.bind("<Double-Button-1>", self._on_titlebar_double_click)
        for child in widget.winfo_children():
            self._bind_titlebar_drag(child)

    def _on_titlebar_drag_start(self, event: tk.Event) -> None:
        """Record the grab offset when a title-bar drag begins."""
        if self._is_maximized:
            return
        self._drag_offset_x = event.x_root - self.root.winfo_x()
        self._drag_offset_y = event.y_root - self.root.winfo_y()
        self._virtual_rect = self._compute_virtual_rect()

    def _on_titlebar_drag_motion(self, event: tk.Event) -> None:
        """Move the frameless window while dragging the title bar.

        Bounds are the full virtual desktop (all monitors), not the
        primary screen: secondary monitors may start beyond the primary
        width or at negative coordinates. Only a small grabbable strip
        of the window is kept on-screen so it can never be lost.
        """
        if self._is_maximized:
            return
        x = event.x_root - self._drag_offset_x
        y = event.y_root - self._drag_offset_y
        left, top, vwidth, vheight = (
            self._virtual_rect or self._compute_virtual_rect()
        )
        width = self.root.winfo_width()
        x = max(left - width + 120, min(x, left + vwidth - 120))
        y = max(top, min(y, top + vheight - 40))
        self.root.geometry(f"{x:+d}{y:+d}")

    def _on_titlebar_double_click(self, _event: tk.Event) -> None:
        """Toggle maximize/restore on title-bar double-click."""
        self._toggle_maximize()

    def _minimize_window(self) -> None:
        """Minimize to the taskbar via Tk iconify (restored by taskbar click).

        Neither plain approach works on a frameless Windows window:
        ``iconify()`` raises ``TclError`` ("can't iconify ...
        override-redirect flag set"), and minimizing through WinAPI
        without ``WS_MINIMIZEBOX`` leaves a clipped mini-frame hanging.
        So: save the geometry, temporarily drop override-redirect,
        iconify like a normal window, and let the ``<Map>`` handler
        re-apply the frameless style when the window is restored.
        """
        logger = logging.getLogger(__name__)
        if not self._use_custom_frame:
            try:
                self.root.iconify()
            except Exception:
                logger.debug("iconify() failed.", exc_info=True)
            return
        try:
            self._saved_geometry = self.root.geometry()
        except Exception:
            logger.debug("Could not save geometry before minimize.", exc_info=True)
        try:
            self.root.overrideredirect(False)
            self.root.update_idletasks()
        except Exception:
            logger.debug(
                "Could not temporarily disable override-redirect.", exc_info=True
            )
        try:
            self.root.iconify()
            self._is_minimized = True
        except Exception:
            logger.debug("iconify() failed after style toggle.", exc_info=True)
            try:
                self.root.overrideredirect(True)
            except Exception:
                logger.debug(
                    "Could not re-enable override-redirect after failed "
                    "minimize.",
                    exc_info=True,
                )

    def _on_window_mapped(self, _event: tk.Event) -> None:
        """Re-apply the frameless style after the window is un-minimized.

        Bound to ``<Map>``: when the user restores the window from the
        taskbar after ``_minimize_window`` temporarily disabled
        override-redirect, put the custom frame back exactly as it was —
        override-redirect on, transparent key color, taskbar styles and
        the pre-minimize geometry.
        """
        if not getattr(self, "_is_minimized", False):
            return
        logger = logging.getLogger(__name__)
        try:
            if self.root.state() != "normal":
                return
        except Exception:
            logger.debug("Could not query window state on Map event.", exc_info=True)
            return
        self._is_minimized = False
        try:
            self.root.overrideredirect(True)
            self.root.update_idletasks()
        except Exception:
            logger.debug("Could not re-enable override-redirect.", exc_info=True)
        try:
            self.root.configure(bg=TRANSPARENT_COLOR, highlightthickness=0)
            self.root.wm_attributes("-transparentcolor", TRANSPARENT_COLOR)
        except Exception:
            logger.debug("Could not re-apply transparent key color.", exc_info=True)
        try:
            self._pin_window_to_taskbar()
        except Exception:
            logger.debug("Could not re-apply taskbar styles.", exc_info=True)
        if self._saved_geometry:
            try:
                self.root.geometry(self._saved_geometry)
            except Exception:
                logger.debug("Could not restore pre-minimize geometry.", exc_info=True)

    def _toggle_maximize(self) -> None:
        """Toggle between maximized (full screen) and restored geometry."""
        if self._is_maximized:
            self._is_maximized = False
            if self._restore_geometry:
                self.root.geometry(self._restore_geometry)
            if self._maximize_button is not None:
                self._maximize_button.configure(text="□")
            return
        self._restore_geometry = self.root.geometry()
        work_area = self._current_monitor_work_area()
        if work_area is not None:
            wx, wy, wwidth, wheight = work_area
            self.root.geometry(f"{wwidth}x{wheight}{wx:+d}{wy:+d}")
        else:
            width = self.root.winfo_screenwidth()
            height = self.root.winfo_screenheight()
            self.root.geometry(f"{width}x{height}+0+0")
        self._is_maximized = True
        if self._maximize_button is not None:
            self._maximize_button.configure(text="❐")

    def _create_resize_handles(self, parent: ctk.CTkFrame) -> None:
        """Add invisible SE/E/S resize grips for the frameless window.

        Cursor specs must be cross-platform Tk names: X11-only names raise
        ``bad cursor spec`` on Windows Tk and crashed startup. Each grip
        tries its preferred spec, then a guaranteed-valid fallback, then
        no cursor at all — widget creation is wrapped in ``try`` so no
        cursor spec can ever abort GUI startup again.
        """

        def _grip(axis: str, **place_kw: Any) -> tk.Frame:
            grip: tk.Frame | None = None
            for cursor in RESIZE_CURSORS[axis]:
                try:
                    grip = tk.Frame(parent, bg=WINDOW_BG, cursor=cursor)
                    break
                except tk.TclError:
                    logging.getLogger(__name__).debug(
                        "Invalid Tk cursor spec %r for resize grip; "
                        "trying next fallback.",
                        cursor,
                        exc_info=True,
                    )
            if grip is None:
                grip = tk.Frame(parent, bg=WINDOW_BG)
            grip.place(**place_kw)

            def _on_press(event: tk.Event, _axis: str = axis) -> None:
                self._on_resize_press(event, _axis)

            grip.bind("<ButtonPress-1>", _on_press)
            grip.bind("<B1-Motion>", self._on_resize_motion)
            return grip

        _grip("x", relx=1.0, rely=0.0, anchor="ne", width=6, relheight=1.0)
        _grip("y", relx=0.0, rely=1.0, anchor="sw", relwidth=1.0, height=6)
        _grip("both", relx=1.0, rely=1.0, anchor="se", width=18, height=18)

    def _on_resize_press(self, event: tk.Event, axis: str) -> None:
        """Record the start point/size for an edge/corner resize drag."""
        self._resize_axis = axis
        self._resize_start = (
            event.x_root,
            event.y_root,
            self.root.winfo_width(),
            self.root.winfo_height(),
        )

    def _on_resize_motion(self, event: tk.Event) -> None:
        """Resize the frameless window from an edge/corner grip drag."""
        if self._resize_start is None or self._is_maximized:
            return
        start_x, start_y, start_w, start_h = self._resize_start
        width, height = start_w, start_h
        if self._resize_axis in ("x", "both"):
            width = max(TITLEBAR_MIN_WIDTH, start_w + event.x_root - start_x)
        if self._resize_axis in ("y", "both"):
            height = max(TITLEBAR_MIN_HEIGHT, start_h + event.y_root - start_y)
        self.root.geometry(f"{width}x{height}")

    def _compute_virtual_rect(self) -> tuple[int, int, int, int]:
        """Virtual-desktop rect ``(left, top, width, height)`` over all monitors.

        Uses the existing multi-monitor detection (``GetSystemMetrics``
        ``SM_XVIRTUALSCREEN`` etc. on Windows), so dragging works across
        every display — including monitors left of the primary (negative
        coordinates). Falls back to the primary screen size if detection
        is unavailable.
        """
        try:
            return compute_virtual_screen_bounds(detect_monitors())
        except Exception:
            logging.getLogger(__name__).debug(
                "Could not detect monitors; using primary screen for drag bounds.",
                exc_info=True,
            )
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _current_monitor_work_area(self) -> tuple[int, int, int, int] | None:
        """Work area ``(x, y, width, height)`` of the window's current monitor.

        ``MonitorFromWindow`` + ``GetMonitorInfoW`` -> ``rcWork`` keeps the
        maximized window on the monitor it is currently on and clear of
        the Windows taskbar. ``None`` when unavailable (the caller then
        falls back to the primary screen size).
        """
        if not IS_WINDOWS:
            return None
        try:

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_ulong),
                    ("rcMonitor", _RECT),
                    ("rcWork", _RECT),
                    ("dwFlags", ctypes.c_ulong),
                ]

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            hmonitor = user32.MonitorFromWindow(self.root.winfo_id(), 2)
            if not hmonitor:
                return None
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            user32.GetMonitorInfoW.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_MONITORINFO),
            ]
            user32.GetMonitorInfoW.restype = ctypes.c_int
            if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                return None
            rc = info.rcWork
            width = int(rc.right - rc.left)
            height = int(rc.bottom - rc.top)
            if width <= 0 or height <= 0:
                return None
            return (int(rc.left), int(rc.top), width, height)
        except Exception:
            logging.getLogger(__name__).debug(
                "Could not query current monitor work area.", exc_info=True
            )
            return None

    def _setup_custom_window(self) -> None:
        """Apply the frameless rounded style once the window exists.

        Deferred via ``after(10, ...)`` from ``__init__`` so CustomTkinter
        finishes creating the window first — touching override-redirect /
        WinAPI / HWND during construction can crash startup on Windows 10.
        Every step is isolated in its own ``try`` block: a failure is logged
        and never aborts application startup.
        """
        if not IS_WINDOWS or not self._use_custom_frame:
            return
        logger = logging.getLogger(__name__)
        try:
            self.root.update_idletasks()
        except Exception:
            logger.debug(
                "update_idletasks before custom window setup failed.",
                exc_info=True,
            )
        try:
            self.root.overrideredirect(True)
        except Exception:
            logger.debug("Could not enable override-redirect.", exc_info=True)
        try:
            # Root background, shell bg_color and the colorkey must all be
            # the exact same hex (#010101), otherwise the areas outside
            # the rounded corners show a grey halo instead of transparency.
            self.root.configure(bg=TRANSPARENT_COLOR, highlightthickness=0)
        except Exception:
            logger.debug(
                "Could not re-assert transparent root background.", exc_info=True
            )
        try:
            self.root.wm_attributes("-transparentcolor", TRANSPARENT_COLOR)
        except Exception:
            logger.debug("Could not set -transparentcolor.", exc_info=True)
        try:
            self._pin_window_to_taskbar()
        except Exception:
            logger.debug("Could not pin window to the taskbar.", exc_info=True)
        # Re-map so the style changes (frameless, taskbar button) take effect.
        for remap in (self.root.withdraw, self.root.deiconify, self.root.lift):
            try:
                remap()
            except Exception:
                logger.debug("Window re-map step failed.", exc_info=True)

    def _pin_window_to_taskbar(self) -> None:
        """Give the frameless window a taskbar button (WS_EX_APPWINDOW).

        ``overrideredirect`` windows are tool windows by default; clearing
        ``WS_EX_TOOLWINDOW`` and setting ``WS_EX_APPWINDOW`` makes minimize
        and restore-via-taskbar-icon work like a normal window.
        """
        hwnd = self.root.winfo_id()
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_int
        user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        user32.SetWindowLongW.restype = ctypes.c_int
        exstyle = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        exstyle = (exstyle & ~0x00000080) | 0x00040000  # ^TOOLWINDOW | APPWINDOW
        user32.SetWindowLongW(hwnd, -20, exstyle)
        # WS_MINIMIZEBOX so taskbar clicks on the app icon minimize and
        # restore the window like a normal top-level window.
        style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
        user32.SetWindowLongW(hwnd, -16, style | 0x00020000)  # WS_MINIMIZEBOX
        # SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED |
        # SWP_NOOWNERZORDER — apply the new extended style immediately.
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020 | 0x0200)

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
            paint_order_var = getattr(self.control_tab, "paint_order_var", None)
            if paint_order_var is not None:
                self.data_manager.update_preference(
                    "paint_order", paint_order_var.get()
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
            self.control_tab.on_bot_worker_finished(
                generation,
                cancelled_by_mouse=bool(message.get("cancelled_by_mouse", False)),
                stopped_by_user=bool(message.get("stopped_by_user", False)),
            )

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
