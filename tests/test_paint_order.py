"""Unit tests for Painting Type (paint order) modes.

Covers all 9 ordering strategies: correct sequence per mode, no pixel lost
or duplicated, legacy config normalization ("Bottom to Top" / "(Default)"
→ default), per-color-group application to a plan, and the Bot Settings
UI section wiring (combo bound to the paint-order variable).
"""

from __future__ import annotations

import importlib
import itertools
import math
import random
import sys
import types
from typing import Any

import pytest

from core.paint_order import (
    PAINT_ORDER_MODES,
    apply_paint_order_to_plan,
    list_paint_order_modes,
    normalize_paint_order,
    resolve_paint_order,
    sort_targets,
)
from core.paint_planner import ColorPlanEntry, PaintPlan

Target = tuple[tuple[int, int], tuple[int, int]]


def _targets(coords: list[tuple[int, int]]) -> list[Target]:
    return [(pos, (1000 + pos[0], 2000 + pos[1])) for pos in coords]


def _positions(targets: list[Target]) -> list[tuple[int, int]]:
    return [t[0] for t in targets]


GRID3: list[tuple[int, int]] = [(x, y) for y in range(3) for x in range(3)]

EXPECTED_GRID3: dict[str, list[tuple[int, int]]] = {
    # (Default) bottom-to-top: -y, x
    "bottom_to_top": [
        (0, 2), (1, 2), (2, 2),
        (0, 1), (1, 1), (2, 1),
        (0, 0), (1, 0), (2, 0),
    ],
    # y, x
    "top_to_bottom": [
        (0, 0), (1, 0), (2, 0),
        (0, 1), (1, 1), (2, 1),
        (0, 2), (1, 2), (2, 2),
    ],
    # x, y
    "left_to_right": [
        (0, 0), (0, 1), (0, 2),
        (1, 0), (1, 1), (1, 2),
        (2, 0), (2, 1), (2, 2),
    ],
    # -x, y
    "right_to_left": [
        (2, 0), (2, 1), (2, 2),
        (1, 0), (1, 1), (1, 2),
        (0, 0), (0, 1), (0, 2),
    ],
    # center (1,1) out: dist 0, then 1, then 2 (tie-break -y, x)
    "center_out": [
        (1, 1),
        (1, 2), (0, 1), (2, 1), (1, 0),
        (0, 2), (2, 2), (0, 0), (2, 0),
    ],
    # edges inward: dist 2, then 1, then center
    "edges_in": [
        (0, 2), (2, 2), (0, 0), (2, 0),
        (1, 2), (0, 1), (2, 1), (1, 0),
        (1, 1),
    ],
    # outline: onion-peel layers (perimeter, then center), each layer
    # walked angularly around the center (1, 1) by atan2(y-1, x-1)
    "outline_first": [
        (0, 0), (1, 0), (2, 0), (2, 1),
        (2, 2), (1, 2), (0, 2), (0, 1),
        (1, 1),
    ],
    # snake: rows bottom-to-top, even rows L→R, odd rows R→L
    "wave_snake": [
        (0, 2), (1, 2), (2, 2),
        (2, 1), (1, 1), (0, 1),
        (0, 0), (1, 0), (2, 0),
    ],
}


@pytest.mark.parametrize("mode_id,expected", EXPECTED_GRID3.items())
def test_sort_targets_exact_order(mode_id: str, expected: list[tuple[int, int]]) -> None:
    result = sort_targets(_targets(GRID3), mode_id)
    assert _positions(result) == expected


def test_sort_targets_never_loses_or_duplicates_pixels() -> None:
    irregular = [(0, 5), (3, 1), (2, 2), (5, 0), (1, 4), (3, 1 - 1), (0, 0)]
    # drop the accidental duplicate-sensitive entries: keep unique coords
    coords = list(dict.fromkeys(irregular))
    targets = _targets(coords)
    for mode in list_paint_order_modes():
        result = sort_targets(targets, mode.id, rng=random.Random(1))
        assert sorted(result) == sorted(targets), mode.id
        assert len(result) == len(targets), mode.id
        # screen click points travel with their map position
        for map_pos, click in result:
            assert click == (1000 + map_pos[0], 2000 + map_pos[1]), mode.id


def test_sort_targets_random_is_seeded_reproducible() -> None:
    targets = _targets(GRID3)
    first = sort_targets(targets, "random_scatter", rng=random.Random(42))
    second = sort_targets(targets, "random_scatter", rng=random.Random(42))
    assert first == second
    manual = list(targets)
    random.Random(42).shuffle(manual)
    assert first == manual
    assert sorted(first) == sorted(targets)


def test_sort_targets_empty_and_single() -> None:
    assert sort_targets([], "top_to_bottom") == []
    single = _targets([(3, 4)])
    assert sort_targets(single, "center_out") == single


@pytest.mark.parametrize(
    "raw,expected_id",
    [
        ("bottom_to_top", "bottom_to_top"),
        ("Bottom to Top (Default)", "bottom_to_top"),
        ("Bottom to Top", "bottom_to_top"),  # legacy settings value
        ("(Default)", "bottom_to_top"),  # legacy settings value
        ("Top to Bottom", "top_to_bottom"),
        ("left_to_right", "left_to_right"),
        ("Right to Left", "right_to_left"),
        ("Center Out", "center_out"),
        ("Edges In", "edges_in"),
        ("Outline First", "outline_first"),
        ("Wave (Snake)", "wave_snake"),
        ("wave_snake", "wave_snake"),
        ("Random (Scatter)", "random_scatter"),
        ("nonsense", "bottom_to_top"),
        ("", "bottom_to_top"),
        (None, "bottom_to_top"),
        (12345, "bottom_to_top"),
    ],
)
def test_normalize_paint_order(raw: Any, expected_id: str) -> None:
    assert normalize_paint_order(raw) == expected_id
    assert resolve_paint_order(raw).id == expected_id


def test_nine_modes_registered_in_display_order() -> None:
    modes = list_paint_order_modes()
    assert [m.id for m in modes] == [
        "bottom_to_top",
        "top_to_bottom",
        "left_to_right",
        "right_to_left",
        "center_out",
        "edges_in",
        "outline_first",
        "wave_snake",
        "random_scatter",
    ]
    assert modes[0].name == "Bottom to Top (Default)"
    assert len(PAINT_ORDER_MODES) == 9


def _entry(color_id: int, coords: list[tuple[int, int]]) -> ColorPlanEntry:
    targets = tuple(_targets(coords))
    return ColorPlanEntry(
        color_id=color_id,
        color_name=f"Color{color_id}",
        rgb=(10 * color_id, 20, 30),
        premium=False,
        swatch_point=(100 + color_id, 700),
        matched_count=len(coords),
        planned_count=len(coords),
        deferred_by_limit_count=0,
        targets=targets,
        deferred_positions=(),
        estimated_seconds=0.0,
    )


def test_apply_paint_order_to_plan_sorts_inside_each_color_group() -> None:
    entry_a = _entry(1, [(0, 2), (2, 0), (1, 1)])  # unsorted input
    entry_b = _entry(2, [(5, 5), (4, 6)])
    plan = PaintPlan(
        pixel_limit=100,
        tolerance=1,
        click_delay_ms=0,
        palette_switch_delay_s=0.2,
        total_detected_pixels=5,
        total_matching_unpainted=5,
        total_planned_pixels=5,
        total_deferred_by_limit=0,
        limit_will_be_reached=False,
        color_entries=(entry_a, entry_b),
        active_color_switches=2,
        skipped_unbought_colors=(),
        missing_palette_colors=(),
        out_of_bounds_skipped=0,
        estimated_seconds=0.0,
    )

    ordered = apply_paint_order_to_plan(plan, "left_to_right")

    # Grouping/order of entries preserved; targets sorted within each group.
    assert [e.color_id for e in ordered.color_entries] == [1, 2]
    assert _positions(list(ordered.color_entries[0].targets)) == [
        (0, 2),
        (1, 1),
        (2, 0),
    ]
    assert _positions(list(ordered.color_entries[1].targets)) == [(4, 6), (5, 5)]
    # Counts unchanged; original frozen plan untouched.
    assert ordered.total_planned_pixels == 5
    assert _positions(list(plan.color_entries[0].targets)) == [(0, 2), (2, 0), (1, 1)]


def _plan_from_entries(entries: list[ColorPlanEntry]) -> PaintPlan:
    total = sum(e.planned_count for e in entries)
    return PaintPlan(
        pixel_limit=max(1, total),
        tolerance=1,
        click_delay_ms=0,
        palette_switch_delay_s=0.2,
        total_detected_pixels=total,
        total_matching_unpainted=total,
        total_planned_pixels=total,
        total_deferred_by_limit=0,
        limit_will_be_reached=False,
        color_entries=tuple(entries),
        active_color_switches=max(0, len(entries) - 1),
        skipped_unbought_colors=(),
        missing_palette_colors=(),
        out_of_bounds_skipped=0,
        estimated_seconds=0.0,
    )


def test_outline_first_peels_layers_across_colors() -> None:
    """Onion-peel over the WHOLE drawing: outer ring -> inner ring -> center.

    Layers are computed on the combined pixel set (all colors), walked
    angularly around the drawing center, and grouped by color inside
    each layer (plan rebuilt as layer x color segments).
    """
    perimeter = [
        (x, y) for y in range(5) for x in range(5) if x in (0, 4) or y in (0, 4)
    ]
    inner_ring = [
        (x, y) for y in range(1, 4) for x in range(1, 4) if (x, y) != (2, 2)
    ]
    entry_a = _entry(1, perimeter + [(2, 2)])  # red: outer ring + very center
    entry_b = _entry(2, inner_ring)  # blue: middle ring
    plan = _plan_from_entries([entry_a, entry_b])

    ordered = apply_paint_order_to_plan(plan, "outline_first")

    # Layer-major across colors: L0 red perimeter, L1 blue ring, L2 red center.
    assert [e.color_id for e in ordered.color_entries] == [1, 2, 1]
    assert [len(e.targets) for e in ordered.color_entries] == [16, 8, 1]
    assert _positions(list(ordered.color_entries[2].targets)) == [(2, 2)]
    # L0 segment is exactly the perimeter, walked by non-decreasing angle.
    first = _positions(list(ordered.color_entries[0].targets))
    assert set(first) == set(perimeter)
    angles = [math.atan2(y - 2, x - 2) for x, y in first]
    assert angles == sorted(angles)
    # L1 segment is exactly the inner ring (angular order is implied by L0).
    second = _positions(list(ordered.color_entries[1].targets))
    assert set(second) == set(inner_ring)
    # Nothing lost/duplicated; segment counts honest; original plan untouched.
    all_pos = [p for e in ordered.color_entries for p in _positions(list(e.targets))]
    assert sorted(all_pos) == sorted(perimeter + inner_ring + [(2, 2)])
    assert [e.planned_count for e in ordered.color_entries] == [16, 8, 1]
    assert ordered.active_color_switches == 2
    assert ordered.total_planned_pixels == plan.total_planned_pixels
    assert [e.color_id for e in plan.color_entries] == [1, 2]


def test_random_scatter_mixes_colors_globally() -> None:
    """Random (Scatter): the WHOLE pixel stream is shuffled across colors.

    Colors must be interleaved (many same-color runs), not two solid
    per-color blocks; segments are maximal runs so the palette is
    clicked only when the color actually changes.
    """
    entry_a = _entry(1, [(x, 0) for x in range(6)])
    entry_b = _entry(2, [(x, 1) for x in range(6)])
    plan = _plan_from_entries([entry_a, entry_b])

    ordered = apply_paint_order_to_plan(
        plan, "random_scatter", rng=random.Random(7)
    )

    color_seq = [e.color_id for e in ordered.color_entries for _ in e.targets]
    runs = 1 + sum(1 for a, b in itertools.pairwise(color_seq) if a != b)
    assert runs > 4, color_seq  # interleaved, not grouped blocks
    seg_colors = [e.color_id for e in ordered.color_entries]
    assert all(a != b for a, b in itertools.pairwise(seg_colors))
    expected = sorted([(x, 0) for x in range(6)] + [(x, 1) for x in range(6)])
    got = sorted(
        p for e in ordered.color_entries for p in _positions(list(e.targets))
    )
    assert got == expected
    assert sum(e.planned_count for e in ordered.color_entries) == 12
    assert ordered.active_color_switches == len(ordered.color_entries) - 1
    # Seeded reproducibility of the full segmentation.
    again = apply_paint_order_to_plan(
        plan, "random_scatter", rng=random.Random(7)
    )
    assert [e.color_id for e in again.color_entries] == seg_colors
    assert [_positions(list(e.targets)) for e in again.color_entries] == [
        _positions(list(e.targets)) for e in ordered.color_entries
    ]


# ---------------------------------------------------------------------------
# Bot Settings UI section (headless fake CustomTkinter)
# ---------------------------------------------------------------------------


class _FakeVar:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._value = kwargs.get("value", "")

    def get(self) -> Any:
        return self._value

    def set(self, value: Any) -> None:
        self._value = value


class _FakeWidget:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def pack(self, *args: Any, **kwargs: Any) -> None:
        pass

    def configure(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs.update(kwargs)

    config = configure

    def set(self, *args: Any, **kwargs: Any) -> None:
        self.kwargs["__set__"] = args[0] if args else None


def _install_fake_tkinter(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tk = types.ModuleType("tkinter")
    fake_tk.TclError = RuntimeError  # type: ignore[attr-defined]
    fake_tk.END = "end"  # type: ignore[attr-defined]
    fake_tk.StringVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.DoubleVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.BooleanVar = _FakeVar  # type: ignore[attr-defined]
    fake_tk.IntVar = _FakeVar  # type: ignore[attr-defined]
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_messagebox = types.ModuleType("tkinter.messagebox")
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    fake_tk.messagebox = fake_messagebox  # type: ignore[attr-defined]
    fake_ctk = types.ModuleType("customtkinter")
    for name in (
        "CTk", "CTkFrame", "CTkButton", "CTkLabel", "CTkSlider",
        "CTkOptionMenu", "CTkComboBox", "CTkCheckBox", "CTkSwitch",
        "CTkScrollbar", "CTkScrollableFrame", "CTkTextbox",
        "CTkProgressbar", "CTkSegmentedButton",
        "set_appearance_mode", "set_default_color_theme",
    ):
        setattr(fake_ctk, name, _FakeWidget)
    monkeypatch.setitem(sys.modules, "customtkinter", fake_ctk)
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", fake_messagebox)
    for mod_name in (
        "app", "gui.tabs.control_tab", "gui.tabs.setup_tab",
        "gui.tabs.colors_tab", "gui.tabs.preview_tab", "gui.tabs",
        "gui.region_selector", "gui",
    ):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


def test_paint_order_section_ui_and_legacy_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section exists under Bot Settings, combo is bound to the var, a legacy
    "Bottom to Top" saved value resolves to "Bottom to Top (Default)", and
    selection changes update the description + resolve to canonical ids."""
    _install_fake_tkinter(monkeypatch)
    control_mod = importlib.import_module("gui.tabs.control_tab")
    tab = control_mod.ControlTab.__new__(control_mod.ControlTab)
    tab.data_manager = types.SimpleNamespace(
        user_settings={"preferences": {"paint_order": "Bottom to Top"}},
    )
    tab._save_timer = None
    tab.main_window = types.SimpleNamespace(
        root=types.SimpleNamespace(
            after=lambda ms, fn: "t1",
            after_cancel=lambda tid: None,
        ),
        save_user_settings=lambda: None,
    )

    tab._create_paint_order_section(_FakeWidget())

    values = tab.paint_order_combo.kwargs.get("values")
    assert values == [m.name for m in list_paint_order_modes()]
    assert tab.paint_order_combo.kwargs.get("variable") is tab.paint_order_var
    # Legacy saved value normalized to the canonical default display name.
    assert tab.paint_order_var.get() == "Bottom to Top (Default)"
    assert tab._selected_paint_order().id == "bottom_to_top"

    tab.paint_order_var.set("Wave (Snake)")
    assert tab._selected_paint_order().id == "wave_snake"
    tab._on_paint_order_change()
    assert "Snake" in str(tab.paint_order_desc_label.kwargs.get("text", ""))

    tab.paint_order_var.set("(Default)")
    assert tab._selected_paint_order().id == "bottom_to_top"
