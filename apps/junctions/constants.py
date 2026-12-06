"""Framework-independent domain vocabulary shared by every app."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Direction(StrEnum):
    NORTH = "NORTH"
    SOUTH = "SOUTH"
    EAST = "EAST"
    WEST = "WEST"


DIRECTIONS = (Direction.NORTH, Direction.SOUTH, Direction.EAST, Direction.WEST)
DIRECTION_ORDER = {d: i for i, d in enumerate(DIRECTIONS)}


class Axis(StrEnum):
    NS = "NS"
    EW = "EW"


AXIS_OF: dict[str, Axis] = {
    Direction.NORTH: Axis.NS,
    Direction.SOUTH: Axis.NS,
    Direction.EAST: Axis.EW,
    Direction.WEST: Axis.EW,
}

DIRECTIONS_BY_AXIS: dict[Axis, tuple[Direction, ...]] = {
    Axis.NS: (Direction.NORTH, Direction.SOUTH),
    Axis.EW: (Direction.EAST, Direction.WEST),
}

AXIS_OF_AXIS: dict[Axis, Axis] = {Axis.NS: Axis.NS, Axis.EW: Axis.EW}


def axis_for(direction: str) -> Axis:
    """Return the conflict group of a direction; raises for unknown directions."""
    try:
        return AXIS_OF[direction]
    except KeyError as exc:  # pragma: no cover - defensive
        raise ValueError(f"Unknown direction: {direction!r}") from exc


def conflicting_axis(axis: str) -> Axis:
    return Axis.EW if axis == Axis.NS else Axis.NS


class SignalState(StrEnum):
    RED = "RED"
    YELLOW = "YELLOW"
    GREEN = "GREEN"


class JunctionMode(StrEnum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL = "MANUAL"
    EMERGENCY = "EMERGENCY"
    DEGRADED = "DEGRADED"
    FAIL_SAFE = "FAIL_SAFE"


class ControllerStatus(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


class VehicleType(StrEnum):
    EMERGENCY = "EMERGENCY"
    TRUCK = "TRUCK"
    FORKLIFT = "FORKLIFT"
    EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"


# Higher number = stronger right of way. Used by both emergency detection and
# the scheduling score. Order is part of the public API contract.
VEHICLE_PRIORITY: dict[str, int] = {
    VehicleType.EMERGENCY: 1000,
    VehicleType.TRUCK: 300,
    VehicleType.FORKLIFT: 150,
    VehicleType.EMPLOYEE_VEHICLE: 50,
}

VEHICLE_TYPE_ORDER = tuple(VEHICLE_PRIORITY)


class TelemetryEventType(StrEnum):
    VEHICLE_ARRIVED = "VEHICLE_ARRIVED"
    VEHICLE_CLEARED = "VEHICLE_CLEARED"


class TelemetryStatus(StrEnum):
    APPLIED = "APPLIED"
    DUPLICATE = "DUPLICATE"
    STALE_SEQUENCE = "STALE_SEQUENCE"
    NO_MATCHING_VEHICLE = "NO_MATCHING_VEHICLE"
    VEHICLE_ALREADY_PRESENT = "VEHICLE_ALREADY_PRESENT"
    DIRECTION_MISMATCH = "DIRECTION_MISMATCH"


class TransitionPhase(StrEnum):
    CLEAR_YELLOW = "CLEAR_YELLOW"
    ALL_RED = "ALL_RED"
    ACTIVATE_GREEN = "ACTIVATE_GREEN"
    COMPLETED = "COMPLETED"


class TransitionStatus(StrEnum):
    PENDING = "PENDING"
    WAITING_ACK = "WAITING_ACK"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class TransitionOrigin(StrEnum):
    AUTOMATIC = "AUTOMATIC"
    MANUAL = "MANUAL"
    EMERGENCY = "EMERGENCY"
    RECOVERY = "RECOVERY"


class OperatorCommandType(StrEnum):
    MANUAL_GREEN_REQUEST = "MANUAL_GREEN_REQUEST"
    RETURN_TO_AUTOMATIC = "RETURN_TO_AUTOMATIC"
    EMERGENCY_REQUEST = "EMERGENCY_REQUEST"


class OperatorCommandStatus(StrEnum):
    PENDING = "PENDING"
    QUEUED = "QUEUED"
    ACCEPTED = "ACCEPTED"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class ControllerCommandStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    ACKED = "ACKED"
    NACKED = "NACKED"
    OFFLINE = "OFFLINE"
    TIMEOUT = "TIMEOUT"
    DELAYED = "DELAYED"
    CANCELLED = "CANCELLED"


class AuditEventType(StrEnum):
    JUNCTION_CREATED = "JUNCTION_CREATED"
    TELEMETRY_ACCEPTED = "TELEMETRY_ACCEPTED"
    TELEMETRY_REJECTED = "TELEMETRY_REJECTED"
    QUEUE_CHANGED = "QUEUE_CHANGED"
    MODE_CHANGED = "MODE_CHANGED"
    COMMAND_RECEIVED = "COMMAND_RECEIVED"
    COMMAND_REJECTED = "COMMAND_REJECTED"
    COMMAND_SUPERSEDED = "COMMAND_SUPERSEDED"
    TRANSITION_CREATED = "TRANSITION_CREATED"
    TRANSITION_PHASE = "TRANSITION_PHASE"
    TRANSITION_COMPLETED = "TRANSITION_COMPLETED"
    TRANSITION_CANCELLED = "TRANSITION_CANCELLED"
    TRANSITION_FAILED = "TRANSITION_FAILED"
    SIGNAL_DESIRED_CHANGED = "SIGNAL_DESIRED_CHANGED"
    SIGNAL_ACTUAL_CHANGED = "SIGNAL_ACTUAL_CHANGED"
    CONTROLLER_COMMAND_SENT = "CONTROLLER_COMMAND_SENT"
    CONTROLLER_ACK = "CONTROLLER_ACK"
    CONTROLLER_NACK = "CONTROLLER_NACK"
    CONTROLLER_OFFLINE = "CONTROLLER_OFFLINE"
    CONTROLLER_TIMEOUT = "CONTROLLER_TIMEOUT"
    CONTROLLER_DELAYED = "CONTROLLER_DELAYED"
    CONTROLLER_HEARTBEAT = "CONTROLLER_HEARTBEAT"
    SAFETY_VIOLATION = "SAFETY_VIOLATION"
    FAIL_SAFE_ENGAGED = "FAIL_SAFE_ENGAGED"
    RECOVERY = "RECOVERY"
    WORKER_STARTED = "WORKER_STARTED"
    MANUAL_EXPIRED = "MANUAL_EXPIRED"


# Operator-facing settings that can be provided when creating a junction.
@dataclass(frozen=True)
class JunctionTimingDefaults:
    yellow_seconds: int = 5
    all_red_seconds: int = 2
    min_green_seconds: int = 8
    max_green_seconds: int = 45
    manual_override_seconds: int = 120
    command_timeout_seconds: int = 15


DEFAULT_TIMINGS = JunctionTimingDefaults()
