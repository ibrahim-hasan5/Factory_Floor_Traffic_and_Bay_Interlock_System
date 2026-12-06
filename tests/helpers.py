from __future__ import annotations

import uuid
from datetime import timedelta

from django.utils import timezone

from apps.controllers.services import record_controller_heartbeat
from apps.junctions.models import Junction
from apps.junctions.services import create_junction
from apps.telemetry.services import ingest_event
from apps.traffic.models import ControllerCommand, Transition
from apps.traffic.scheduler import advance_transition, run_tick
from apps.traffic.services import handle_controller_ack

DEFAULT_TIMINGS = {
    "yellow_seconds": 5,
    "all_red_seconds": 2,
    "min_green_seconds": 8,
    "max_green_seconds": 45,
    "manual_override_seconds": 120,
    "command_timeout_seconds": 15,
}


def make_junction(code="T", *, timings=None, online=True):
    merged = {**DEFAULT_TIMINGS, **(timings or {})}
    junction = create_junction(
        code=code,
        name=f"Test Junction {code}",
        location="Test floor",
        timings=merged,
        actor="test",
    )
    if online:
        record_controller_heartbeat(
            junction.pk,
            status="ONLINE",
            controller_id="PLC-SIM-1",
            reason="test setup",
            actor="test",
        )
    junction.refresh_from_db()
    return junction


def event_payload(
    junction,
    *,
    event_id=None,
    vehicle_id="V-1",
    vehicle_type="TRUCK",
    sequence_no=1,
    direction="NORTH",
    event_type="VEHICLE_ARRIVED",
    timestamp=None,
):
    return {
        "event_id": event_id or f"evt-{uuid.uuid4()}",
        "vehicle_id": vehicle_id,
        "vehicle_type": vehicle_type,
        "sequence_no": sequence_no,
        "timestamp": timestamp or timezone.now(),
        "junction_id": junction.pk,
        "direction": direction,
        "event_type": event_type,
    }


def ingest(junction, **kwargs):
    return ingest_event(event_payload(junction, **kwargs))


def latest_command(junction):
    return (
        ControllerCommand.objects.filter(junction=junction)
        .order_by("-created_at", "-id")
        .first()
    )


def outstanding_command(junction):
    return (
        ControllerCommand.objects.filter(
            junction=junction, status__in=["PENDING", "SENT", "DELAYED"]
        )
        .order_by("-created_at", "-id")
        .first()
    )


def ack_latest(junction, outcome="ACK", actual_signals=None, **kwargs):
    command = outstanding_command(junction) or latest_command(junction)
    if command is None:
        raise AssertionError("No controller command to acknowledge")
    return handle_controller_ack(
        command.command_uid, outcome, actual_signals=actual_signals, **kwargs
    )


def force_due(transition, seconds_ago=1):
    Transition.objects.filter(pk=transition.pk).update(
        phase_due_at=timezone.now() - timedelta(seconds=seconds_ago)
    )
    transition.refresh_from_db()
    return transition


def drive_transition_to_green(junction, max_steps=12):
    """Deterministically advance one transition using the real ACK service."""
    for _ in range(max_steps):
        transition = (
            Transition.objects.filter(
                junction=junction,
                status__in=["PENDING", "WAITING_ACK", "IN_PROGRESS"],
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if transition is None:
            return None
        if transition.status == "WAITING_ACK":
            command = outstanding_command(junction)
            if command is None:
                raise AssertionError("Waiting transition has no outstanding command")
            ack_latest(junction)
            continue
        if transition.status == "PENDING":
            advance_transition(transition.pk)
            continue
        if transition.status == "IN_PROGRESS":
            force_due(transition, 1)
            advance_transition(transition.pk)
            continue
    raise AssertionError("Transition did not complete within max_steps")


def tick(now=None):
    return run_tick(worker_id="test-worker", now=now or timezone.now())


def signal_map(junction, kind="desired"):
    junction.refresh_from_db()
    field = "desired_state" if kind == "desired" else "actual_state"
    return {s.direction: getattr(s, field) for s in junction.signals.all()}


def queue_count(junction, direction=None):
    from apps.telemetry.models import VehiclePresence

    queryset = VehiclePresence.objects.filter(junction=junction, is_active=True)
    if direction:
        queryset = queryset.filter(direction=direction)
    return queryset.count()


def make_active_green(junction, direction="NORTH"):
    """Drive a real sequence so tests start from confirmed GREEN."""
    from apps.junctions.constants import AXIS_OF

    ingest(
        junction,
        vehicle_id=f"SEED-{direction}",
        vehicle_type="TRUCK",
        sequence_no=1,
        direction=direction,
    )
    tick()
    tick()
    drive_transition_to_green(junction)
    junction.refresh_from_db()
    assert junction.active_axis == str(AXIS_OF[direction]), (
        f"Expected {direction} green, got {junction.active_axis}"
    )
    return junction
