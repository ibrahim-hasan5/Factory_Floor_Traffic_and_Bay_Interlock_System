"""Pure safety state machine.

No Django, HTTP or template code may enter this module. It is the single
authority on which signal combinations are legal, and the worker + API call it
before persisting any state change.

Hard invariants enforced here
-----------------------------
1. A GREEN on the NORTH/SOUTH axis and a GREEN on the EAST/WEST axis can never
   coexist.
2. Only one axis may be non-RED (GREEN/YELLOW) at a time. A vehicle cannot be
   released toward a yellow/red diagonal.
3. A direct GREEN -> GREEN transition between axes is illegal. Clearing must
   pass through the target axis' YELLOW dwell, then ALL_RED, then GREEN.
4. GREEN may only be entered from ALL_RED (or be an unchanged same-axis green).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from apps.junctions.constants import (
    AXIS_OF,
    DIRECTIONS_BY_AXIS,
    Axis,
    Direction,
    SignalState,
)


class SafetyInvariantError(ValueError):
    """Raised when a requested signal configuration is unsafe."""


def _normalise(states: Mapping[str, str]) -> dict[str, str]:
    result = {}
    for direction in Direction:
        raw = states.get(direction.value, states.get(direction))
        if raw is None:
            raise SafetyInvariantError(f"Missing signal state for {direction.value}")
        try:
            result[direction.value] = SignalState(raw).value
        except ValueError as exc:
            raise SafetyInvariantError(
                f"Invalid signal state {raw!r} for {direction.value}"
            ) from exc
    return result


def validate_signal_states(states: Mapping[str, str]) -> None:
    """Central safety validation. Every persisted desired/actual snapshot and
    every controller ACK payload passes through this function."""
    normalised = _normalise(states)
    non_red_axes = {
        AXIS_OF[direction]
        for direction, state in normalised.items()
        if state != SignalState.RED
    }
    if len(non_red_axes) > 1:
        raise SafetyInvariantError(
            "Conflicting signal release: axes "
            + " and ".join(sorted(str(a) for a in non_red_axes))
            + " are non-RED simultaneously."
        )


def green_directions(states: Mapping[str, str]) -> tuple[str, ...]:
    normalised = _normalise(states)
    return tuple(d for d, state in normalised.items() if state == SignalState.GREEN)


def active_axis(states: Mapping[str, str]) -> Axis | None:
    """The axis currently showing GREEN or YELLOW, if any."""
    validate_signal_states(states)
    normalised = _normalise(states)
    for direction, state in normalised.items():
        if state != SignalState.RED:
            return AXIS_OF[direction]
    return None


def all_red_states() -> dict[str, str]:
    return {direction.value: SignalState.RED.value for direction in Direction}


def states_for_axis(axis: Axis, state: SignalState) -> dict[str, str]:
    result = all_red_states()
    for direction in DIRECTIONS_BY_AXIS[Axis(axis)]:
        result[direction.value] = SignalState(state).value
    return result


@dataclass(frozen=True)
class ClearancePlan:
    """Ordered, immutable release plan. The worker persists/phases each step;
    the plan itself contains no timing side effects."""

    from_axis: Axis | None
    target_axis: Axis
    yellow_states: dict[str, str]
    all_red_states: dict[str, str]
    green_states: dict[str, str]


def build_clearance_plan(
    current_states: Mapping[str, str], target_axis: Axis | str
) -> ClearancePlan:
    """Build the mandatory GREEN -> YELLOW -> ALL_RED -> GREEN sequence.

    When an axis is already GREEN/YELLOW it is cleared first. From an idle
    all-RED junction the target approach still receives an amber pre-warning
    before green, so every GREEN activation has the same observable sequence.
    """
    target = Axis(target_axis)
    validate_signal_states(current_states)
    current_active = active_axis(current_states)

    if current_active is None:
        yellow_axis = target
    else:
        yellow_axis = current_active

    plan = ClearancePlan(
        from_axis=current_active,
        target_axis=target,
        yellow_states=states_for_axis(yellow_axis, SignalState.YELLOW),
        all_red_states=all_red_states(),
        green_states=states_for_axis(target, SignalState.GREEN),
    )
    for mapping in (plan.yellow_states, plan.all_red_states, plan.green_states):
        validate_signal_states(mapping)
    return plan


def is_axis_green(states: Mapping[str, str], axis: Axis | str) -> bool:
    target = Axis(axis)
    normalised = _normalise(states)
    return all(
        normalised[direction.value] == SignalState.GREEN
        for direction in DIRECTIONS_BY_AXIS[target]
    ) and all(
        normalised[direction.value] == SignalState.RED
        for direction in Direction
        if AXIS_OF[direction] != target
    )


def assert_legal_transition(
    previous_states: Mapping[str, str], next_states: Mapping[str, str]
) -> None:
    """Enforce the mandatory clearance sequence at the desired-state level.

    Legal edges:
      RED/YELLOW/GREEN axis -> same axis YELLOW
      any                  -> ALL RED
      ALL RED              -> target YELLOW
      ALL RED              -> target GREEN
      unchanged            -> unchanged
    Anything else, especially GREEN axis X -> GREEN axis Y, raises.
    """
    validate_signal_states(previous_states)
    validate_signal_states(next_states)
    previous = _normalise(previous_states)
    nxt = _normalise(next_states)
    if previous == nxt:
        return

    prev_active = active_axis(previous)
    next_active = active_axis(nxt)
    next_green = green_directions(nxt)

    if next_green:
        next_green_axes = {AXIS_OF[d] for d in next_green}
        if len(next_green_axes) != 1:
            raise SafetyInvariantError("Green requested on conflicting axes.")
        target_axis = next(iter(next_green_axes))
        non_green_on_axis = [
            d
            for d in DIRECTIONS_BY_AXIS[target_axis]
            if nxt[d.value] != SignalState.GREEN
        ]
        if non_green_on_axis:
            raise SafetyInvariantError(
                "Partial green release is not permitted on an axis."
            )
        if prev_active is not None and prev_active == target_axis:
            if all(previous[d.value] == SignalState.GREEN for d in DIRECTIONS_BY_AXIS[target_axis]):
                return  # unchanged same-axis green
        if prev_active is not None:
            raise SafetyInvariantError(
                "Direct GREEN/YELLOW -> GREEN transition forbidden; "
                "clear to ALL_RED first."
            )
        # all-RED -> green is structurally safe; the worker's phase lifecycle
        # requires YELLOW + ALL_RED dwell before this edge is attempted.
        return

    if next_active is None:
        return  # anything -> ALL_RED is safe

    # A non-red, non-green configuration is YELLOW on exactly one axis.
    if next_active != prev_active and prev_active is not None:
        raise SafetyInvariantError(
            "Cannot move YELLOW directly to another axis; ALL_RED is required."
        )
    if prev_active is not None:
        prev_axis_green = all(
            previous[d.value] == SignalState.GREEN
            for d in DIRECTIONS_BY_AXIS[prev_active]
        )
        if not prev_axis_green:
            raise SafetyInvariantError(
                "YELLOW may only follow GREEN on the same axis (or ALL_RED)."
            )
    return


def ensure_no_conflicting_green(states: Mapping[str, str]) -> None:
    greens = green_directions(states)
    axes = {AXIS_OF[d] for d in greens}
    if len(axes) > 1:
        raise SafetyInvariantError(
            "No-conflicting-greens invariant violated by reported state."
        )
