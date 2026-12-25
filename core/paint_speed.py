"""Painting speed modes and per-mode click/movement tuning for Place Bot.

The dominant bottleneck in pixel painting is PyAutoGUI's global ``PAUSE`` setting
(``0.1`` seconds by default): every ``click()`` / ``moveTo()`` call sleeps for
100 ms afterwards, which dominates the per-pixel runtime. Painting modes let the
user trade raw speed for smoother, more reliable cursor behavior:

- ``turbo``    : instant moves, no click delay (maximum speed).
- ``balanced`` : instant moves, configurable click delay (default).
- ``precise``  : smooth cursor movement and a longer click delay (maximum reliability).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_PAINT_MODE_ID: str = "balanced"


@dataclass(frozen=True, slots=True)
class PaintingMode:
    """A named painting speed profile.

    Attributes:
        id: Stable machine identifier used in preferences and settings.
        name: Human-readable display name shown in the UI.
        move_duration_s: Cursor movement animation duration in seconds
            (``0.0`` means an instant move).
        click_delay_ms: Delay applied between clicks for this mode, in
            milliseconds. ``None`` means "use the user-configured click delay".
        description: Short explanation shown next to the mode selector.
    """

    id: str
    name: str
    move_duration_s: float
    click_delay_ms: int | None
    description: str
    min_click_delay_ms: int = 0


PAINTING_MODES: dict[str, PaintingMode] = {
    "turbo": PaintingMode(
        id="turbo",
        name="Turbo",
        move_duration_s=0.0,
        click_delay_ms=0,
        description=(
            "Maximum speed: instant cursor moves and no click delay. "
            "Use for large batches on stable connections."
        ),
    ),
    "balanced": PaintingMode(
        id="balanced",
        name="Balanced",
        move_duration_s=0.0,
        click_delay_ms=None,
        description=(
            "Fast default: instant cursor moves with your configured click delay."
        ),
    ),
    "precise": PaintingMode(
        id="precise",
        name="Precise",
        move_duration_s=0.08,
        click_delay_ms=None,
        min_click_delay_ms=30,
        description=(
            "Smooth cursor movement and a longer click delay for maximum "
            "reliability (slower than Turbo/Balanced)."
        ),
    ),
}

MIN_PRECISE_CLICK_DELAY_MS: int = 30


def list_painting_modes() -> tuple[PaintingMode, ...]:
    """Return all painting modes in their canonical display order."""
    return tuple(PAINTING_MODES.values())


def resolve_painting_mode(mode_id: str | None) -> PaintingMode:
    """Resolve a raw mode identifier to a :class:`PaintingMode`.

    Args:
        mode_id: Mode identifier from settings, preferences, or user input.

    Returns:
        The matching mode, or the default (``balanced``) when ``mode_id`` is
        empty, unknown, or not a string.
    """
    if not isinstance(mode_id, str):
        return PAINTING_MODES[DEFAULT_PAINT_MODE_ID]
    return PAINTING_MODES.get(mode_id.strip().lower(), PAINTING_MODES[DEFAULT_PAINT_MODE_ID])


def get_effective_click_delay_ms(
    mode: PaintingMode, base_delay_ms: int
) -> int:
    """Return the click delay in milliseconds that a mode should use.

    Args:
        mode: Active painting mode.
        base_delay_ms: User-configured click delay from the Setup tab.

    Returns:
        Non-negative click delay in milliseconds for this mode.
    """
    if mode.click_delay_ms is not None:
        return max(0, int(mode.click_delay_ms))
    return max(mode.min_click_delay_ms, max(0, int(base_delay_ms)))


def apply_painting_mode(mouse_controller: object, mode: PaintingMode) -> None:
    """Apply backend-level tuning for a painting mode.

    For PyAutoGUI this sets the global ``PAUSE`` to ``0`` so the library does
    not add its default 100 ms sleep after every click or move. The mode's own
    movement duration is applied per call by the bot worker, so this function
    only configures backend globals.

    Args:
        mouse_controller: Mouse backend (e.g., ``pyautogui`` or a test double).
        mode: Active painting mode.
    """
    if getattr(mouse_controller, "PAUSE", None) is not None:
        try:
            mouse_controller.PAUSE = 0.0  # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            logger.debug(
                "Painting mode %s: could not set mouse backend PAUSE",
                mode.id,
                exc_info=True,
            )


def mode_names() -> list[str]:
    """Return display names of all modes for UI dropdown values."""
    return [mode.name for mode in PAINTING_MODES.values()]
