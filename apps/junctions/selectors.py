"""Read-only query assembly for the console and API. No state changes here."""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Count, Max, Min, Q
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.junctions.constants import (
    AXIS_OF,
    DIRECTION_ORDER,
    Axis,
    ControllerStatus,
    Direction,
    JunctionMode,
    SignalState,
    TransitionStatus,
)
from apps.junctions.models import Junction
from apps.telemetry.models import VehiclePresence
from apps.traffic.models import ControllerCommand, OperatorCommand, Transition, WorkerHeartbeat

ACTIVE_TRANSITION_STATUSES = (
    TransitionStatus.PENDING,
    TransitionStatus.WAITING_ACK,
    TransitionStatus.IN_PROGRESS,
)


def desired_states(junction: Junction) -> dict[str, str]:
    return {s.direction: s.desired_state for s in junction.signals.all()}


def actual_states(junction: Junction) -> dict[str, str]:
    return {s.direction: s.actual_state for s in junction.signals.all()}


def active_direction_queues(junction: Junction) -> dict[str, int]:
    counts = (
        VehiclePresence.objects.filter(junction=junction, is_active=True)
        .values("direction")
        .annotate(total=Count("id"), oldest=Min("arrived_at"))
    )
    return {row["direction"]: row["total"] for row in counts}


def scheduler_vehicles(junction: Junction, now=None):
    """Build pure-domain vehicle candidates from persisted presence rows."""
    from apps.traffic.priority import VehicleCandidate

    queryset = VehiclePresence.objects.filter(junction=junction, is_active=True)
    return [
        VehicleCandidate(
            direction=p.direction,
            vehicle_type=p.vehicle_type,
            arrived_at=p.arrived_at,
        )
        for p in queryset.only("direction", "vehicle_type", "arrived_at")
    ]


def current_transition(junction: Junction) -> Transition | None:
    return (
        Transition.objects.filter(
            junction=junction, status__in=list(ACTIVE_TRANSITION_STATUSES)
        )
        .order_by("-created_at", "-id")
        .first()
    )


def latest_controller_command(junction: Junction) -> ControllerCommand | None:
    outstanding = (
        ControllerCommand.objects.filter(
            junction=junction,
            status__in=list(
                ["PENDING", "SENT", "DELAYED"]
            ),
        )
        .order_by("-created_at", "-id")
        .first()
    )
    return outstanding or (
        ControllerCommand.objects.filter(junction=junction)
        .order_by("-created_at", "-id")
        .first()
    )


def transition_summary(transition: Transition | None) -> dict | None:
    if transition is None:
        return None
    command = transition.controller_commands.order_by("-created_at", "-id").first()
    return {
        "id": transition.pk,
        "transition_uid": str(transition.transition_uid),
        "target_axis": transition.target_axis,
        "target_direction": transition.target_direction,
        "origin": transition.origin,
        "status": transition.status,
        "phase": transition.phase,
        "phase_due_at": transition.phase_due_at,
        "created_at": transition.created_at,
        "phase_started_at": transition.phase_started_at,
        "reason": transition.reason,
        "command": controller_command_summary(command),
    }


def controller_command_summary(command: ControllerCommand | None) -> dict | None:
    if command is None:
        return None
    return {
        "id": command.pk,
        "command_uid": str(command.command_uid),
        "command_type": command.command_type,
        "status": command.status,
        "desired_payload": command.desired_payload,
        "created_at": command.created_at,
        "expires_at": command.expires_at,
        "ack_at": command.ack_at,
        "detail": command.detail,
        "is_outstanding": command.is_outstanding,
    }


def worker_status() -> dict:
    heartbeat = WorkerHeartbeat.objects.order_by("-last_seen_at").first()
    if heartbeat is None:
        return {"online": False, "worker_id": None, "last_seen_at": None, "age_seconds": None}
    age = max(0, int((timezone.now() - heartbeat.last_seen_at).total_seconds()))
    return {
        "online": age <= 5,
        "worker_id": heartbeat.worker_id,
        "last_seen_at": heartbeat.last_seen_at,
        "age_seconds": age,
        "recovery_report": heartbeat.recovery_report,
    }


def junction_snapshot(junction: Junction, *, now=None, include_recent: bool = True) -> dict:
    now = now or timezone.now()
    presences = list(
        VehiclePresence.objects.filter(junction=junction, is_active=True).order_by(
            "arrived_at", "id"
        )
    )
    by_direction: dict[str, list[VehiclePresence]] = {d.value: [] for d in Direction}
    for presence in presences:
        by_direction.setdefault(presence.direction, []).append(presence)

    configs = {c.direction: c for c in junction.direction_configs.all()}
    signals = {s.direction: s for s in junction.signals.all()}
    directions = []
    for direction in Direction:
        rows = by_direction.get(direction.value, [])
        signal = signals.get(direction.value)
        config = configs.get(direction.value)
        oldest_wait = 0
        if rows:
            oldest_wait = max(0, int((now - rows[0].arrived_at).total_seconds()))
        type_counts = {}
        for row in rows:
            type_counts[row.vehicle_type] = type_counts.get(row.vehicle_type, 0) + 1
        directions.append(
            {
                "direction": direction.value,
                "axis": str(AXIS_OF[direction]),
                "enabled": config.enabled if config else False,
                "desired": signal.desired_state if signal else SignalState.RED,
                "actual": signal.actual_state if signal else SignalState.RED,
                "diverged": bool(signal and signal.desired_state != signal.actual_state),
                "queue_count": len(rows),
                "oldest_wait_seconds": oldest_wait,
                "vehicle_types": type_counts,
                "emergency_count": type_counts.get("EMERGENCY", 0),
            }
        )

    transition = current_transition(junction)
    controller_command = latest_controller_command(junction)
    active_green_seconds = junction.seconds_since_green if junction.active_axis else 0
    emergency_waiting = any(d["emergency_count"] for d in directions)
    view = {
        "junction": {
            "id": junction.pk,
            "code": junction.code,
            "name": junction.name,
            "location": junction.location,
            "mode": junction.mode,
            "controller_status": junction.controller_status,
            "controller_id": junction.controller_id,
            "active_axis": junction.active_axis,
            "active_since": junction.active_since,
            "active_green_seconds": active_green_seconds,
            "manual_expires_at": junction.manual_expires_at,
            "mode_before_emergency": junction.mode_before_emergency,
            "degraded_reason": junction.degraded_reason,
            "version": junction.version,
            "is_active": junction.is_active,
            "timings": {
                "yellow_seconds": junction.yellow_seconds,
                "all_red_seconds": junction.all_red_seconds,
                "min_green_seconds": junction.min_green_seconds,
                "max_green_seconds": junction.max_green_seconds,
                "manual_override_seconds": junction.manual_override_seconds,
                "command_timeout_seconds": junction.command_timeout_seconds,
            },
        },
        "directions": directions,
        "queues": {d["direction"]: d["queue_count"] for d in directions},
        "total_queued": sum(d["queue_count"] for d in directions),
        "emergency_waiting": emergency_waiting,
        "transition": transition_summary(transition),
        "controller_command": controller_command_summary(controller_command),
        "worker": worker_status(),
        "server_time": now,
        "safety": {
            "desired_conflict": False,
            "actual_conflict": False,
            "note": "Central safety validation rejects conflicting snapshots.",
        },
        "queued_commands": OperatorCommand.objects.filter(
            junction=junction, status__in=["PENDING", "QUEUED", "ACCEPTED"]
        ).count(),
        "recent_activity": recent_activity(junction, limit=10) if include_recent else [],
    }
    # Surface any impossible persisted combination rather than hiding it.
    from apps.traffic.state_machine import SafetyInvariantError, validate_signal_states

    for key, states in (
        ("desired_conflict", {s.direction: s.desired_state for s in junction.signals.all()}),
        ("actual_conflict", {s.direction: s.actual_state for s in junction.signals.all()}),
    ):
        try:
            validate_signal_states(states)
        except SafetyInvariantError:
            view["safety"][key] = True
    return view


def recent_activity(junction: Junction, limit: int = 10) -> list[dict]:
    rows = AuditEvent.objects.filter(junction=junction).order_by("-created_at", "-id")[:limit]
    return [audit_summary(row) for row in rows]


def audit_summary(row: AuditEvent) -> dict:
    return {
        "id": row.pk,
        "created_at": row.created_at,
        "event_type": row.event_type,
        "direction": row.direction,
        "mode": row.mode,
        "previous_state": row.previous_state,
        "new_state": row.new_state,
        "actor": row.actor,
        "metadata": row.metadata,
        "transition_id": row.transition_id,
        "operator_command_id": row.operator_command_id,
        "controller_command_uid": str(row.controller_command_uid)
        if row.controller_command_uid
        else None,
    }


def history_queryset(junction: Junction, filters: dict):
    queryset = AuditEvent.objects.filter(junction=junction)
    if filters.get("event_type"):
        queryset = queryset.filter(event_type=filters["event_type"])
    if filters.get("direction"):
        queryset = queryset.filter(direction=filters["direction"])
    if filters.get("mode"):
        queryset = queryset.filter(mode=filters["mode"])
    if filters.get("since"):
        queryset = queryset.filter(created_at__gte=filters["since"])
    return queryset.order_by("-created_at", "-id")


def junction_overview_list() -> list[dict]:
    junctions = Junction.objects.prefetch_related("signals", "direction_configs").all()
    result = []
    for junction in junctions:
        queues = active_direction_queues(junction)
        signals = {s.direction: s.actual_state for s in junction.signals.all()}
        result.append(
            {
                "id": junction.pk,
                "code": junction.code,
                "name": junction.name,
                "mode": junction.mode,
                "controller_status": junction.controller_status,
                "active_axis": junction.active_axis,
                "total_queued": sum(queues.values()),
                "emergency_waiting": VehiclePresence.objects.filter(
                    junction=junction, is_active=True, vehicle_type="EMERGENCY"
                ).exists(),
                "actual_green": sorted(
                    d for d, state in signals.items() if state == SignalState.GREEN
                ),
            }
        )
    return result
