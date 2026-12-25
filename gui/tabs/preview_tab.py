"""Preview tab for displaying Dry-Run visual diffs, debug images, and analysis stats."""

from __future__ import annotations

import os
import tkinter as tk
from typing import Any

import customtkinter as ctk
import numpy as np
from PIL import Image, ImageTk

from core.color_detection import DEFAULT_PALETTE_DEBUG_IMAGE
from core.config import resolve_writable_path
from core.image_analysis import DEFAULT_SIZE_DEBUG_IMAGE
from core.paint_planner import DEFAULT_DRY_RUN_IMAGE
from core.site_counter import DEFAULT_COUNTER_DEBUG_IMAGE
from gui.theme import (
    CARD_STYLE,
    COLORS,
    OPTION_MENU_STYLE,
    SECONDARY_BUTTON_STYLE,
    TITLE_LABEL_STYLE,
)

PREVIEW_MAX_WIDTH: int = 640
PREVIEW_MAX_HEIGHT: int = 420


class PreviewTab:
    """Preview tab for showing debug images, Dry-Run diff previews, and analysis results."""

    image_var: Any = None
    image_label: Any = None
    stats_text: Any = None
    _last_dry_run_report: str | None = None
    _last_dry_run_image_path: str | None = None
    _last_dry_run_image_rgb: Any = None

    def __init__(self, parent: Any, main_window: Any) -> None:
        """Initialize the preview and debug tab."""
        self.parent = parent
        self.main_window = main_window
        self.data_manager = main_window.data_manager

        self.frame = ctk.CTkFrame(parent, fg_color="transparent")

        self.image_var = None
        self.image_label = None
        self.stats_text = None
        self._last_dry_run_report = None
        self._last_dry_run_image_path = None
        self._last_dry_run_image_rgb = None

        self._create_ui()

    def _create_ui(self) -> None:
        """Create preview tab UI."""
        self._create_image_frame()
        self._create_stats_frame()

    def _card(self, title: str) -> ctk.CTkFrame:
        """Create a rounded section card with a bold accent title."""
        card = ctk.CTkFrame(self.frame, **CARD_STYLE)  # type: ignore[arg-type]
        card.pack(fill="both", expand=True, padx=10, pady=5)
        title_label = ctk.CTkLabel(
            card, text=title, **TITLE_LABEL_STYLE  # type: ignore[arg-type]
        )
        title_label.configure(font=("Segoe UI", 10, "bold"))
        title_label.pack(anchor="w", padx=12, pady=(10, 4))
        return card

    def _create_image_frame(self) -> None:
        """Create image display frame."""
        image_frame = self._card("Debug & Dry-Run Images")

        img_select_frame = ctk.CTkFrame(
            image_frame, fg_color="transparent", corner_radius=0
        )
        img_select_frame.pack(fill="x", padx=12, pady=(0, 5))

        self.image_var = tk.StringVar(value="Dry-Run Diff")
        image_combo = ctk.CTkOptionMenu(
            img_select_frame,
            values=[
                "Dry-Run Diff",
                "Site Pixel Counter",
                "Size Estimation",
                "Palette Detection",
            ],
            command=lambda _value: self._load_debug_image(),
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        image_combo.set("Dry-Run Diff")
        image_combo.pack(side="left", padx=5)

        ctk.CTkButton(
            img_select_frame,
            text="Refresh",
            command=self._refresh_debug_images,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        ).pack(side="left", padx=5)

        legend_label = ctk.CTkLabel(
            img_select_frame,
            text="Green = planned | Orange = deferred by limit | Gray = unchanged",
            text_color=COLORS["text_muted"],
        )
        legend_label.pack(side="right", padx=5)

        self.image_label = ctk.CTkLabel(image_frame, text="No image selected")
        self.image_label.pack(expand=True)

    def _create_stats_frame(self) -> None:
        """Create statistics frame."""
        stats_frame = self._card("Analysis & Dry-Run Plan")
        stats_frame.pack(fill="x", padx=10, pady=5)

        self.stats_text = ctk.CTkTextbox(
            stats_frame,
            height=10,
            state="disabled",
            fg_color=COLORS["control_fg"],
            text_color=COLORS["text"],
            border_color=COLORS["border_strong"],
            corner_radius=6,
        )
        self.stats_text.pack(fill="both", expand=True, padx=12, pady=(0, 10))

    def _display_pil_image(self, pil_img: Image.Image) -> None:
        """Resize ``pil_img`` to fit preview bounds and display it on ``image_label``."""
        img_copy = pil_img.copy()
        img_copy.thumbnail(
            (PREVIEW_MAX_WIDTH, PREVIEW_MAX_HEIGHT), Image.Resampling.LANCZOS
        )
        photo = ImageTk.PhotoImage(img_copy)
        self.image_label.configure(image=photo, text="")
        self.image_label.image = photo

    def _load_debug_image(self, event: Any = None) -> None:
        """Load and display the selected debug or Dry-Run diff image."""
        _ = event
        image_type = self.image_var.get()

        if image_type == "Dry-Run Diff":
            cached_rgb = getattr(self, "_last_dry_run_image_rgb", None)
            if isinstance(cached_rgb, np.ndarray) and cached_rgb.size > 0:
                try:
                    self._display_pil_image(Image.fromarray(cached_rgb))
                    return
                except (OSError, RuntimeError, ValueError, tk.TclError) as exc:
                    self.image_label.configure(text=f"Error rendering preview: {exc}")
                    return

        dry_run_file = (
            getattr(self, "_last_dry_run_image_path", None) or DEFAULT_DRY_RUN_IMAGE
        )
        filename_map = {
            "Dry-Run Diff": dry_run_file,
            "Site Pixel Counter": DEFAULT_COUNTER_DEBUG_IMAGE,
            "Size Estimation": DEFAULT_SIZE_DEBUG_IMAGE,
            "Palette Detection": DEFAULT_PALETTE_DEBUG_IMAGE,
        }

        filename = filename_map.get(image_type)
        if filename:
            filename = resolve_writable_path(filename)
        if filename and os.path.exists(filename):
            try:
                with Image.open(filename) as disk_img:
                    self._display_pil_image(disk_img.convert("RGB"))
            except (OSError, RuntimeError, tk.TclError) as exc:
                self.image_label.configure(text=f"Error loading image: {exc}")
        else:
            hint = (
                "Dry-Run image not found. Click 'Dry Run (Preview)' in Bot Control first."
                if image_type == "Dry-Run Diff"
                else "Image not found. Run analysis first."
            )
            self.image_label.configure(text=hint)

    def _refresh_debug_images(self) -> None:
        """Refresh debug image display."""
        self._load_debug_image()

    def show_dry_run_report(
        self,
        plan: Any,
        report: str,
        diff_image_path: str | None = None,
        diff_image_rgb: Any = None,
    ) -> None:
        """Display Dry-Run diff image and detailed per-color report in the Preview tab."""
        _ = plan
        self._last_dry_run_report = report
        if diff_image_path:
            self._last_dry_run_image_path = diff_image_path
        if isinstance(diff_image_rgb, np.ndarray) and diff_image_rgb.size > 0:
            self._last_dry_run_image_rgb = diff_image_rgb

        if self.image_var is not None:
            self.image_var.set("Dry-Run Diff")
            self._load_debug_image()

        self.update_stats()

    def update_stats(self) -> None:
        """Update statistics display with analysis metrics and latest Dry-Run report."""
        if not self.data_manager.has_analysis_data():
            return

        setup_tab = self.main_window.setup_tab
        colors_tab = self.main_window.colors_tab
        control_tab = self.main_window.control_tab

        tolerance = (
            setup_tab.tolerance_var.get()
            if setup_tab
            else self.data_manager.get_preference("color_tolerance", 1)
        )
        delay = (
            setup_tab.delay_var.get()
            if setup_tab
            else self.data_manager.get_preference("click_delay", 15)
        )
        pixel_limit = (
            control_tab.get_pixel_limit_or_last_valid()
            if control_tab
            else self.data_manager.get_preference("pixel_limit", 1000)
        )

        enabled_count = (
            len([var for var in colors_tab.color_vars.values() if var.get()])
            if colors_tab
            else 0
        )
        total_count = len(self.data_manager.color_palette)

        stats = (
            f"Analysis Results:\n\n"
            f"Pixel Size: {self.data_manager.pixel_size}x{self.data_manager.pixel_size}\n"
            f"Total Pixels Detected: {len(self.data_manager.pixel_map)}\n"
            f"Colors Found in Palette: {len(self.data_manager.color_position_map)}\n\n"
            f"Enabled Colors: {enabled_count}\n"
            f"Total Colors: {total_count}\n\n"
            f"Settings:\n"
            f"Color Tolerance: {tolerance}\n"
            f"Click Delay: {delay}ms\n"
            f"Pixel Limit: {pixel_limit}\n"
        )

        dry_run_report = getattr(self, "_last_dry_run_report", None)
        if dry_run_report:
            stats = f"{stats}\n{dry_run_report}\n"

        self.stats_text.configure(state="normal")
        self.stats_text.delete(1.0, tk.END)
        self.stats_text.insert(1.0, stats)
        self.stats_text.configure(state="disabled")
