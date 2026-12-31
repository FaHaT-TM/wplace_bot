"""Regression tests for the Tk cursor specs used by the resize grips.

X11-only cursor names raise ``bad cursor spec`` on Windows Tk, which
crashed the app at startup (v1.0.37-v1.0.39). Guard: no such literals in
``app.py``, and every spec in ``RESIZE_CURSORS`` must be accepted by the
local Tk (preferred or fallback) when tkinter is available.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

INVALID_X11_CURSOR_LITERALS = {
    '"sizee"',
    '"sizew"',
    '"sizen"',
    '"sizes"',
    '"sizenwse"',
    '"sizenw"',
    '"sizene"',
    '"sizesw"',
}


def test_no_x11_only_cursor_literals_in_app_py() -> None:
    src = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    for literal in INVALID_X11_CURSOR_LITERALS:
        assert literal not in src, f"X11-only Tk cursor {literal} found in app.py"


def test_resize_cursor_specs_accepted_by_tk() -> None:
    tk = pytest.importorskip("tkinter")
    import app

    root = tk.Tk()
    root.withdraw()
    try:
        for axis, specs in app.RESIZE_CURSORS.items():
            created = False
            for name in specs:
                try:
                    tk.Frame(root, cursor=name).destroy()
                except tk.TclError:
                    continue
                created = True
                break
            assert created, f"no valid Tk cursor for axis {axis!r}: {specs}"
    finally:
        root.destroy()
