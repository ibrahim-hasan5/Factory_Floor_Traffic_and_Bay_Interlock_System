"""Deterministic, pure scheduling score.

Formula (integer arithmetic only, so identical inputs always produce identical
decisions):

    S(d) = 20 * Q(d)
         + sum(priority(v) for v in waiting(d))
         + 2 * oldest_wait(d)
         + starvation_bonus(d)

    starvation_bonus(d) = 15 * max(0, oldest_wait(d) - 60)
    oldest_wait(d)      = now - arrived_at of the oldest waiting vehicle (s)
    Q(d)                = number of active vehicles on direction d

Vehicle priorities: EMERGENCY=1000, TRUCK=300, FORKLIFT=150,
EMPLOYEE_VEHICLE=50.

An axis score is the sum of its two direction scores, because both approaches
can legally move together. Ties are resolved by the fixed direction order
NORTH, SOUTH, EAST, WEST (and then axis order NS before EW), never by database
ordering. Emergency vehicles are an absolute override handled before scoring,
but their presence also contributes heavily to the score.

Starvation guarantee is structural, not probabilistic: once the active axis
has been green for ``max_green_seconds``, it yields if any vehicle waits on the
other axis, regardless of score. The wait-time bonus makes a starved axis win
ordinary comparisons earlier than that.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Iterable, Mapping

from apps.junctions.constants import (
    AXIS_OF,
    DIRECTION_ORDER,
    DIRECTIONS_BY_AXIS,
    Axis,
    Direction,
    VEHICLE_PRIORITY,
)

W_QUEUE = 20
W_OLDEST_WAIT = 2
STARVATION_THRESHOLD_S = 60
STARVATION_BONUS_PER_S = 15
MAX_COUNTED_WAIT_S = 1800
HYSTERESIS_MARGIN = 150


@dataclass(frozen=True)
class VehicleCandidate:
    direction: str
    vehicle_type: str
    arrived_at: datetime

    @property
    def priority(self) -> int:
        return VEHICLE_PRIORITY.get(self.vehicle_type, 0)


@dataclass(frozen=True)
class DirectionScore:
    direction: str
    axis: str
    queue_size: int
    priority_sum: int
    oldest_wait_seconds: int
    starvation_bonus: int
    emergency_count: int
    score: int


@dataclass(frozen=True)
class AxisScore:
    axis: str
    score: int
    queue_size: int
    oldest_wait_seconds: int
    emergency_count: int
    direction_scores: tuple[DirectionScore, ...]


@dataclass(frozen=True)
class Decision:
    action: str  # START | SWITCH | HOLD | PREEMPT | NONE
    target_axis: str | None
    target_direction: str | None
    reason: str
    active_axis: str | None
    axis_scores: dict[str, int] = field(default_factory=dict)
    details: dict = field(default_factory=dict)


class SchedulerAction(StrEnum):
    START = "START"
    SWITCH = "SWITCH"
    HOLD = "HOLD"
    PREEMPT = "PREEMPT"
    NONE = "NONE"


def _clamp_wait(seconds: float) -> int:
    return max(0, min(int(seconds), MAX_COUNTED_WAIT_S))


def score_direction(
    direction: str,
    vehicles: Iterable[VehicleCandidate],
    now: datetime,
) -> DirectionScore:
    members = [v for v in vehicles if v.direction == direction]
    oldest_wait = 0
    for vehicle in members:
        oldest_wait = max(oldest_wait, _clamp_wait((now - vehicle.arrived_at).total_seconds()))
    priority_sum = sum(v.priority for v in members)
    emergency_count = sum(1 for v in members if v.vehicle_type == "EMERGENCY")
    starvation_bonus = STARVATION_BONUS_PER_S * max(0, oldest_wait - STARVATION_THRESHOLD_S)
    score = (
        W_QUEUE * len(members)
        + priority_sum
        + W_OLDEST_WAIT * oldest_wait
        + starvation_bonus
    )
    return DirectionScore(
        direction=direction,
        axis=str(AXIS_OF[direction]),
        queue_size=len(members),
        priority_sum=priority_sum,
        oldest_wait_seconds=oldest_wait,
        starvation_bonus=starvation_bonus,
        emergency_count=emergency_count,
        score=score,
    )


def score_axes(
    vehicles: Iterable[VehicleCandidate],
    now: datetime,
    enabled_directions: Iterable[str] | None = None,
) -> dict[str, AxisScore]:
    vehicle_list = list(vehicles)
    enabled = set(enabled_directions) if enabled_directions is not None else {
        d.value for d in Direction
    }
    result: dict[str, AxisScore] = {}
    for axis in (Axis.NS, Axis.EW):
        direction_scores = tuple(
            score_direction(d.value, vehicle_list, now)
            for d in DIRECTIONS_BY_AXIS[axis]
            if d.value in enabled
        )
        result[axis.value] = AxisScore(
            axis=axis.value,
            score=sum(ds.score for ds in direction_scores),
            queue_size=sum(ds.queue_size for ds in direction_scores),
            oldest_wait_seconds=max(
                (ds.oldest_wait_seconds for ds in direction_scores), default=0
            ),
            emergency_count=sum(ds.emergency_count for ds in direction_scores),
            direction_scores=direction_scores,
        )
    return result


def _direction_tiebreak(direction: str) -> int:
    return DIRECTION_ORDER[Direction(direction)]


def best_direction(
    vehicles: Iterable[VehicleCandidate],
    axis: str,
    now: datetime,
    enabled_directions: Iterable[str] | None = None,
) -> str | None:
    enabled = set(enabled_directions) if enabled_directions is not None else {
        d.value for d in Direction
    }
    candidates = [
        score_direction(d.value, vehicles, now)
        for d in DIRECTIONS_BY_AXIS[Axis(axis)]
        if d.value in enabled
    ]
    present = [c for c in candidates if c.queue_size > 0]
    if not present:
        return None
    present.sort(
        key=lambda c: (-c.score, -c.emergency_count, _direction_tiebreak(c.direction))
    )
    return present[0].direction


def emergency_candidates(
    vehicles: Iterable[VehicleCandidate],
    enabled_directions: Iterable[str] | None = None,
) -> list[VehicleCandidate]:
    enabled = set(enabled_directions) if enabled_directions is not None else {
        d.value for d in Direction
    }
    emergencies = [
        v for v in vehicles if v.vehicle_type == "EMERGENCY" and v.direction in enabled
    ]
    emergencies.sort(key=lambda v: (v.arrived_at, _direction_tiebreak(v.direction)))
    return emergencies


def decide(
    vehicles: Iterable[VehicleCandidate],
    now: datetime,
    *,
    active_axis: str | None,
    active_green_seconds: int = 0,
    min_green_seconds: int = 8,
    max_green_seconds: int = 45,
    enabled_directions: Iterable[str] | None = None,
    hysteresis: int = HYSTERESIS_MARGIN,
) -> Decision:
    """Return the deterministic scheduling decision.

    Emergency preemption bypasses minimum-green and score hysteresis but never
    bypasses the safety clearance sequence; it only selects the next axis.
    """
    vehicle_list = list(vehicles)
    axes = score_axes(vehicle_list, now, enabled_directions)
    scores = {axis: data.score for axis, data in axes.items()}
    details = {
        "scores": scores,
        "queue_sizes": {axis: data.queue_size for axis, data in axes.items()},
        "thresholds": {
            "min_green_seconds": min_green_seconds,
            "max_green_seconds": max_green_seconds,
            "hysteresis": hysteresis,
        },
    }

    emergencies = emergency_candidates(vehicle_list, enabled_directions)
    if emergencies:
        emergency = emergencies[0]
        emergency_axis = str(AXIS_OF[emergency.direction])
        if active_axis != emergency_axis:
            target_direction = best_direction(
                vehicle_list, emergency_axis, now, enabled_directions
            ) or emergency.direction
            return Decision(
                action=SchedulerAction.PREEMPT,
                target_axis=emergency_axis,
                target_direction=target_direction,
                reason="EMERGENCY_WAITING",
                active_axis=active_axis,
                axis_scores=scores,
                details={**details, "emergency_vehicle": emergency.vehicle_type},
            )

    waiting_axes = [axis for axis, data in axes.items() if data.queue_size > 0]
    if not waiting_axes:
        return Decision(
            action=SchedulerAction.NONE,
            target_axis=None,
            target_direction=None,
            reason="NO_TRAFFIC",
            active_axis=active_axis,
            axis_scores=scores,
            details=details,
        )

    # Best waiting axis, deterministic tie-break: higher score, then more
    # emergency vehicles, then NS before EW.
    best_axis = sorted(
        waiting_axes,
        key=lambda a: (-axes[a].score, -axes[a].emergency_count, a != "NS"),
    )[0]
    best_dir = best_direction(vehicle_list, best_axis, now, enabled_directions)

    if active_axis is None:
        return Decision(
            action=SchedulerAction.START,
            target_axis=best_axis,
            target_direction=best_dir,
            reason="IDLE_WITH_TRAFFIC",
            active_axis=None,
            axis_scores=scores,
            details=details,
        )

    active_waiting = axes[active_axis].queue_size if active_axis in axes else 0
    challenger_axis = next(
        (
            a
            for a in sorted(
                waiting_axes,
                key=lambda a: (-axes[a].score, -axes[a].emergency_count, a != "NS"),
            )
            if a != active_axis
        ),
        None,
    )

    if active_green_seconds >= max_green_seconds and challenger_axis is not None:
        return Decision(
            action=SchedulerAction.SWITCH,
            target_axis=challenger_axis,
            target_direction=best_direction(
                vehicle_list, challenger_axis, now, enabled_directions
            ),
            reason="MAX_GREEN_STARVATION_GUARD",
            active_axis=active_axis,
            axis_scores=scores,
            details=details,
        )

    if active_waiting == 0 and challenger_axis is not None:
        if active_green_seconds >= min_green_seconds:
            return Decision(
                action=SchedulerAction.SWITCH,
                target_axis=challenger_axis,
                target_direction=best_direction(
                    vehicle_list, challenger_axis, now, enabled_directions
                ),
                reason="ACTIVE_AXIS_EMPTY",
                active_axis=active_axis,
                axis_scores=scores,
                details=details,
            )
        return Decision(
            action=SchedulerAction.HOLD,
            target_axis=active_axis,
            target_direction=best_dir if active_axis == best_axis else None,
            reason="MIN_GREEN_NOT_ELAPSED",
            active_axis=active_axis,
            axis_scores=scores,
            details=details,
        )

    if challenger_axis is not None and active_green_seconds >= min_green_seconds:
        if axes[challenger_axis].score >= axes[active_axis].score + hysteresis:
            return Decision(
                action=SchedulerAction.SWITCH,
                target_axis=challenger_axis,
                target_direction=best_direction(
                    vehicle_list, challenger_axis, now, enabled_directions
                ),
                reason="CHALLENGER_SCORE_WINS",
                active_axis=active_axis,
                axis_scores=scores,
                details=details,
            )

    return Decision(
        action=SchedulerAction.HOLD,
        target_axis=active_axis,
        target_direction=best_dir if active_axis == best_axis else None,
        reason=(
            "MIN_GREEN_NOT_ELAPSED"
            if active_green_seconds < min_green_seconds
            else "HYSTERESIS_HOLD"
        ),
        active_axis=active_axis,
        axis_scores=scores,
        details=details,
    )
