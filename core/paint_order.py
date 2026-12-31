"""Painting order (Painting Type) modes and per-color target sorting.

The planner groups pixels by palette color (so the bot switches colors in
the palette as rarely as possible). Within each color group, the sequence
in which the pixels are actually clicked is decided here:

- ``bottom_to_top``  : bottom-to-top rows (the default, ``-y, x``)
- ``top_to_bottom``  : top-to-bottom rows (``y, x``)
- ``left_to_right``  : left-to-right columns (``x, y``)
- ``right_to_left``  : right-to-left columns (``-x, y``)
- ``center_out``     : center of the group's bounding box outwards
- ``edges_in``       : edges of the bounding box inwards to the center
- ``outline_first``  : outline pixels first, then interior fill
- ``wave_snake``     : boustrophedon rows (alternate direction per row)
- ``random_scatter`` : shuffled order

Sorting is always applied per color group (see
:func:`apply_paint_order_to_plan`), preserving the planner's palette-switch
optimization. Coordinates are canvas-grid ``(x, y)`` map positions; screen
click points are carried along unchanged.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from typing import Any

DEFAULT_PAINT_ORDER_ID: str = "bottom_to_top"

# A planned target: (canvas map position, screen click point).
PaintTarget = tuple[tuple[int, int], tuple[int, int]]


@dataclass(frozen=True, slots=True)
class PaintOrderMode:
    """A named pixel-ordering strategy.

    Attributes:
        id: Stable machine identifier used in preferences and the worker
            config dict.
        name: Human-readable display name shown in the UI.
        description: Short explanation shown next to the mode selector.
    """

    id: str
    name: str
    description: str


PAINT_ORDER_MODES: dict[str, PaintOrderMode] = {
    "bottom_to_top": PaintOrderMode(
        id="bottom_to_top",
        name="Bottom to Top (Default)",
        description="Default: paint bottom-to-top, row by row.",
    ),
    "top_to_bottom": PaintOrderMode(
        id="top_to_bottom",
        name="Top to Bottom",
        description="Paint top-to-bottom, row by row.",
    ),
    "left_to_right": PaintOrderMode(
        id="left_to_right",
        name="Left to Right",
        description="Paint left-to-right, column by column.",
    ),
    "right_to_left": PaintOrderMode(
        id="right_to_left",
        name="Right to Left",
        description="Paint right-to-left, column by column.",
    ),
    "center_out": PaintOrderMode(
        id="center_out",
        name="Center Out",
        description="Start at the center of each color area, move outward.",
    ),
    "edges_in": PaintOrderMode(
        id="edges_in",
        name="Edges In",
        description="Start at the edges, move inward to the center.",
    ),
    "outline_first": PaintOrderMode(
        id="outline_first",
        name="Outline First",
        description="Paint the outline of each shape first, then fill inside.",
    ),
    "wave_snake": PaintOrderMode(
        id="wave_snake",
        name="Wave (Snake)",
        description="Snake rows: alternate direction each row, no long jumps.",
    ),
    "random_scatter": PaintOrderMode(
        id="random_scatter",
        name="Random (Scatter)",
        description="Random order within each color (natural scatter fill).",
    ),
}

# Legacy labels found in older settings files. "Bottom to Top" was the name
# this mode carried before the "(Default)" suffix was added; "(Default)"
# alone also appears in early configs. Both mean the default mode.
_LEGACY_PAINT_ORDER_ALIASES: dict[str, str] = {
    "bottom to top": DEFAULT_PAINT_ORDER_ID,
    "(default)": DEFAULT_PAINT_ORDER_ID,
    "default": DEFAULT_PAINT_ORDER_ID,
}


def list_paint_order_modes() -> tuple[PaintOrderMode, ...]:
    """Return all painting order modes in their canonical display order."""
    return tuple(PAINT_ORDER_MODES.values())


def normalize_paint_order(value: Any) -> str:
    """Normalize any stored/UI paint-order value to a canonical mode id.

    Accepts canonical ids (``"top_to_bottom"``), display names
    (``"Top to Bottom"``, ``"Bottom to Top (Default)"``) and legacy values
    from old settings files (``"Bottom to Top"``, ``"(Default)"`` — both map
    to the default mode). Unknown/empty/non-string values fall back to the
    default mode id.
    """
    if not isinstance(value, str):
        return DEFAULT_PAINT_ORDER_ID
    cleaned = value.strip().lower()
    if cleaned in PAINT_ORDER_MODES:
        return cleaned
    if cleaned in _LEGACY_PAINT_ORDER_ALIASES:
        return _LEGACY_PAINT_ORDER_ALIASES[cleaned]
    for mode in PAINT_ORDER_MODES.values():
        if mode.name.lower() == cleaned:
            return mode.id
    return DEFAULT_PAINT_ORDER_ID


def resolve_paint_order(value: Any) -> PaintOrderMode:
    """Resolve a raw paint-order value (id, name, or legacy) to a mode."""
    return PAINT_ORDER_MODES[normalize_paint_order(value)]


def _bbox_center(positions: list[tuple[int, int]]) -> tuple[float, float]:
    xs = [p[0] for p in positions]
    ys = [p[1] for p in positions]
    return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)


def sort_targets(
    targets: list[PaintTarget] | tuple[PaintTarget, ...],
    mode: Any,
    rng: Any = None,
) -> list[PaintTarget]:
    """Return ``targets`` reordered according to the paint-order mode.

    Never drops or duplicates a target — the result is always a permutation
    of the input. ``rng`` is only used by the random mode (defaults to the
    ``random`` module; pass a ``random.Random`` instance for reproducibility
    in tests).
    """
    mode_id = normalize_paint_order(mode)
    items = list(targets)
    if len(items) < 2:
        return items

    def _pos(target: PaintTarget) -> tuple[int, int]:
        return target[0]

    if mode_id == "bottom_to_top":
        return sorted(items, key=lambda t: (-_pos(t)[1], _pos(t)[0]))
    if mode_id == "top_to_bottom":
        return sorted(items, key=lambda t: (_pos(t)[1], _pos(t)[0]))
    if mode_id == "left_to_right":
        return sorted(items, key=lambda t: (_pos(t)[0], _pos(t)[1]))
    if mode_id == "right_to_left":
        return sorted(items, key=lambda t: (-_pos(t)[0], _pos(t)[1]))
    if mode_id in ("center_out", "edges_in"):
        cx, cy = _bbox_center([_pos(t) for t in items])

        def _dist2(target: PaintTarget) -> float:
            x, y = _pos(target)
            return (x - cx) ** 2 + (y - cy) ** 2

        if mode_id == "center_out":
            return sorted(items, key=lambda t: (_dist2(t), -_pos(t)[1], _pos(t)[0]))
        return sorted(items, key=lambda t: (-_dist2(t), -_pos(t)[1], _pos(t)[0]))
    if mode_id == "outline_first":
        present = {_pos(t) for t in items}

        def _is_outline(target: PaintTarget) -> bool:
            x, y = _pos(target)
            return (
                (x - 1, y) not in present
                or (x + 1, y) not in present
                or (x, y - 1) not in present
                or (x, y + 1) not in present
            )

        outline = sorted(
            (t for t in items if _is_outline(t)),
            key=lambda t: (-_pos(t)[1], _pos(t)[0]),
        )
        interior = sorted(
            (t for t in items if not _is_outline(t)),
            key=lambda t: (-_pos(t)[1], _pos(t)[0]),
        )
        return outline + interior
    if mode_id == "wave_snake":
        # Rows bottom-to-top; even rows left-to-right, odd rows right-to-left
        # so the cursor never jumps across the canvas between rows.
        return sorted(
            items,
            key=lambda t: (
                -_pos(t)[1],
                _pos(t)[0] if _pos(t)[1] % 2 == 0 else -_pos(t)[0],
            ),
        )
    # random_scatter
    shuffled = list(items)
    (rng if rng is not None else random).shuffle(shuffled)
    return shuffled


def apply_paint_order_to_plan(plan: Any, mode: Any, rng: Any = None) -> Any:
    """Return a copy of ``plan`` with each color entry's targets reordered.

    The reorder is applied **inside each color group**, preserving the
    planner's palette-switch optimization (entries, counts, and swatches are
    untouched). Works with the real frozen :class:`PaintPlan` dataclass and
    with duck-typed plan doubles used in tests.
    """
    entries = getattr(plan, "color_entries", ()) or ()
    if not entries:
        return plan
    mode_id = normalize_paint_order(mode)
    new_entries: list[Any] = []
    for entry in entries:
        targets = getattr(entry, "targets", ()) or ()
        ordered = sort_targets(list(targets), mode_id, rng=rng)
        if _is_dataclass_instance(entry):
            new_entries.append(replace(entry, targets=tuple(ordered)))
        else:
            new_entries.append(
                type(entry)(**{**vars(entry), "targets": tuple(ordered)})
            )
    if _is_dataclass_instance(plan):
        return replace(plan, color_entries=tuple(new_entries))
    return type(plan)(**{**vars(plan), "color_entries": tuple(new_entries)})


def _is_dataclass_instance(obj: Any) -> bool:
    return hasattr(type(obj), "__dataclass_fields__")
