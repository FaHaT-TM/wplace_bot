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
- ``outline_first``  : onion-peel layers over the whole drawing
  (outer contour first), angular order per layer, colors grouped
  inside each layer
- ``wave_snake``     : boustrophedon rows (alternate direction per row)
- ``random_scatter`` : fully shuffled across all colors (no color
  grouping; palette switches whenever the color changes)

Sorting is always applied per color group (see
:func:`apply_paint_order_to_plan`), preserving the planner's palette-switch
optimization. Coordinates are canvas-grid ``(x, y)`` map positions; screen
click points are carried along unchanged.
"""

from __future__ import annotations

import math
import random
from collections import deque
from dataclasses import dataclass, fields, replace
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
        description="Paint layer by layer from the outer contour to the center.",
    ),
    "wave_snake": PaintOrderMode(
        id="wave_snake",
        name="Wave (Snake)",
        description="Snake rows: alternate direction each row, no long jumps.",
    ),
    "random_scatter": PaintOrderMode(
        id="random_scatter",
        name="Random (Scatter)",
        description="Random across all colors (natural scatter fill).",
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

_NEIGHBOR_OFFSETS: tuple[tuple[int, int], ...] = tuple(
    (dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if (dx, dy) != (0, 0)
)


def _layer_index_map(
    positions: list[tuple[int, int]] | tuple[tuple[int, int], ...],
) -> dict[tuple[int, int], int]:
    """Onion-peel layer index per position over the FULL set (8-neighbors).

    Layer 0 is the outer contour: pixels with at least one of their 8
    neighbors outside the set. Removing layer 0 exposes layer 1 (pixels
    that now have a missing neighbor), and so on to the center. Computed
    with a multi-source BFS — the graph distance from the boundary equals
    the peel iteration index — so it stays O(n) even for large areas.
    """
    present = set(positions)
    layer_of: dict[tuple[int, int], int] = {}
    queue: deque[tuple[int, int]] = deque()
    for x, y in present:
        if any((x + dx, y + dy) not in present for dx, dy in _NEIGHBOR_OFFSETS):
            layer_of[(x, y)] = 0
            queue.append((x, y))
    while queue:
        x, y = queue.popleft()
        next_layer = layer_of[(x, y)] + 1
        for dx, dy in _NEIGHBOR_OFFSETS:
            neighbor = (x + dx, y + dy)
            if neighbor in present and neighbor not in layer_of:
                layer_of[neighbor] = next_layer
                queue.append(neighbor)
    return layer_of


def _angle_of(pos: tuple[int, int], center: tuple[float, float]) -> float:
    """Polar angle of ``pos`` around ``center`` (for circular traversal)."""
    return math.atan2(pos[1] - center[1], pos[0] - center[0])


def _dist2_of(pos: tuple[int, int], center: tuple[float, float]) -> float:
    return (pos[0] - center[0]) ** 2 + (pos[1] - center[1]) ** 2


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
        # Onion-peel layers (8-neighbor) over this set, then walk each
        # layer angularly around the set's center instead of row by row.
        # At plan level the peel runs over ALL colors combined (see
        # _outline_plan); here the given list is the whole set.
        positions = [_pos(t) for t in items]
        layer_of = _layer_index_map(positions)
        center = _bbox_center(positions)
        return sorted(
            items,
            key=lambda t: (
                layer_of[_pos(t)],
                _angle_of(_pos(t), center),
                _dist2_of(_pos(t), center),
                _pos(t)[0],
                _pos(t)[1],
            ),
        )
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


def _segment_entry(entry: Any, targets: list[PaintTarget]) -> Any:
    """Copy of ``entry`` narrowed to one contiguous run of its targets.

    Used to restructure a plan into (layer, color) or same-color-run
    segments for the outline/scatter modes while keeping every entry
    field (swatch point, rgb, counts, estimate) honest for the worker.
    """
    overrides: dict[str, Any] = {"targets": tuple(targets)}
    planned = getattr(entry, "planned_count", None)
    if isinstance(planned, int) and planned > 0:
        overrides["planned_count"] = len(targets)
        overrides["matched_count"] = len(targets)
        estimated = getattr(entry, "estimated_seconds", None)
        if isinstance(estimated, (int, float)):
            overrides["estimated_seconds"] = estimated * len(targets) / planned
    if _is_dataclass_instance(entry):
        allowed = {f.name for f in fields(entry)}
        return replace(
            entry, **{k: v for k, v in overrides.items() if k in allowed}
        )
    data = {
        **vars(entry),
        **{
            k: v
            for k, v in overrides.items()
            if k == "targets" or k in vars(entry)
        },
    }
    return type(entry)(**data)


def _coalesce_segments(
    entries: tuple[Any, ...], ordered: list[tuple[int, PaintTarget]]
) -> list[Any]:
    """Group consecutive same-entry targets into segment entries.

    The worker clicks a palette swatch once per segment, so coalescing
    makes it switch color exactly when the next pixel's color differs
    from the current one — never more often than the order requires.
    """
    segments: list[Any] = []
    current_index: int | None = None
    current: list[PaintTarget] = []
    for idx, target in ordered:
        if idx != current_index:
            if current and current_index is not None:
                segments.append(_segment_entry(entries[current_index], current))
            current_index = idx
            current = []
        current.append(target)
    if current and current_index is not None:
        segments.append(_segment_entry(entries[current_index], current))
    return segments


def _flat_targets(
    entries: tuple[Any, ...],
) -> list[tuple[int, PaintTarget]]:
    """Flatten all entries to ``(entry_index, target)`` pairs, plan order."""
    return [
        (idx, target)
        for idx, entry in enumerate(entries)
        for target in (getattr(entry, "targets", ()) or ())
    ]


def _with_entries(plan: Any, segments: list[Any]) -> Any:
    """Return a copy of ``plan`` with restructured entries.

    Also refreshes ``active_color_switches`` to match the segment count
    when the plan carries that field.
    """
    updates: dict[str, Any] = {"color_entries": tuple(segments)}
    switches = max(0, len(segments) - 1)
    if _is_dataclass_instance(plan):
        allowed = {f.name for f in fields(plan)}
        if "active_color_switches" in allowed:
            updates["active_color_switches"] = switches
        return replace(
            plan, **{k: v for k, v in updates.items() if k in allowed}
        )
    data = {**vars(plan), **updates}
    if "active_color_switches" not in vars(plan):
        data.pop("active_color_switches", None)
    return type(plan)(**data)


def _outline_plan(plan: Any, entries: tuple[Any, ...]) -> Any:
    """Onion-peel (``outline_first``) ordering across the whole drawing.

    Layers are computed over the combined pixel set of ALL colors; the
    final sequence is layer-major (entire outer contour first, then the
    next inner contour, ...), colors grouped inside each layer in plan
    entry order, and pixels walked angularly around the drawing center
    inside each color run. The plan is rebuilt as (layer, color)
    segments so live painting and Dry Run both trace the contour inward.
    """
    flat = _flat_targets(entries)
    if not flat:
        return plan
    positions = [target[0] for _, target in flat]
    layer_of = _layer_index_map(positions)
    center = _bbox_center(positions)
    ordered = sorted(
        flat,
        key=lambda item: (
            layer_of[item[1][0]],
            item[0],
            _angle_of(item[1][0], center),
            _dist2_of(item[1][0], center),
            item[1][0][0],
            item[1][0][1],
        ),
    )
    return _with_entries(plan, _coalesce_segments(entries, ordered))


def _scatter_plan(plan: Any, entries: tuple[Any, ...], rng: Any) -> Any:
    """Random (Scatter): shuffle ALL pixels together, ignoring color groups.

    Every coordinate travels with its target color; the shuffled stream
    is coalesced into same-color runs (segments), so the worker takes
    the next random pixel and clicks the palette swatch exactly when
    its color differs from the current one — the drawing appears
    chaotically all over the canvas in mixed colors at once.
    """
    flat = _flat_targets(entries)
    (rng if rng is not None else random).shuffle(flat)
    return _with_entries(plan, _coalesce_segments(entries, flat))


def apply_paint_order_to_plan(plan: Any, mode: Any, rng: Any = None) -> Any:
    """Return a copy of ``plan`` with targets reordered by the paint mode.

    Most modes reorder **inside each color group**, preserving the
    planner's palette-switch optimization (entries, counts, and swatches
    are untouched). Two modes restructure the plan instead:

    - ``outline_first``: onion-peel layers over the whole drawing,
      rebuilt as (layer, color) segments;
    - ``random_scatter``: the whole pixel stream shuffled across colors,
      rebuilt as same-color run segments.

    In both cases the worker (live and Dry Run alike) simply walks the
    resulting entries and clicks a swatch whenever the segment's color
    changes. Works with the real frozen :class:`PaintPlan` dataclass
    and with duck-typed plan doubles used in tests.
    """
    entries = getattr(plan, "color_entries", ()) or ()
    if not entries:
        return plan
    mode_id = normalize_paint_order(mode)
    if mode_id == "outline_first":
        return _outline_plan(plan, entries)
    if mode_id == "random_scatter":
        return _scatter_plan(plan, entries, rng)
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
