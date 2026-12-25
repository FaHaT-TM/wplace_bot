"""Colors tab for managing color palette, profiles, and bought toggles."""

from __future__ import annotations

import logging
import tkinter as tk
from typing import Any

import customtkinter as ctk

from gui.theme import (
    COLORS,
    OPTION_MENU_STYLE,
    SECONDARY_BUTTON_STYLE,
)

logger = logging.getLogger(__name__)


class ColorsTab:
    """Color control tab for enabling/disabling colors and managing profiles."""

    def __init__(self, parent: Any, main_window: Any) -> None:
        self.parent = parent
        self.main_window = main_window
        self.data_manager = main_window.data_manager

        # Create the tab frame
        self.frame = ctk.CTkFrame(parent, fg_color="transparent")

        # UI variables
        self.color_vars: dict[str, tk.BooleanVar] = {}
        self.bought_vars: dict[str, tk.BooleanVar] = {}
        self.color_labels: dict[str, Any] = {}
        self.color_widgets: list[Any] = []
        self.sort_method = "id"  # Default sort method
        self.profile_var: tk.StringVar | None = None

        # Undo system - per profile
        self.profile_undo_history: dict[str, list[dict[str, bool]]] = {}
        self.undo_button: Any = None
        self._save_timer: Any = None

        # Scrollable area
        self.canvas: Any = None
        self.scrollbar: Any = None
        self.scrollable_frame: Any = None
        self.on_mousewheel: Any = None
        self.profile_option: Any = None
        self.sort_option: Any = None

        # Create the UI
        self._create_ui()

    def _create_ui(self) -> None:
        """Create colors tab UI."""
        self._create_scrollable_frame()
        self._create_profile_controls()
        self._add_separator()
        self._create_control_buttons()
        self._add_separator()
        self._create_color_widgets()

    def _create_scrollable_frame(self) -> None:
        """Create scrollable frame for color widgets."""
        # Create scrollable frame
        self.canvas = tk.Canvas(
            self.frame,
            highlightthickness=0,
            bg=COLORS["surface"],
        )
        self.scrollbar = ctk.CTkScrollbar(
            self.frame,
            orient="vertical",
            command=self.canvas.yview,
            fg_color=COLORS["control"],
            button_color=COLORS["control_btn"],
            track_color=COLORS["control"],
            corner_radius=6,
        )
        self.scrollable_frame = tk.Frame(self.canvas, bg=COLORS["surface"])

        self.scrollable_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas.create_window((0, 0), window=self.scrollable_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        # Mouse wheel scrolling
        def on_mousewheel(event: Any) -> None:
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        def on_enter(_event: Any) -> None:
            self.canvas.focus_set()

        # Store the mousewheel handler for use in widgets
        self.on_mousewheel = on_mousewheel

        # Bind mouse wheel events
        for widget in [self.canvas, self.scrollable_frame, self.frame]:
            widget.bind("<MouseWheel>", on_mousewheel)
        self.canvas.bind("<Enter>", on_enter)

    def _create_profile_controls(self) -> None:
        """Create profile management controls."""
        profile_frame = ctk.CTkFrame(
            self.frame, fg_color="transparent", corner_radius=0
        )
        profile_frame.pack(fill="x", padx=10, pady=5)

        ctk.CTkLabel(
            profile_frame, text="Profile:", text_color=COLORS["text"]
        ).pack(side="left", padx=5)

        self.profile_var = tk.StringVar(value=self.data_manager.get_active_profile())
        self.profile_option = ctk.CTkOptionMenu(
            profile_frame,
            values=self.data_manager.get_profile_names(),
            command=lambda _value: self._on_profile_change(),
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        self.profile_option.set(self.profile_var.get())
        self.profile_option.pack(side="left", padx=5)
        self._create_tooltip(
            self.profile_option, "Switch between different color profiles"
        )

        new_btn = ctk.CTkButton(
            profile_frame,
            text="New",
            command=self._create_new_profile,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        new_btn.pack(side="left", padx=2)
        self._create_tooltip(new_btn, "Create a new color profile")

        rename_btn = ctk.CTkButton(
            profile_frame,
            text="Rename",
            command=self._rename_profile,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        rename_btn.pack(side="left", padx=2)
        self._create_tooltip(rename_btn, "Rename the current profile")

        delete_btn = ctk.CTkButton(
            profile_frame,
            text="Delete",
            command=self._delete_profile,
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        delete_btn.pack(side="left", padx=2)
        self._create_tooltip(delete_btn, "Delete the current profile")

    def _create_control_buttons(self) -> None:
        """Create control buttons."""
        control_frame = ctk.CTkFrame(
            self.frame, fg_color="transparent", corner_radius=0
        )
        control_frame.pack(fill="x", padx=10, pady=5)

        # First row - enable/disable buttons
        button_row1 = ctk.CTkFrame(
            control_frame, fg_color="transparent", corner_radius=0
        )
        button_row1.pack(fill="x", pady=2)

        buttons = [
            ("Enable All", self.enable_all_colors),
            ("Disable All", self.disable_all_colors),
            ("Free Colors", self.enable_only_free),
            ("Available Colors", self.enable_available_colors),
        ]

        button_tooltips = [
            "Enable all colors for painting",
            "Disable all colors (none will be used)",
            "Enable only free colors (no premium)",
            "Enable free colors + bought premium colors",
        ]

        for (text, command), tooltip in zip(buttons, button_tooltips):
            btn = ctk.CTkButton(
                button_row1,
                text=text,
                command=command,
                **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
            )
            btn.pack(side="left", padx=5)
            self._create_tooltip(btn, tooltip)

        # Undo button (initially hidden)
        self.undo_button = ctk.CTkButton(
            button_row1,
            text="Undo",
            command=self.undo_last_change,
            state="disabled",
            **SECONDARY_BUTTON_STYLE,  # type: ignore[arg-type]
        )
        self.undo_button.pack(side="left", padx=5)
        self._create_tooltip(self.undo_button, "Undo last bulk color operation")

        # Second row - sort controls
        sort_row = ctk.CTkFrame(
            control_frame, fg_color="transparent", corner_radius=0
        )
        sort_row.pack(fill="x", pady=2)

        ctk.CTkLabel(sort_row, text="Sort by:", text_color=COLORS["text"]).pack(
            side="left", padx=5
        )

        self.sort_var = tk.StringVar(value="id")
        self.sort_option = ctk.CTkOptionMenu(
            sort_row,
            values=["id", "name", "premium", "grayscale"],
            command=lambda _value: self._on_sort_change(),
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        self.sort_option.set("id")
        self.sort_option.pack(side="left", padx=5)
        self._create_tooltip(
            self.sort_option, "Sort colors by: ID, name, premium status, or brightness"
        )

    def _create_color_widgets(self) -> None:
        """Create color control widgets."""
        sorted_colors = self._get_sorted_colors()
        for color in sorted_colors:
            self._create_single_color_widget(color)

        # Pack canvas and scrollbar after all widgets are created
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

    def _create_single_color_widget(self, color: dict[str, Any]) -> None:
        """Create a single color widget."""
        color_frame = tk.Frame(self.scrollable_frame, bg=COLORS["surface"])
        color_frame.pack(fill="x", padx=10, pady=2)
        color_frame.bind("<MouseWheel>", self.on_mousewheel)

        # Color preview
        color_canvas = tk.Canvas(color_frame, width=30, height=20, highlightthickness=0)
        color_canvas.pack(side="left", padx=5)
        color_canvas.bind("<MouseWheel>", self.on_mousewheel)

        rgb = color["rgb"]
        hex_color = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
        color_canvas.create_rectangle(0, 0, 30, 20, fill=hex_color, outline="")

        # Load saved state from active profile
        color_id = str(color["id"])
        is_bought = (
            self.data_manager.get_color_setting(color_id, "bought", False)
            if color.get("premium", False)
            else True
        )
        default_enabled = not color.get("premium", False) or is_bought
        is_enabled = self.data_manager.get_color_setting(
            color_id, "enabled", default_enabled
        )

        # Enable/disable checkbox
        var = tk.BooleanVar(value=is_enabled)
        self.color_vars[color["name"]] = var
        checkbox = ctk.CTkCheckBox(
            color_frame,
            variable=var,
            command=self._on_color_setting_change,
            checkbox_color=COLORS["element"],
            hover_color=COLORS["control"],
            border_color=COLORS["border_strong"],
            text_color=COLORS["text"],
        )
        checkbox.pack(side="left", padx=5)
        checkbox.bind("<MouseWheel>", self.on_mousewheel)

        # Color name label
        label_text = (
            f"{color['name']} ({'Premium' if color.get('premium', False) else 'Free'})"
        )
        label_color = (
            COLORS["success"] if (not color.get("premium", False) or is_bought) else COLORS["error"]
        )

        name_label = ctk.CTkLabel(
            color_frame, text=label_text, text_color=label_color
        )
        name_label.pack(side="left", padx=5)
        name_label.bind("<MouseWheel>", self.on_mousewheel)

        # Store label reference for updates
        self.color_labels[color["name"]] = name_label

        # Bought toggle for premium colors
        if color.get("premium", False):
            bought_var = tk.BooleanVar(value=is_bought)
            self.bought_vars[color["name"]] = bought_var

            bought_checkbox = ctk.CTkCheckBox(
                color_frame,
                text="Bought",
                variable=bought_var,
                command=lambda c=color: self._toggle_bought_status(c),
                checkbox_color=COLORS["element"],
                hover_color=COLORS["control"],
                border_color=COLORS["border_strong"],
                text_color=COLORS["text"],
            )
            bought_checkbox.pack(side="left", padx=10)
            bought_checkbox.bind("<MouseWheel>", self.on_mousewheel)

    def _on_color_setting_change(self) -> None:
        """Handle color setting changes with debouncing."""
        # Use a delayed save to avoid too frequent saves
        if self._save_timer is not None:
            self.main_window.root.after_cancel(self._save_timer)
        self._save_timer = self.main_window.root.after(
            500, self.main_window.save_user_settings
        )
        self._save_current_state()

    def _toggle_bought_status(self, color: dict[str, Any]) -> None:
        """Toggle bought status and save."""
        try:
            color_name = color["name"]
            color_id = str(color["id"])
            new_bought_status = self.bought_vars[color_name].get()

            # Update using data_manager
            self.data_manager.set_color_setting(color_id, "bought", new_bought_status)
            self._update_color_label(color, new_bought_status)
        except Exception:
            logger.exception("Failed to toggle bought status for %s", color.get("name"))

    def _update_color_label(self, color: dict[str, Any], is_bought: bool) -> None:
        """Update specific color label."""
        color_name = color["name"]

        if color_name in self.color_labels:
            label_widget = self.color_labels[color_name]
            label_text = (
                f"{color_name} "
                f"({'Premium' if color.get('premium', False) else 'Free'})"
            )
            label_color = (
                COLORS["success"]
                if (not color.get("premium", False) or is_bought)
                else COLORS["error"]
            )
            label_widget.configure(text=label_text, text_color=label_color)

    def enable_all_colors(self) -> None:
        """Enable all colors."""
        self._save_current_state()
        for var in self.color_vars.values():
            var.set(True)
        self.main_window.save_user_settings()
        self._show_undo_button()

    def disable_all_colors(self) -> None:
        """Disable all colors."""
        self._save_current_state()
        for var in self.color_vars.values():
            var.set(False)
        self.main_window.save_user_settings()
        self._show_undo_button()

    def enable_only_free(self) -> None:
        """Enable only free colors."""
        self._save_current_state()
        for color in self.data_manager.color_palette:
            if not color.get("premium", False):
                if color["name"] in self.color_vars:
                    self.color_vars[color["name"]].set(True)
            else:
                if color["name"] in self.color_vars:
                    self.color_vars[color["name"]].set(False)
        self.main_window.save_user_settings()
        self._show_undo_button()

    def enable_available_colors(self) -> None:
        """Enable free colors and bought premium colors."""
        self._save_current_state()
        for color in self.data_manager.color_palette:
            if not color.get("premium", False):
                if color["name"] in self.color_vars:
                    self.color_vars[color["name"]].set(True)
            else:
                is_bought = (
                    self.bought_vars[color["name"]].get()
                    if color["name"] in self.bought_vars
                    else self.data_manager.is_color_bought(color)
                )
                if color["name"] in self.color_vars:
                    self.color_vars[color["name"]].set(is_bought)
        self.main_window.save_user_settings()
        self._show_undo_button()

    def _get_sorted_colors(self) -> list[dict[str, Any]]:
        """Return palette colors sorted by the selected method."""
        return sorted(
            self.data_manager.color_palette, key=lambda c: self._sort_key(c)
        )

    def _sort_key(self, color: dict[str, Any]) -> Any:
        """Compute the sort key for a color."""
        method = self.sort_var.get() if self.sort_var is not None else "id"
        if method == "id":
            return color.get("id", 0)
        if method == "name":
            return color.get("name", "")
        if method == "premium":
            return (not color.get("premium", False), color.get("id", 0))
        if method == "grayscale":
            return self._get_grayscale_value(color.get("rgb", (0, 0, 0)))
        return color.get("id", 0)

    def _get_grayscale_value(self, rgb: tuple[int, int, int]) -> int:
        """Return grayscale (brightness) value for RGB."""
        return int(0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2])

    def _on_sort_change(self, event: Any = None) -> None:
        """Handle sort order change."""
        _ = event
        if self.sort_var is not None:
            self.sort_method = self.sort_var.get()
        self._refresh_color_widgets()

    def _on_profile_change(self, event: Any = None) -> None:
        """Handle profile change."""
        _ = event
        if self.profile_var is not None:
            self.data_manager.set_active_profile(self.profile_var.get())
        self._refresh_color_widgets()
        self.main_window.save_user_settings()

    def _create_new_profile(self) -> None:
        """Create a new profile dialog."""
        dialog = ProfileCreationDialog(self.frame, self.data_manager)
        result = dialog.show()
        if result:
            name, copy_from = result
            if self.data_manager.create_profile(name, copy_from):
                self._update_profile_combo()
                if self.profile_var is not None:
                    self.profile_var.set(name)

    def _rename_profile(self) -> None:
        """Rename current profile dialog."""
        from tkinter import simpledialog

        assert self.profile_var is not None
        current = self.profile_var.get()
        if current == "Default":
            from tkinter import messagebox

            messagebox.showwarning("Warning", "Cannot rename Default profile")
            return

        new_name = simpledialog.askstring(
            "Rename Profile", f"Rename '{current}' to:", initialvalue=current
        )
        if new_name and self.data_manager.rename_profile(current, new_name):
            self._update_profile_combo()
            self.profile_var.set(new_name)

    def _delete_profile(self) -> None:
        """Delete current profile dialog."""
        from tkinter import messagebox

        assert self.profile_var is not None
        current = self.profile_var.get()
        if current == "Default":
            messagebox.showwarning("Warning", "Cannot delete Default profile")
            return

        if messagebox.askyesno(
            "Delete Profile", f"Delete profile '{current}'?"
        ) and self.data_manager.delete_profile(current):
            self._update_profile_combo()
            self.profile_var.set("Default")
            self._refresh_color_widgets()

    def _update_profile_combo(self) -> None:
        """Update profile option menu values."""
        if self.profile_option is not None:
            self.profile_option.configure(values=self.data_manager.get_profile_names())

    def _refresh_color_widgets(self) -> None:
        """Refresh color widgets after profile change."""
        # Clear existing widgets
        for widget in self.scrollable_frame.winfo_children():
            widget.destroy()

        # Clear variables
        self.color_vars.clear()
        self.bought_vars.clear()
        self.color_labels.clear()

        # Recreate widgets with new profile data
        sorted_colors = self._get_sorted_colors()
        for color in sorted_colors:
            self._create_single_color_widget(color)

    def _save_current_state(self) -> None:
        """Save current color state for undo."""
        profile = self.data_manager.get_active_profile()
        if profile not in self.profile_undo_history:
            self.profile_undo_history[profile] = []

        state = {}
        for name, var in self.color_vars.items():
            state[name] = var.get()

        self.profile_undo_history[profile].append(state)
        if len(self.profile_undo_history[profile]) > 5:  # Keep last 5 states
            self.profile_undo_history[profile].pop(0)

    def _show_undo_button(self) -> None:
        """Show and enable undo button."""
        self._update_undo_button_state()

    def _update_undo_button_state(self) -> None:
        """Update undo button state based on current profile history."""
        if not self.undo_button:
            return

        profile = self.data_manager.get_active_profile()
        has_history = (
            profile in self.profile_undo_history
            and len(self.profile_undo_history[profile]) > 0
        )

        self.undo_button.config(state="normal" if has_history else "disabled")

    def undo_last_change(self) -> None:
        """Restore previous color state."""
        profile = self.data_manager.get_active_profile()
        if (
            profile not in self.profile_undo_history
            or not self.profile_undo_history[profile]
        ):
            return

        last_state = self.profile_undo_history[profile].pop()
        for name, value in last_state.items():
            if name in self.color_vars:
                self.color_vars[name].set(value)

        # Update undo button state
        self._update_undo_button_state()
        self.main_window.save_user_settings()

    def _create_tooltip(self, widget: Any, text: str) -> None:
        """Create modern styled tooltip for widget."""

        def on_enter(event: Any) -> None:
            tooltip = tk.Toplevel()
            tooltip.wm_overrideredirect(True)
            tooltip.wm_geometry(f"+{event.x_root + 15}+{event.y_root + 10}")
            tooltip.configure(bg="#11131B")

            # Add subtle shadow effect with frame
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
        ctk.CTkFrame(
            self.frame,
            height=1,
            fg_color=COLORS["border"],
            corner_radius=0,
        ).pack(fill="x", padx=20, pady=8)

    def refresh_fonts(self) -> None:
        """Refresh fonts when scaling changes."""
        self._refresh_color_widgets()

    def get_enabled_colors(self) -> list[dict[str, Any]]:
        """Get list of enabled and paintable (free or bought premium) colors."""
        enabled_colors: list[dict[str, Any]] = []
        for color in self.data_manager.color_palette:
            color_name = color["name"]
            color_id = str(color["id"])
            is_enabled = (
                self.color_vars[color_name].get()
                if color_name in self.color_vars
                else self.data_manager.get_color_setting(color_id, "enabled", True)
            )
            if not is_enabled:
                continue

            if color.get("premium", False):
                is_bought = (
                    self.bought_vars[color_name].get()
                    if color_name in self.bought_vars
                    else self.data_manager.is_color_bought(color)
                )
                if not is_bought:
                    continue

            enabled_colors.append(color)
        return enabled_colors


class ProfileCreationDialog:
    """Dialog for creating new profiles with copy option."""

    def __init__(self, parent: Any, data_manager: Any) -> None:
        self.parent = parent
        self.data_manager = data_manager
        self.result: tuple[str, str | None] | None = None

    def show(self) -> tuple[str, str | None] | None:
        """Show dialog and return (name, copy_from) or None."""
        dialog = tk.Toplevel(self.parent)
        dialog.title("Create New Profile")
        dialog.geometry("400x250")
        dialog.resizable(False, False)
        dialog.transient(self.parent)
        dialog.grab_set()

        # Center dialog
        dialog.update_idletasks()
        x = (dialog.winfo_screenwidth() // 2) - (400 // 2)
        y = (dialog.winfo_screenheight() // 2) - (250 // 2)
        dialog.geometry(f"400x250+{x}+{y}")

        # Main frame with padding
        main_frame = ctk.CTkFrame(
            dialog,
            fg_color=COLORS["shell"],
            corner_radius=8,
            border_width=1,
            border_color=COLORS["border"],
        )
        main_frame.pack(fill="both", expand=True, padx=20, pady=20)

        # Name entry
        name_frame = ctk.CTkFrame(
            main_frame, fg_color="transparent", corner_radius=0
        )
        name_frame.pack(fill="x", pady=(0, 15))
        ctk.CTkLabel(
            name_frame, text="Profile Name:", text_color=COLORS["text"]
        ).pack(anchor="w")
        name_var = tk.StringVar()
        name_entry = ctk.CTkEntry(
            name_frame,
            textvariable=name_var,
            width=35,
            fg_color=COLORS["control_fg"],
            border_color=COLORS["border_strong"],
            corner_radius=6,
        )
        name_entry.pack(fill="x", pady=(5, 0))
        name_entry.focus()

        # Copy option
        copy_frame = ctk.CTkFrame(
            main_frame, fg_color="transparent", corner_radius=0
        )
        copy_frame.pack(fill="x", pady=(0, 15))
        copy_var = tk.BooleanVar()
        copy_cb = ctk.CTkCheckBox(
            copy_frame,
            text="Copy from existing profile",
            variable=copy_var,
            checkbox_color=COLORS["element"],
            text_color=COLORS["text"],
        )
        copy_cb.pack(anchor="w")

        # Source profile selection
        source_frame = ctk.CTkFrame(
            main_frame, fg_color="transparent", corner_radius=0
        )
        source_frame.pack(fill="x", pady=(0, 20))
        ctk.CTkLabel(
            source_frame, text="Copy from:", text_color=COLORS["text"]
        ).pack(anchor="w")
        source_var = tk.StringVar(value=self.data_manager.get_active_profile())
        source_combo = ctk.CTkOptionMenu(
            source_frame,
            values=self.data_manager.get_profile_names(),
            **OPTION_MENU_STYLE,  # type: ignore[arg-type]
        )
        source_combo.set(source_var.get())
        source_combo.pack(fill="x", pady=(5, 0))

        def on_copy_toggle() -> None:
            source_combo.config(
                state="normal" if copy_var.get() else "disabled"
            )

        copy_cb.config(command=on_copy_toggle)
        on_copy_toggle()  # Initial state

        # Buttons
        button_frame = ctk.CTkFrame(
            main_frame, fg_color="transparent", corner_radius=0
        )
        button_frame.pack(fill="x")

        def on_create() -> None:
            from tkinter import messagebox

            name = name_var.get().strip()
            if not name:
                messagebox.showerror("Error", "Please enter a profile name")
                return

            if name in self.data_manager.get_profile_names():
                messagebox.showerror("Error", f"Profile '{name}' already exists")
                return

            copy_from = source_var.get() if copy_var.get() else None
            self.result = (name, copy_from)
            dialog.destroy()

        def on_cancel() -> None:
            self.result = None
            dialog.destroy()

        ctk.CTkButton(
            button_frame, text="Create", command=on_create, **SECONDARY_BUTTON_STYLE  # type: ignore[arg-type]
        ).pack(side="left", padx=5)
        ctk.CTkButton(
            button_frame, text="Cancel", command=on_cancel, **SECONDARY_BUTTON_STYLE  # type: ignore[arg-type]
        ).pack(side="left", padx=5)

        # Enter key binding
        dialog.bind("<Return>", lambda e: on_create())
        dialog.bind("<Escape>", lambda e: on_cancel())

        dialog.wait_window()
        return self.result
