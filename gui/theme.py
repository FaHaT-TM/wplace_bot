"""Shared Neverlose V4 dark palette tokens for the CustomTkinter UI.

Centralizes the color tokens and reusable widget style arguments so every
tab renders a single consistent dark theme.
"""

from __future__ import annotations

# Core palette tokens (Neverlose V4 visual language).
COLORS: dict[str, str] = {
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

# Reusable CTkFrame card style (section cards with rounded corners).
CARD_STYLE: dict[str, object] = {
    "fg_color": COLORS["card"],
    "corner_radius": 8,
    "border_width": 1,
    "border_color": COLORS["border"],
}

# Secondary (dark) button style for non-primary actions.
SECONDARY_BUTTON_STYLE: dict[str, object] = {
    "fg_color": COLORS["control_fg"],
    "hover_color": COLORS["element_hover"],
    "border_width": 1,
    "border_color": COLORS["border_strong"],
    "corner_radius": 6,
    "text_color": COLORS["text"],
}

# Primary (accent) button style for main target actions.
PRIMARY_BUTTON_STYLE: dict[str, object] = {
    "fg_color": COLORS["element"],
    "hover_color": COLORS["element"],
    "corner_radius": 6,
    "text_color": "#FFFFFF",
}

# Slider style (smooth round runner).
SLIDER_STYLE: dict[str, object] = {
    "button_color": COLORS["element"],
    "progress_color": COLORS["element"],
    "fg_color": COLORS["control"],
}

# Option menu / combo box style (dark palette, rounded).
OPTION_MENU_STYLE: dict[str, object] = {
    "fg_color": COLORS["control_fg"],
    "button_color": COLORS["control_btn"],
    "border_color": COLORS["border_strong"],
    "corner_radius": 6,
}

# Card section title label style.
TITLE_LABEL_STYLE: dict[str, object] = {
    "text_color": COLORS["element"],
}
