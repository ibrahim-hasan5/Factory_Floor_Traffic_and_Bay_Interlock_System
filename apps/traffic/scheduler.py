"""Persistence-aware scheduler and background worker.

HTTP requests never sleep and never execute timer logic. They persist events or
commands; this worker polls database-backed deadlines and advances transitions.
The module is importable without HTTP and can be driven synchronously by tests
via ``run_tick``.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.services import record
from apps.common.exceptions import CommandRejectedError, ConflictError, SafetyViolationError
from apps.common.locking import lock_junction
from apps.junctions.constants import (
    AuditEventType,
    ControllerCommandStatus,
    ControllerStatus,
    Direction,
    JunctionMode,
    TransitionPhase,
    TransitionStatus,
    VehicleType,
)
from apps.junctions.models import Junction
from apps.junctions.selectors import actual_states, desired_states, scheduler_vehicles
from apps.telemetry.models import VehiclePresence
from apps.traffic import services
from apps.traffic.models import ControllerCommand, Transition, WorkerHeartbeat
from apps.traffic.priority import SchedulerAction, decide
from apps.traffic.state_machine import (
    SafetyInvariantError,
    active_axis,
    validate_signal_states,
)

logger = logging.getLogger(__name__)

STALE_GREEN_GRACE_SECONDS = 5


def _actual_green_axis(states: dict[str, str]) -> str | None:
    green = [d for d, state in states.items() if state == "GREEN"]
    if not green:
        return None
    from apps.junctions.constants import AXIS_OF

    axes = {str(AXIS_OF[d]) for d in green}
    return axes.pop() if len(axes) == 1 else None


def _enabled_directions(junction) -> list[str]:
    return list(
        junction.direction_configs.filter(enabled=True).values_list("direction", flat=True)
    )


def _has_emergency(junction) -> bool:
    return VehiclePresence.objects.filter(
        junction=junction,
        is_active=True,
        vehicle_type=VehicleType.EMERGENCY,
    ).exists()


def maybe_schedule(junction_id: int, *, now=None, actor: str = "worker") -> dict:
    """Evaluate one junction and, when appropriate, persist a new transition.

    Idempotent: the one-active-transition DB constraint plus the junction lock
    mean repeated ticks cannot stack transitions.
    """
    now = now or timezone.now()
    result = {"junction_id": junction_id, "action": "NONE", "reason": ""}
    with transaction.atomic():
        junction = lock_junction(junction_id)
        if not junction.is_active:
            result["reason"] = "INACTIVE"
            return result
        if junction.mode == JunctionMode.FAIL_SAFE:
            result["reason"] = "FAIL_SAFE"
            return result
        if junction.controller_status == ControllerStatus.OFFLINE:
            result["reason"] = "CONTROLLER_OFFLINE"
            return result
        if ControllerCommand.objects.filter(
            junction=junction,
            command_type=ControllerCommand.Type.FAIL_SAFE_ALL_RED,
            status__in=[
                ControllerCommandStatus.PENDING,
                ControllerCommandStatus.SENT,
                ControllerCommandStatus.DELAYED,
            ],
        ).exists():
            result["reason"] = "FAIL_SAFE_ACK_PENDING"
            return result

        active = (
            Transition.objects.select_for_update()
            .filter(
                junction=junction,
                status__in=list(services.ACTIVE_TRANSITION_STATUSES),
            )
            .order_by("-created_at", "-id")
            .first()
        )

        vehicles = scheduler_vehicles(junction, now)
        actual = actual_states(junction)
        physical_axis = _actual_green_axis(actual)
        active_green_seconds = 0
        if physical_axis and junction.active_since:
            active_green_seconds = max(
                0, int((now - junction.active_since).total_seconds())
            )
        decision = decide(
            vehicles,
            now,
            active_axis=physical_axis,
            active_green_seconds=active_green_seconds,
            min_green_seconds=junction.min_green_seconds,
            max_green_seconds=junction.max_green_seconds,
            enabled_directions=_enabled_directions(junction),
        )
        result.update(
            {
                "action": decision.action,
                "reason": decision.reason,
                "target_axis": decision.target_axis,
            }
        )

        emergency_waiting = _has_emergency(junction)
        if junction.mode == JunctionMode.EMERGENCY and not emergency_waiting:
            services.reconcile_emergency_mode_locked(junction, actor=actor, now=now)
            if junction.mode != JunctionMode.EMERGENCY:
                # Re-evaluate in automatic/manual mode on the next tick; this
                # tick has already done a safe mode change.
                result["reason"] = "EMERGENCY_CLEARED"
                return result

        may_preempt = junction.mode in (
            JunctionMode.AUTOMATIC,
            JunctionMode.MANUAL,
            JunctionMode.EMERGENCY,
        )
        if decision.action == SchedulerAction.PREEMPT and may_preempt:
            if active is not None and active.target_axis == decision.target_axis:
                result["reason"] = "EMERGENCY_ALREADY_SERVED"
                return result
            try:
                services.request_emergency_transition_locked(
                    junction,
                    direction=decision.target_direction,
                    reason="Emergency vehicle waiting; preempting safely.",
                    actor=actor,
                )
                result["action"] = "EMERGENCY_TRANSITION_CREATED"
            except (ConflictError, CommandRejectedError, SafetyViolationError) as exc:
                logger.warning("Emergency preemption rejected for %s: %s", junction.code, exc)
                result["reason"] = f"PREEMPT_FAILED: {exc}"
            return result

        if active is not None:
            result["reason"] = "TRANSITION_ACTIVE"
            return result

        if junction.mode != JunctionMode.AUTOMATIC:
            result["reason"] = f"MODE_{junction.mode}"
            return result

        if decision.action in (SchedulerAction.START, SchedulerAction.SWITCH):
            if physical_axis is not None and decision.target_axis == physical_axis:
                result["reason"] = "TARGET_ALREADY_GREEN"
                return result
            try:
                services.create_transition_locked(
                    junction,
                    target_axis=decision.target_axis,
                    origin="AUTOMATIC",
                    target_direction=decision.target_direction,
                    reason=f"Automatic scheduler: {decision.reason}",
                    actor=actor,
                )
                result["action"] = "TRANSITION_CREATED"
            except (ConflictError, CommandRejectedError, SafetyViolationError) as exc:
                logger.warning("Automatic transition rejected for %s: %s", junction.code, exc)
                result["reason"] = f"SCHEDULE_REJECTED: {exc}"
        return result


def advance_transition(transition_id: int, *, now=None, actor: str = "worker") -> bool:
    now = now or timezone.now()
    with transaction.atomic():
        preview = (
            Transition.objects.filter(pk=transition_id)
            .values("junction_id")
            .first()
        )
        if preview is None:
            return False
        junction = lock_junction(preview["junction_id"])
        try:
            transition = (
                Transition.objects.select_for_update()
                .select_related("junction")
                .get(pk=transition_id)
            )
        except Transition.DoesNotExist:
            return False
        if transition.status not in services.ACTIVE_TRANSITION_STATUSES:
            return False
        if transition.phase_due_at is None or transition.phase_due_at > now:
            return False

        if transition.status == TransitionStatus.IN_PROGRESS:
            previous_phase = transition.phase
            if previous_phase == TransitionPhase.CLEAR_YELLOW:
                transition.phase = TransitionPhase.ALL_RED
            elif previous_phase == TransitionPhase.ALL_RED:
                transition.phase = TransitionPhase.ACTIVATE_GREEN
            else:
                return False
            transition.status = TransitionStatus.PENDING
            transition.phase_due_at = now
            transition.version += 1
            transition.save(
                update_fields=["phase", "status", "phase_due_at", "version", "updated_at"]
            )
            record(
                junction,
                AuditEventType.TRANSITION_PHASE,
                actor=actor,
                previous_state={"phase": previous_phase},
                new_state={"phase": transition.phase},
                transition=transition,
                metadata={"phase_advanced": True},
            )

        if transition.status == TransitionStatus.PENDING:
            services._dispatch_phase(junction, transition, actor=actor, now=now)
            return True
        return False


def expire_commands(now=None, *, actor: str = "worker") -> int:
    now = now or timezone.now()
    ids = list(
        ControllerCommand.objects.filter(
            status__in=[
                ControllerCommandStatus.PENDING,
                ControllerCommandStatus.SENT,
                ControllerCommandStatus.DELAYED,
            ],
            expires_at__lte=now,
        ).values_list("id", flat=True)[:100]
    )
    count = 0
    for command_id in ids:
        with transaction.atomic():
            preview = (
                ControllerCommand.objects.filter(pk=command_id)
                .values("junction_id")
                .first()
            )
            if preview is None:
                continue
            junction = lock_junction(preview["junction_id"])
            try:
                command = (
                    ControllerCommand.objects.select_for_update()
                    .select_related("transition")
                    .get(pk=command_id)
                )
            except ControllerCommand.DoesNotExist:
                continue
            if services.timeout_command_locked(
                junction, command, now=now, actor=actor
            ):
                count += 1
    return count


def _heartbeat(worker_id: str, *, actions: int, tick_ms: int, recovery=None, now=None):
    now = now or timezone.now()
    heartbeat, created = WorkerHeartbeat.objects.get_or_create(
        worker_id=worker_id,
        defaults={
            "last_seen_at": now,
            "started_at": now,
            "last_tick_ms": tick_ms,
            "processed_actions": actions,
            "recovery_report": recovery or {},
        },
    )
    if not created:
        heartbeat.last_seen_at = now
        heartbeat.last_tick_ms = tick_ms
        heartbeat.processed_actions = actions
        heartbeat.save(update_fields=["last_seen_at", "last_tick_ms", "processed_actions"])
    return heartbeat


def run_tick(*, worker_id: str = "worker-1", now=None, actor: str = "worker") -> dict:
    """One non-blocking worker iteration. Safe to call from tests or cron."""
    started = time.perf_counter()
    now = now or timezone.now()
    actions = 0
    junction_ids = list(
        Junction.objects.filter(is_active=True)
        .order_by("id")
        .values_list("id", flat=True)
    )

    # 1. Manual override expiry (before scheduling so expired intent cannot win).
    for junction_id in junction_ids:
        with transaction.atomic():
            junction = lock_junction(junction_id)
            if services.expire_manual_override(junction, now=now, actor=actor):
                actions += 1

    # 2. Controller command deadlines -> TIMEOUT + fail-safe.
    actions += expire_commands(now, actor=actor)

    # 3. Due transition phases.
    due_ids = list(
        Transition.objects.filter(
            status__in=[TransitionStatus.PENDING, TransitionStatus.IN_PROGRESS],
            phase_due_at__lte=now,
        )
        .order_by("phase_due_at", "id")
        .values_list("id", flat=True)[:100]
    )
    for transition_id in due_ids:
        if advance_transition(transition_id, now=now, actor=actor):
            actions += 1

    # 4. Queue queued manual commands behind completed transitions.
    for junction_id in junction_ids:
        with transaction.atomic():
            junction = lock_junction(junction_id)
            if services.apply_next_queued_manual(junction, actor=actor):
                actions += 1

    # 5. Automatic / emergency scheduling.
    for junction_id in junction_ids:
        at_start = actions
        result = maybe_schedule(junction_id, now=now, actor=actor)
        if result.get("action") not in ("NONE", "HOLD"):
            actions += 1

    tick_ms = int((time.perf_counter() - started) * 1000)
    _heartbeat(worker_id, actions=actions, tick_ms=tick_ms, now=now)
    return {"worker_id": worker_id, "actions": actions, "tick_ms": tick_ms, "at": now.isoformat()}


def recover(
    *,
    worker_id: str = "worker-1",
    now=None,
    grace_seconds: int | None = None,
    actor: str = "worker",
) -> dict:
    """Crash-recovery protocol.

    * Expired commands become TIMEOUT + fail-safe.
    * A transition whose scheduled phase is overdue beyond the grace window is
      cancelled, never applied late. GREEN phases use a stricter 5s window.
    * Persisted desired/actual conflicts engage FAIL_SAFE with desired ALL_RED.
    * Dormant divergence (desired != actual) without any in-flight command is
      degraded rather than silently "fixed".
    * active_axis is reconciled from confirmed ACTUAL green, never desired.
    """
    now = now or timezone.now()
    grace = (
        settings.TRAFFIC_RECOVERY_GRACE_SECONDS
        if grace_seconds is None
        else grace_seconds
    )
    report = {
        "started_at": now.isoformat(),
        "grace_seconds": grace,
        "junctions": 0,
        "stale_transitions_cancelled": 0,
        "unsafe_states": 0,
        "timed_out_commands": 0,
        "reconciled_axes": 0,
        "details": [],
    }

    # Expired commands first: they may be the cause of a stuck transition.
    report["timed_out_commands"] = expire_commands(now, actor=actor)

    junction_ids = list(Junction.objects.order_by("id").values_list("id", flat=True))
    for junction_id in junction_ids:
        with transaction.atomic():
            junction = lock_junction(junction_id)
            report["junctions"] += 1
            desired = desired_states(junction)
            actual = actual_states(junction)
            details = []

            try:
                validate_signal_states(desired)
                validate_signal_states(actual)
            except SafetyInvariantError as exc:
                report["unsafe_states"] += 1
                services.engage_fail_safe_locked(
                    junction,
                    reason=f"Recovery found unsafe persisted state: {exc}",
                    safety_violation=True,
                    reported_states={"desired": desired, "actual": actual},
                    actor=actor,
                )
                details.append({"issue": "UNSAFE_STATE", "detail": str(exc)})
            else:
                transitions = list(
                    Transition.objects.select_for_update().filter(
                        junction=junction,
                        status__in=list(services.ACTIVE_TRANSITION_STATUSES),
                    )
                )
                for transition in transitions:
                    command = (
                        ControllerCommand.objects.select_for_update()
                        .filter(
                            transition=transition,
                            status__in=[
                                ControllerCommandStatus.PENDING,
                                ControllerCommandStatus.SENT,
                                ControllerCommandStatus.DELAYED,
                            ],
                        )
                        .order_by("-created_at", "-id")
                        .first()
                    )
                    if transition.status == TransitionStatus.WAITING_ACK:
                        if command is None:
                            services._cancel_transition(
                                junction,
                                transition,
                                status=TransitionStatus.FAILED,
                                reason="Recovery: transition awaited an ACK but no command exists.",
                                actor=actor,
                            )
                            services.engage_fail_safe_locked(
                                junction,
                                reason="Recovery: orphaned waiting transition.",
                                actor=actor,
                            )
                            details.append(
                                {"issue": "ORPHANED_WAITING_ACK", "transition": transition.pk}
                            )
                            report["stale_transitions_cancelled"] += 1
                        continue

                    overdue = (
                        transition.phase_due_at is not None
                        and transition.phase_due_at < now
                    )
                    threshold = (
                        STALE_GREEN_GRACE_SECONDS
                        if transition.phase == TransitionPhase.ACTIVATE_GREEN
                        else grace
                    )
                    stale = overdue and (
                        now - transition.phase_due_at
                    ).total_seconds() > threshold
                    if stale:
                        services._cancel_transition(
                            junction,
                            transition,
                            status=TransitionStatus.EXPIRED,
                            reason=(
                                "Recovery rejected stale scheduled transition "
                                f"(phase {transition.phase}, overdue beyond {threshold}s)."
                            ),
                            actor=actor,
                        )
                        services.engage_fail_safe_locked(
                            junction,
                            reason="Recovery rejected a stale scheduled GREEN transition.",
                            actor=actor,
                        )
                        report["stale_transitions_cancelled"] += 1
                        details.append(
                            {
                                "issue": "STALE_TRANSITION",
                                "transition": transition.pk,
                                "phase": transition.phase,
                            }
                        )

                # Reconcile active_axis from physical (actual) greens.
                physical_axis = _actual_green_axis(actual)
                if physical_axis != junction.active_axis:
                    old_axis = junction.active_axis
                    if physical_axis and not junction.active_since:
                        active_since = now
                    elif physical_axis:
                        active_since = junction.active_since
                    else:
                        active_since = None
                    services._touch_junction(
                        junction, active_axis=physical_axis, active_since=active_since
                    )
                    report["reconciled_axes"] += 1
                    details.append(
                        {
                            "issue": "ACTIVE_AXIS_RECONCILED",
                            "from": old_axis,
                            "to": physical_axis,
                        }
                    )

                has_active_transition = Transition.objects.filter(
                    junction=junction,
                    status__in=list(services.ACTIVE_TRANSITION_STATUSES),
                ).exists()
                outstanding = ControllerCommand.objects.filter(
                    junction=junction,
                    status__in=[
                        ControllerCommandStatus.PENDING,
                        ControllerCommandStatus.SENT,
                        ControllerCommandStatus.DELAYED,
                    ],
                ).exists()
                if (
                    desired != actual
                    and not has_active_transition
                    and not outstanding
                    and junction.mode
                    not in (JunctionMode.DEGRADED, JunctionMode.FAIL_SAFE)
                ):
                    report["unsafe_states"] += 1
                    services.engage_fail_safe_locked(
                        junction,
                        reason="Recovery found desired/actual divergence without an in-flight command.",
                        actor=actor,
                    )
                    details.append({"issue": "DORMANT_DIVERGENCE"})

            record(
                junction,
                AuditEventType.RECOVERY,
                actor=actor,
                previous_state={"desired": desired, "actual": actual},
                new_state={
                    "desired": desired_states(junction),
                    "actual": actual_states(junction),
                    "mode": junction.mode,
                    "active_axis": junction.active_axis,
                },
                metadata={"worker_id": worker_id, "details": details},
            )
            if details:
                report["details"].append({"junction_id": junction_id, "issues": details})

    _heartbeat(worker_id, actions=0, tick_ms=0, recovery=report, now=now)
    logger.info("Recovery report: %s", report)
    return report
