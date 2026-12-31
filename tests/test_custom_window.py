"""Regression tests for the custom frameless window behavior.

Covers three Windows issues found in v1.0.37-v1.0.40:
- dragging was clamped to the primary screen, so the window could not be
  moved onto a secondary/right or left (negative-coordinate) monitor;
- maximize always targeted the primary screen instead of the work area
  of the monitor the window is currently on;
- grey corners outside the rounded shell because the shell's corner fill
  (``bg_color``) did not match the ``-transparentcolor`` key hex.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _app_source() -> str:
    return (REPO_ROOT / "app.py").read_text(encoding="utf-8")


def test_drag_uses_virtual_desktop_not_primary_screen() -> None:
    src = _app_source()
    # Old primary-screen clamps must stay gone.
    assert "winfo_screenwidth() - 80" not in src
    assert "winfo_screenheight() - 40" not in src
    # Drag bounds come from the whole virtual desktop.
    assert "compute_virtual_screen_bounds(detect_monitors())" in src
    assert "_virtual_rect" in src


def test_maximize_uses_current_monitor_work_area() -> None:
    src = _app_source()
    assert "MonitorFromWindow" in src
    assert "GetMonitorInfoW" in src
    assert "rcWork" in src
    assert "_current_monitor_work_area" in src


def test_minimize_restore_roundtrip() -> None:
    """Minimize must toggle override-redirect off, iconify, and restore on Map.

    ``ShowWindow(SW_MINIMIZE)`` on an override-redirect window without
    WS_MINIMIZEBOX left a clipped mini-frame hanging on Windows 10.
    """
    src = _app_source()
    assert "self._saved_geometry = self.root.geometry()" in src
    assert "self.root.overrideredirect(False)" in src
    assert "self._is_minimized = True" in src
    assert 'bind("<Map>", self._on_window_mapped)' in src
    assert "0x00020000" in src  # WS_MINIMIZEBOX in GWL_STYLE


def test_shell_bg_color_matches_transparent_key() -> None:
    src = _app_source()
    assert "bg_color=TRANSPARENT_COLOR" in src
    assert 'TRANSPARENT_COLOR = "#010101"' in src
    assert 'wm_attributes("-transparentcolor", TRANSPARENT_COLOR)' in src
