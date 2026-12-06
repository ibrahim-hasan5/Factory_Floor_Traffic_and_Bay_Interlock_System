"""Transactional traffic services.

This module contains the only code allowed to mutate signals, transitions and
controller commands. Every public function acquires the per-junction lock and
runs in a single database transaction.

Key safety policy
-----------------
* Desired state is intent; actual state changes only from a controller ACK.
* A GREEN command is only dispatched after the controller has confirmed
  YELLOW, then ALL_RED. Yellow/red dwell timers start on ACK confirmation.
* Any NACK, OFFLINE, timeout, ACK mismatch or unsafe ACK payload engages a
  fail-safe: cancel transitions, drive desired ALL_RED, and stop scheduling.
  Automatic operation resumes only through an explicit operator
  RETURN_TO_AUTOMATIC while the controller is ONLINE.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.audit.services import record
from apps.common.exceptions import (
    CommandRejectedError,
    ConflictError,
    ControllerError,
    NotFoundError,
    SafetyViolationError,
    ValidationError,
)
from apps.common.locking import lock_junction
from apps.junctions.constants import (
    AXIS_OF,
    AuditEventType,
    ControllerCommandStatus,
    ControllerStatus,
    Direction,
    JunctionMode,
    OperatorCommandStatus,
    OperatorCommandType,
    SignalState,
    TransitionOrigin,
    TransitionPhase,
    TransitionStatus,
)
from apps.junctions.models import Junction, JunctionDirection, Signal
from apps.traffic.models import ControllerCommand, OperatorCommand, Transition
from apps.traffic.state_machine import (
    SafetyInvariantError,
    active_axis,
    all_red_states,
    assert_legal_transition,
    build_clearance_plan,
    green_directions,
    is_axis_green,
    validate_signal_states,
)

ACTIVE_TRANSITION_STATUSES = (
    TransitionStatus.PENDING,
    TransitionStatus.WAITING_ACK,
    TransitionStatus.IN_PROGRESS,
)
TERMINAL_CONTROLLER_STATUSES = {
    ControllerCommandStatus.ACKED,
    ControllerCommandStatus.NACKED,
    ControllerCommandStatus.OFFLINE,
    ControllerCommandStatus.TIMEOUT,
    ControllerCommandStatus.CANCELLED,
}


@dataclass
class CommandResult:
    command: OperatorCommand
    http_status: int = 202
    message: str = ""


@dataclass
class AckResult:
    command: ControllerCommand
    already_processed: bool = False
    safety_violation: bool = False
    message: str = ""


# ---------------------------------------------------------------------------
# Internal helpers (callers must hold the junction lock)
# ---------------------------------------------------------------------------

def _now():
    return timezone.now()


def _signal_rows(junction):
    return list(
        Signal.objects.select_for_update().filter(junction=junction).order_by("direction")
    )


def _desired_states(junction) -> dict[str, str]:
    return {
        row.direction: row.desired_state for row in _signal_rows(junction)
    }


def _actual_states(junction) -> dict[str, str]:
    return {
        row.direction: row.actual_state for row in _signal_rows(junction)
    }


def _state_snapshot(junction) -> dict:
    desired = {s.direction: s.desired_state for s in junction.signals.all()}
    actual = {s.direction: s.actual_state for s in junction.signals.all()}
    return {"desired": desired, "actual": actual}


def _touch_junction(junction, **fields):
    for key, value in fields.items():
        setattr(junction, key, value)
    junction.version += 1
    update_fields = list(fields.keys()) + ["version", "updated_at"]
    junction.save(update_fields=update_fields)


def _write_desired(
    junction,
    next_states: dict[str, str],
    *,
    actor: str,
    reason: str,
    transition=None,
    enforce_sequence: bool = True,
) -> dict:
    validate_signal_states(next_states)
    rows = _signal_rows(junction)
    previous = {row.direction: row.desired_state for row in rows}
    try:
        validate_signal_states(
            {row.direction: row.actual_state for row in rows}
        )
    except SafetyInvariantError as exc:
        # Never proceed on a physically unsafe reported state.
        raise SafetyViolationError(str(exc)) from exc
    if enforce_sequence:
        try:
            assert_legal_transition(previous, next_states)
        except SafetyInvariantError as exc:
            raise SafetyViolationError(str(exc)) from exc

    changed = []
    now = _now()
    for row in rows:
        target = next_states[row.direction]
        if row.desired_state != target:
            row.desired_state = target
            row.desired_updated_at = now
            row.save(update_fields=["desired_state", "desired_updated_at", "updated_at"])
            changed.append(row.direction)
    if changed:
        _touch_junction(junction)
        record(
            junction,
            AuditEventType.SIGNAL_DESIRED_CHANGED,
            actor=actor,
            previous_state={"desired": previous},
            new_state={"desired": next_states},
            transition=transition,
            metadata={"reason": reason, "changed_directions": changed},
        )
    return previous


def _write_actual(
    junction,
    actual_states: dict[str, str],
    *,
    actor: str,
    transition=None,
    controller_command=None,
) -> dict:
    validate_signal_states(actual_states)
    rows = _signal_rows(junction)
    previous = {row.direction: row.actual_state for row in rows}
    now = _now()
    for row in rows:
        target = actual_states[row.direction]
        if row.actual_state != target:
            row.actual_state = target
            row.actual_updated_at = now
            row.save(update_fields=["actual_state", "actual_updated_at", "updated_at"])
    if previous != actual_states:
        _touch_junction(junction)
        record(
            junction,
            AuditEventType.SIGNAL_ACTUAL_CHANGED,
            actor=actor,
            previous_state={"actual": previous},
            new_state={"actual": actual_states},
            transition=transition,
            controller_command=controller_command,
            metadata={"source": "controller_ack"},
        )
    return previous


def _set_mode(junction, new_mode: str, *, actor: str, reason: str, metadata=None):
    old_mode = junction.mode
    if old_mode == new_mode:
        return
    _touch_junction(
        junction,
        mode=new_mode,
        manual_expires_at=(
            None if new_mode == JunctionMode.AUTOMATIC else junction.manual_expires_at
        ),
    )
    record(
        junction,
        AuditEventType.MODE_CHANGED,
        actor=actor,
        previous_state={"mode": old_mode},
        new_state={"mode": new_mode},
        metadata={"reason": reason, **(metadata or {})},
    )


def _active_transition(junction) -> Transition | None:
    return (
        Transition.objects.select_for_update()
        .filter(junction=junction, status__in=list(ACTIVE_TRANSITION_STATUSES))
        .order_by("-created_at", "-id")
        .first()
    )


def _outstanding_commands(junction, *, transition=None):
    queryset = ControllerCommand.objects.select_for_update().filter(
        junction=junction,
        status__in=[
            ControllerCommandStatus.PENDING,
            ControllerCommandStatus.SENT,
            ControllerCommandStatus.DELAYED,
        ],
    )
    if transition is not None:
        queryset = queryset.filter(transition=transition)
    return list(queryset)


def _cancel_commands(junction, *, transition=None, reason: str, actor: str):
    for command in _outstanding_commands(junction, transition=transition):
        command.status = ControllerCommandStatus.CANCELLED
        command.detail = reason
        command.save(update_fields=["status", "detail"])
        record(
            junction,
            AuditEventType.CONTROLLER_COMMAND_SENT,
            actor=actor,
            previous_state={"controller_command_status": "OUTSTANDING"},
            new_state={"controller_command_status": command.status},
            controller_command=command,
            metadata={"cancelled": True, "reason": reason},
        )


def _create_controller_command(
    junction,
    *,
    transition,
    states: dict[str, str],
    command_type=ControllerCommand.Type.SET_SIGNALS,
    actor: str,
    controller_offline: bool = False,
) -> ControllerCommand:
    now = _now()
    status = (
        ControllerCommandStatus.OFFLINE
        if controller_offline
        else ControllerCommandStatus.SENT
    )
    command = ControllerCommand.objects.create(
        junction=junction,
        transition=transition,
        command_type=command_type,
        desired_payload={
            "signals": states,
            "transition_uid": str(transition.transition_uid) if transition else None,
        },
        status=status,
        controller_id=junction.controller_id,
        sent_at=None if controller_offline else now,
        expires_at=None
        if controller_offline
        else now + timedelta(seconds=junction.command_timeout_seconds),
        detail="Controller is OFFLINE; command was not delivered." if controller_offline else "",
    )
    record(
        junction,
        AuditEventType.CONTROLLER_COMMAND_SENT,
        actor=actor,
        previous_state={},
        new_state={
            "controller_command_status": command.status,
            "signals": states,
        },
        transition=transition,
        controller_command=command,
        metadata={"offline": controller_offline},
    )
    return command


def _transition_audit_state(junction, transition) -> dict:
    return {
        "transition": transition.pk,
        "phase": transition.phase,
        "status": transition.status,
        "target_axis": transition.target_axis,
        "mode": junction.mode,
        **_state_snapshot(junction),
    }


def _cancel_transition(
    junction,
    transition,
    *,
    status=TransitionStatus.CANCELLED,
    reason: str,
    actor: str,
):
    if transition is None or transition.is_terminal:
        return
    _cancel_commands(junction, transition=transition, reason=reason, actor=actor)
    previous = _transition_audit_state(junction, transition)
    transition.status = status
    transition.detail = reason
    transition.completed_at = _now()
    transition.phase_due_at = None
    transition.version += 1
    transition.save(
        update_fields=[
            "status",
            "detail",
            "completed_at",
            "phase_due_at",
            "version",
            "updated_at",
        ]
    )
    if transition.operator_command_id:
        command = OperatorCommand.objects.select_for_update().get(
            pk=transition.operator_command_id
        )
        if command.status in (
            OperatorCommandStatus.PENDING,
            OperatorCommandStatus.QUEUED,
            OperatorCommandStatus.ACCEPTED,
        ):
            command.status = (
                OperatorCommandStatus.SUPERSEDED
                if status == TransitionStatus.CANCELLED
                else OperatorCommandStatus.FAILED
            )
            command.rejection_reason = reason
            command.processed_at = _now()
            command.save(
                update_fields=["status", "rejection_reason", "processed_at"]
            )
    record(
        junction,
        AuditEventType.TRANSITION_CANCELLED
        if status == TransitionStatus.CANCELLED
        else AuditEventType.TRANSITION_FAILED,
        actor=actor,
        previous_state=previous,
        new_state=_transition_audit_state(junction, transition),
        transition=transition,
        metadata={"reason": reason},
    )
    _touch_junction(junction)


def create_transition_locked(
    junction,
    *,
    target_axis: str,
    origin: str,
    target_direction: str | None = None,
    operator_command: OperatorCommand | None = None,
    reason: str = "",
    actor: str = "system",
) -> Transition | None:
    """Create a clearance plan; returns None when the axis is already green.

    Must be called with the junction row locked. A database partial unique
    constraint additionally prevents two active transitions.
    """
    if junction.mode in (JunctionMode.FAIL_SAFE, JunctionMode.DEGRADED):
        raise CommandRejectedError(
            "Junction is in a fail-safe/degraded mode; recover before requesting green.",
            code="RECOVERY_REQUIRED",
        )
    if junction.controller_status == ControllerStatus.OFFLINE:
        raise CommandRejectedError(
            "Controller is OFFLINE; the transition cannot be executed safely.",
            code="CONTROLLER_OFFLINE",
        )

    active = _active_transition(junction)
    if active is not None:
        raise ConflictError(
            "Another transition is already in progress.",
            details={"transition_id": active.pk, "phase": active.phase},
        )

    desired = _desired_states(junction)
    actual = _actual_states(junction)
    validate_signal_states(desired)
    validate_signal_states(actual)

    if is_axis_green(desired, target_axis) and is_axis_green(actual, target_axis):
        return None

    plan = build_clearance_plan(desired, target_axis)
    now = _now()
    transition = Transition.objects.create(
        junction=junction,
        target_axis=str(plan.target_axis),
        target_direction=target_direction,
        origin=origin,
        status=TransitionStatus.PENDING,
        phase=TransitionPhase.CLEAR_YELLOW,
        operator_command=operator_command,
        phase_due_at=now,
        reason=reason,
        metadata={
            "from_axis": str(plan.from_axis) if plan.from_axis else None,
            "yellow_seconds": junction.yellow_seconds,
            "all_red_seconds": junction.all_red_seconds,
        },
    )
    _touch_junction(junction)
    record(
        junction,
        AuditEventType.TRANSITION_CREATED,
        actor=actor,
        new_state={
            "transition": transition.pk,
            "status": transition.status,
            "phase": transition.phase,
            "target_axis": transition.target_axis,
            "origin": transition.origin,
            **_state_snapshot(junction),
        },
        transition=transition,
        operator_command=operator_command,
        metadata={"reason": reason},
    )
    return transition


def request_emergency_transition_locked(
    junction,
    *,
    direction: str,
    operator_command=None,
    reason: str,
    actor: str,
) -> Transition | None:
    """Emergency arbitration used by both operator commands and the worker.

    Emergency intent outranks automatic/manual scheduling, but it never skips
    the clearance sequence. Any in-flight transition toward another axis is
    cancelled and replaced by a normal YELLOW -> ALL_RED -> GREEN sequence.
    """
    target_axis = str(AXIS_OF[Direction(direction)])
    previous_mode = junction.mode
    active = _active_transition(junction)
    if active is not None and active.target_axis == target_axis:
        if junction.mode != JunctionMode.EMERGENCY:
            _set_mode(
                junction,
                JunctionMode.EMERGENCY,
                actor=actor,
                reason="Emergency already being served.",
            )
            _touch_junction(
                junction,
                mode_before_emergency=(
                    previous_mode
                    if previous_mode != JunctionMode.EMERGENCY
                    else junction.mode_before_emergency
                ),
            )
        return active
    if active is not None:
        _cancel_transition(
            junction,
            active,
            status=TransitionStatus.CANCELLED,
            reason=f"Emergency preemption toward {target_axis}.",
            actor=actor,
        )
    transition = create_transition_locked(
        junction,
        target_axis=target_axis,
        origin=TransitionOrigin.EMERGENCY,
        target_direction=direction,
        operator_command=operator_command,
        reason=reason,
        actor=actor,
    )
    _set_mode(
        junction,
        JunctionMode.EMERGENCY,
        actor=actor,
        reason="Emergency preemption accepted.",
        metadata={"previous_mode": previous_mode},
    )
    _touch_junction(
        junction,
        mode_before_emergency=(
            previous_mode
            if previous_mode != JunctionMode.EMERGENCY
            else junction.mode_before_emergency
        ),
    )
    return transition


# ---------------------------------------------------------------------------
# Transition phase execution
# ---------------------------------------------------------------------------

def _dispatch_phase(junction, transition, *, actor: str = "worker", now=None):
    now = now or _now()
    desired = _desired_states(junction)
    actual = _actual_states(junction)
    try:
        validate_signal_states(desired)
        validate_signal_states(actual)
    except SafetyInvariantError as exc:
        engage_fail_safe_locked(
            junction,
            reason=f"Persisted unsafe state: {exc}",
            safety_violation=True,
            actor=actor,
        )
        return

    if junction.controller_status == ControllerStatus.OFFLINE:
        _cancel_transition(
            junction,
            transition,
            status=TransitionStatus.FAILED,
            reason="Controller OFFLINE during transition.",
            actor=actor,
        )
        engage_fail_safe_locked(
            junction, reason="Controller OFFLINE during transition.", actor=actor
        )
        return

    if transition.phase == TransitionPhase.CLEAR_YELLOW:
        yellow_axis = active_axis(actual) or active_axis(desired) or transition.target_axis
        next_states = {
            d.value: (
                SignalState.YELLOW.value
                if AXIS_OF[d] == yellow_axis
                else SignalState.RED.value
            )
            for d in Direction
        }
    elif transition.phase == TransitionPhase.ALL_RED:
        next_states = all_red_states()
    elif transition.phase == TransitionPhase.ACTIVATE_GREEN:
        # Physical interlock: the controller must have confirmed ALL_RED.
        if any(state != SignalState.RED for state in actual.values()):
            _cancel_transition(
                junction,
                transition,
                status=TransitionStatus.FAILED,
                reason="GREEN blocked: controller has not confirmed ALL_RED.",
                actor=actor,
            )
            engage_fail_safe_locked(
                junction,
                reason="GREEN blocked by actual-state interlock.",
                actor=actor,
            )
            return
        next_states = {
            d.value: (
                SignalState.GREEN.value
                if AXIS_OF[d] == str(transition.target_axis)
                else SignalState.RED.value
            )
            for d in Direction
        }
    else:  # pragma: no cover - defensive
        return

    try:
        _write_desired(
            junction,
            next_states,
            actor=actor,
            reason=f"transition {transition.pk} phase {transition.phase}",
            transition=transition,
        )
    except SafetyViolationError as exc:
        _cancel_transition(
            junction,
            transition,
            status=TransitionStatus.FAILED,
            reason=f"Safety validation blocked phase: {exc.message}",
            actor=actor,
        )
        engage_fail_safe_locked(
            junction, reason=f"Unsafe desired transition: {exc.message}", actor=actor
        )
        return

    command = _create_controller_command(
        junction,
        transition=transition,
        states=next_states,
        actor=actor,
    )
    transition.status = TransitionStatus.WAITING_ACK
    transition.phase_started_at = now
    transition.phase_due_at = None
    transition.version += 1
    transition.save(
        update_fields=[
            "status",
            "phase_started_at",
            "phase_due_at",
            "version",
            "updated_at",
        ]
    )
    _touch_junction(junction)
    record(
        junction,
        AuditEventType.TRANSITION_PHASE,
        actor=actor,
        direction=(
            transition.target_direction if transition.phase == TransitionPhase.ACTIVATE_GREEN else None
        ),
        previous_state={"phase": transition.phase},
        new_state={
            "phase": transition.phase,
            "status": transition.status,
            "desired": next_states,
            "controller_command_uid": str(command.command_uid),
        },
        transition=transition,
        controller_command=command,
        metadata={"awaiting_ack": True},
    )


# ---------------------------------------------------------------------------
# Fail-safe
# ---------------------------------------------------------------------------

def engage_fail_safe_locked(
    junction,
    *,
    reason: str,
    controller_offline: bool = False,
    safety_violation: bool = False,
    reported_states: dict | None = None,
    actor: str = "system",
):
    """Cancel all in-flight intent and demand ALL_RED. Actual state is never
    fabricated; it changes only if the controller later ACKs the all-red
    command."""
    now = _now()
    active = _active_transition(junction)
    if active is not None:
        _cancel_transition(
            junction,
            active,
            status=TransitionStatus.FAILED,
            reason=f"Fail-safe: {reason}",
            actor=actor,
        )
    _cancel_commands(
        junction,
        reason=f"Fail-safe superseded outstanding command: {reason}",
        actor=actor,
    )

    actual = _actual_states(junction)
    try:
        validate_signal_states(actual)
        actual_conflict = False
    except SafetyInvariantError:
        actual_conflict = True

    desired = _desired_states(junction)
    try:
        if desired != all_red_states():
            _write_desired(
                junction,
                all_red_states(),
                actor=actor,
                reason=f"fail-safe: {reason}",
                transition=None,
                enforce_sequence=False,
            )
    except SafetyViolationError:
        # Even the fail-safe write is blocked only if persistence itself is
        # unsafe; force the intent rather than leaving a green desired state.
        Signal.objects.filter(junction=junction).update(desired_state=SignalState.RED)
        _touch_junction(junction)

    target_mode = (
        JunctionMode.FAIL_SAFE if (actual_conflict or safety_violation) else JunctionMode.DEGRADED
    )
    if junction.mode != target_mode:
        _set_mode(junction, target_mode, actor=actor, reason=reason)
    _touch_junction(junction, degraded_reason=reason, active_axis=None, active_since=None)

    _create_controller_command(
        junction,
        transition=None,
        states=all_red_states(),
        command_type=ControllerCommand.Type.FAIL_SAFE_ALL_RED,
        actor=actor,
        controller_offline=controller_offline or junction.controller_status == ControllerStatus.OFFLINE,
    )
    record(
        junction,
        AuditEventType.FAIL_SAFE_ENGAGED,
        actor=actor,
        previous_state={"desired": desired, "actual": actual},
        new_state={"desired": all_red_states(), "actual": actual},
        metadata={
            "reason": reason,
            "mode": target_mode,
            "controller_offline": controller_offline,
            "reported_unsafe_states": reported_states or {},
            "actual_conflict": actual_conflict,
        },
    )


# ---------------------------------------------------------------------------
# Controller ACK / NACK / OFFLINE / DELAYED
# ---------------------------------------------------------------------------

def _normalise_actual_payload(payload: dict | None) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValidationError("actual_signals must be an object keyed by direction.")
    result = {}
    for direction in Direction:
        value = payload.get(direction.value, payload.get(direction))
        if value is None:
            raise ValidationError(
                f"actual_signals is missing {direction.value}.",
                details={"missing": direction.value},
            )
        try:
            result[direction.value] = SignalState(str(value)).value
        except ValueError as exc:
            raise ValidationError(
                f"Invalid actual signal state {value!r} for {direction.value}."
            ) from exc
    return result


def handle_controller_ack(
    command_uid,
    outcome: str,
    *,
    actual_signals: dict | None = None,
    reason: str = "",
    delay_seconds: int = 3,
    controller_id: str = "",
    actor: str = "controller",
) -> AckResult:
    outcome = (outcome or "").upper()
    if outcome not in {"ACK", "NACK", "OFFLINE", "DELAYED"}:
        raise ValidationError(
            "outcome must be one of ACK, NACK, OFFLINE, DELAYED.",
            details={"outcome": outcome},
        )
    if not 1 <= int(delay_seconds) <= 300:
        raise ValidationError("delay_seconds must be between 1 and 300.")

    with transaction.atomic():
        preview = (
            ControllerCommand.objects.filter(command_uid=str(command_uid))
            .values("junction_id")
            .first()
        )
        if preview is None:
            raise NotFoundError(
                f"Controller command {command_uid} not found.",
                details={"command_uid": str(command_uid)},
            )
        # Lock order is always junction -> command/transition to avoid
        # PostgreSQL deadlocks with the worker and operator command services.
        junction = lock_junction(preview["junction_id"])
        command = (
            ControllerCommand.objects.select_for_update()
            .select_related("junction", "transition")
            .filter(command_uid=str(command_uid))
            .first()
        )
        if command is None:
            raise NotFoundError(
                f"Controller command {command_uid} not found.",
                details={"command_uid": str(command_uid)},
            )
        now = _now()

        if command.status in TERMINAL_CONTROLLER_STATUSES:
            return AckResult(
                command,
                already_processed=True,
                message=f"Command already terminal ({command.status}); ACK ignored.",
            )

        transition = command.transition
        desired = command.desired_payload.get("signals", {})

        if outcome == "ACK":
            if actual_signals is None:
                # This endpoint *is* the controller simulator. An omitted
                # payload means "simulator applied the commanded state".
                actual_signals = desired
            normalised = _normalise_actual_payload(actual_signals)

            try:
                validate_signal_states(normalised)
            except SafetyInvariantError as exc:
                command.status = ControllerCommandStatus.NACKED
                command.ack_at = now
                command.response_payload = normalised
                command.detail = f"Unsafe actual state reported: {exc}"
                command.save(
                    update_fields=["status", "ack_at", "response_payload", "detail"]
                )
                _touch_junction(junction, controller_status=ControllerStatus.ONLINE)
                engage_fail_safe_locked(
                    junction,
                    reason="Controller reported conflicting GREEN signals.",
                    safety_violation=True,
                    reported_states=normalised,
                    actor=actor,
                )
                record(
                    junction,
                    AuditEventType.SAFETY_VIOLATION,
                    actor=actor,
                    previous_state={"actual": _actual_states(junction)},
                    new_state={"reported_actual": normalised},
                    controller_command=command,
                    metadata={"reason": str(exc)},
                )
                return AckResult(command, safety_violation=True, message=str(exc))

            desired_normalised = _normalise_actual_payload(desired) if desired else {}
            if desired_normalised and normalised != desired_normalised:
                command.status = ControllerCommandStatus.NACKED
                command.ack_at = now
                command.response_payload = normalised
                command.detail = "ACK payload does not match commanded desired state."
                command.save(
                    update_fields=["status", "ack_at", "response_payload", "detail"]
                )
                _touch_junction(junction, controller_status=ControllerStatus.ONLINE)
                if transition is not None:
                    _cancel_transition(
                        junction,
                        transition,
                        status=TransitionStatus.FAILED,
                        reason="ACK state mismatch.",
                        actor=actor,
                    )
                engage_fail_safe_locked(
                    junction,
                    reason="Controller ACK state mismatch.",
                    reported_states=normalised,
                    actor=actor,
                )
                return AckResult(command, message="ACK state mismatch; degraded.")

            _write_actual(
                junction,
                normalised,
                actor=actor,
                transition=transition,
                controller_command=command,
            )
            command.status = ControllerCommandStatus.ACKED
            command.ack_at = now
            command.response_payload = normalised
            command.detail = reason
            command.save(
                update_fields=["status", "ack_at", "response_payload", "detail"]
            )
            _touch_junction(junction, controller_status=ControllerStatus.ONLINE)
            record(
                junction,
                AuditEventType.CONTROLLER_ACK,
                actor=actor,
                previous_state={"command_status": "SENT"},
                new_state={
                    "command_status": command.status,
                    "actual": normalised,
                },
                transition=transition,
                controller_command=command,
                metadata={"reason": reason, "controller_id": controller_id},
            )

            if transition is not None and transition.status == TransitionStatus.WAITING_ACK:
                if transition.phase == TransitionPhase.CLEAR_YELLOW:
                    transition.status = TransitionStatus.IN_PROGRESS
                    transition.phase_due_at = now + timedelta(
                        seconds=junction.yellow_seconds
                    )
                    _touch_junction(
                        junction,
                        active_axis=str(active_axis(normalised)) if active_axis(normalised) else None,
                    )
                elif transition.phase == TransitionPhase.ALL_RED:
                    transition.status = TransitionStatus.IN_PROGRESS
                    transition.phase_due_at = now + timedelta(
                        seconds=junction.all_red_seconds
                    )
                    _touch_junction(junction, active_axis=None, active_since=None)
                elif transition.phase == TransitionPhase.ACTIVATE_GREEN:
                    transition.status = TransitionStatus.COMPLETED
                    transition.completed_at = now
                    transition.phase_due_at = None
                    _touch_junction(
                        junction,
                        active_axis=transition.target_axis,
                        active_since=now,
                    )
                    if transition.operator_command_id:
                        op = OperatorCommand.objects.select_for_update().get(
                            pk=transition.operator_command_id
                        )
                        op.status = OperatorCommandStatus.COMPLETED
                        op.processed_at = now
                        op.save(update_fields=["status", "processed_at"])
                    record(
                        junction,
                        AuditEventType.TRANSITION_COMPLETED,
                        actor=actor,
                        direction=transition.target_direction,
                        previous_state={"status": "WAITING_ACK"},
                        new_state={
                            "status": transition.status,
                            "actual": normalised,
                            "active_axis": junction.active_axis,
                        },
                        transition=transition,
                        controller_command=command,
                    )
                    _after_transition_completed(junction, transition, actor=actor)
                transition.version += 1
                transition.save(
                    update_fields=["status", "phase_due_at", "completed_at", "version", "updated_at"]
                )
            return AckResult(command)

        if outcome == "DELAYED":
            command.status = ControllerCommandStatus.DELAYED
            command.delayed_until = now + timedelta(seconds=int(delay_seconds))
            command.expires_at = command.delayed_until + timedelta(
                seconds=junction.command_timeout_seconds
            )
            command.response_payload = {"reason": reason, "delay_seconds": delay_seconds}
            command.detail = reason or f"Controller delayed ACK by {delay_seconds}s."
            command.save(
                update_fields=[
                    "status",
                    "delayed_until",
                    "expires_at",
                    "response_payload",
                    "detail",
                ]
            )
            _touch_junction(junction, controller_status=ControllerStatus.ONLINE)
            record(
                junction,
                AuditEventType.CONTROLLER_DELAYED,
                actor=actor,
                new_state={"controller_command_status": command.status},
                transition=transition,
                controller_command=command,
                metadata={"delay_seconds": delay_seconds, "reason": reason},
            )
            return AckResult(command, message="Delayed ACK recorded; awaiting final ACK.")

        if outcome == "NACK":
            command.status = ControllerCommandStatus.NACKED
            command.ack_at = now
            command.response_payload = {"reason": reason}
            command.detail = reason or "Controller rejected the command."
            command.save(
                update_fields=["status", "ack_at", "response_payload", "detail"]
            )
            _touch_junction(junction, controller_status=ControllerStatus.ONLINE)
            record(
                junction,
                AuditEventType.CONTROLLER_NACK,
                actor=actor,
                new_state={"controller_command_status": command.status},
                transition=transition,
                controller_command=command,
                metadata={"reason": reason},
            )
            if transition is not None:
                _cancel_transition(
                    junction,
                    transition,
                    status=TransitionStatus.FAILED,
                    reason="Controller NACK.",
                    actor=actor,
                )
            engage_fail_safe_locked(
                junction, reason=f"Controller NACK: {reason or 'no reason given'}", actor=actor
            )
            return AckResult(command)

        # OFFLINE
        command.status = ControllerCommandStatus.OFFLINE
        command.ack_at = now
        command.response_payload = {"reason": reason}
        command.detail = reason or "Controller reported OFFLINE."
        command.save(update_fields=["status", "ack_at", "response_payload", "detail"])
        _touch_junction(junction, controller_status=ControllerStatus.OFFLINE)
        record(
            junction,
            AuditEventType.CONTROLLER_OFFLINE,
            actor=actor,
            new_state={"controller_status": ControllerStatus.OFFLINE},
            transition=transition,
            controller_command=command,
            metadata={"reason": reason},
        )
        if transition is not None:
            _cancel_transition(
                junction,
                transition,
                status=TransitionStatus.FAILED,
                reason="Controller OFFLINE.",
                actor=actor,
            )
        engage_fail_safe_locked(
            junction,
            reason="Controller OFFLINE.",
            controller_offline=True,
            actor=actor,
        )
        return AckResult(command)


def _after_transition_completed(junction, transition, *, actor: str):
    now = _now()
    if junction.mode == JunctionMode.EMERGENCY:
        reconcile_emergency_mode_locked(junction, actor=actor, now=now)


def reconcile_emergency_mode_locked(junction, *, actor: str, now=None):
    """Leave EMERGENCY only when no emergency vehicle remains waiting and no
    emergency transition is in flight. A still-valid manual window is restored;
    otherwise control returns to AUTOMATIC."""
    now = now or _now()
    if junction.mode != JunctionMode.EMERGENCY:
        return
    if _active_transition(junction) is not None:
        return
    from apps.telemetry.models import VehiclePresence

    if VehiclePresence.objects.filter(
        junction=junction, is_active=True, vehicle_type="EMERGENCY"
    ).exists():
        return
    prior = junction.mode_before_emergency or JunctionMode.AUTOMATIC
    if prior == JunctionMode.MANUAL:
        valid_manual = (
            junction.manual_expires_at is not None
            and junction.manual_expires_at > now
        )
        if not valid_manual:
            prior = JunctionMode.AUTOMATIC
    _set_mode(
        junction,
        prior,
        actor=actor,
        reason="Emergency cleared; restoring prior mode.",
    )
    _touch_junction(junction, mode_before_emergency=None)
    record(
        junction,
        AuditEventType.RECOVERY,
        actor=actor,
        previous_state={"mode": JunctionMode.EMERGENCY},
        new_state={"mode": prior},
        metadata={"reason": "EMERGENCY_CLEARED"},
    )


# ---------------------------------------------------------------------------
# Operator commands & arbitration
# ---------------------------------------------------------------------------

def _reject(command, junction, reason: str, code: str, *, actor: str):
    command.status = OperatorCommandStatus.REJECTED
    command.rejection_reason = reason
    command.processed_at = _now()
    command.save(update_fields=["status", "rejection_reason", "processed_at"])
    record(
        junction,
        AuditEventType.COMMAND_REJECTED,
        direction=command.direction,
        actor=actor,
        previous_state={"command_status": "PENDING"},
        new_state={"command_status": command.status, "reason": reason},
        operator_command=command,
        metadata={"code": code, "command_type": command.command_type},
    )
    return CommandResult(command, http_status=409, message=reason)


def _supersede_queued(junction, *, keep=None, actor: str, reason: str):
    queued = OperatorCommand.objects.select_for_update().filter(
        junction=junction,
        status=OperatorCommandStatus.QUEUED,
        command_type=OperatorCommandType.MANUAL_GREEN_REQUEST,
    )
    for existing in queued:
        if keep is not None and existing.pk == keep.pk:
            continue
        existing.status = OperatorCommandStatus.SUPERSEDED
        existing.rejection_reason = reason
        existing.processed_at = _now()
        existing.save(update_fields=["status", "rejection_reason", "processed_at"])
        record(
            junction,
            AuditEventType.COMMAND_SUPERSEDED,
            direction=existing.direction,
            actor=actor,
            previous_state={"command_status": "QUEUED"},
            new_state={"command_status": existing.status},
            operator_command=existing,
            metadata={"reason": reason},
        )


def submit_operator_command(
    junction_id: int,
    *,
    command_type: str,
    direction: str | None = None,
    operator_name: str = "operator",
    note: str = "",
    expected_version: int | None = None,
    actor: str | None = None,
) -> CommandResult:
    actor = actor or operator_name or "operator"
    if command_type not in {t.value for t in OperatorCommandType}:
        raise ValidationError(
            "Unsupported command_type.", details={"command_type": command_type}
        )
    if command_type != OperatorCommandType.RETURN_TO_AUTOMATIC and not direction:
        raise ValidationError(
            f"direction is required for {command_type}.", details={"direction": None}
        )
    if direction is not None and direction not in {d.value for d in Direction}:
        raise ValidationError("Invalid direction.", details={"direction": direction})

    now = _now()
    with transaction.atomic():
        junction = lock_junction(junction_id)
        if expected_version is not None and expected_version != junction.version:
            command = OperatorCommand.objects.create(
                junction=junction,
                command_type=command_type,
                direction=direction,
                operator_name=operator_name,
                note=note,
                status=OperatorCommandStatus.REJECTED,
                rejection_reason="Optimistic version conflict.",
                expected_version=expected_version,
                processed_at=now,
            )
            record(
                junction,
                AuditEventType.COMMAND_REJECTED,
                direction=direction,
                actor=actor,
                operator_command=command,
                metadata={
                    "code": "VERSION_CONFLICT",
                    "expected_version": expected_version,
                    "actual_version": junction.version,
                },
            )
            return CommandResult(
                command,
                http_status=409,
                message=(
                    f"Version conflict: expected {expected_version}, "
                    f"junction is at {junction.version}."
                ),
            )

        command = OperatorCommand.objects.create(
            junction=junction,
            command_type=command_type,
            direction=direction,
            operator_name=operator_name,
            note=note,
            status=OperatorCommandStatus.PENDING,
            expected_version=expected_version,
        )
        record(
            junction,
            AuditEventType.COMMAND_RECEIVED,
            direction=direction,
            actor=actor,
            operator_command=command,
            metadata={"command_type": command_type, "note": note},
        )

        if command_type == OperatorCommandType.MANUAL_GREEN_REQUEST:
            return _manual_green_request(command, junction, actor=actor, now=now)
        if command_type == OperatorCommandType.RETURN_TO_AUTOMATIC:
            return _return_to_automatic(command, junction, actor=actor, now=now)
        return _emergency_request(command, junction, actor=actor, now=now)


def _manual_green_request(command, junction, *, actor, now):
    direction = command.direction
    config = (
        JunctionDirection.objects.select_for_update()
        .filter(junction=junction, direction=direction)
        .first()
    )
    if config is None or not config.enabled:
        return _reject(
            command,
            junction,
            f"Direction {direction} is not enabled on this junction.",
            "DIRECTION_DISABLED",
            actor=actor,
        )
    if junction.mode in (JunctionMode.FAIL_SAFE, JunctionMode.DEGRADED):
        return _reject(
            command,
            junction,
            "Junction is degraded/fail-safe. Recover with RETURN_TO_AUTOMATIC first.",
            "RECOVERY_REQUIRED",
            actor=actor,
        )
    if junction.mode == JunctionMode.EMERGENCY:
        return _reject(
            command,
            junction,
            "Emergency mode is active; manual green cannot override an emergency.",
            "EMERGENCY_ACTIVE",
            actor=actor,
        )
    if junction.controller_status == ControllerStatus.OFFLINE:
        return _reject(
            command,
            junction,
            "Controller is OFFLINE; manual green cannot be executed.",
            "CONTROLLER_OFFLINE",
            actor=actor,
        )

    target_axis = str(AXIS_OF[Direction(direction)])
    expires = now + timedelta(seconds=junction.manual_override_seconds)
    active = _active_transition(junction)

    if active is not None:
        if active.origin == TransitionOrigin.EMERGENCY:
            return _reject(
                command,
                junction,
                "Emergency preemption transition is in progress.",
                "EMERGENCY_ACTIVE",
                actor=actor,
            )
        if active.target_axis == target_axis:
            command.status = OperatorCommandStatus.ACCEPTED
            command.expires_at = expires
            command.processed_at = now
            command.save(update_fields=["status", "expires_at", "processed_at"])
            _set_mode(
                junction,
                JunctionMode.MANUAL,
                actor=actor,
                reason="Manual request matches in-flight transition.",
            )
            _touch_junction(junction, manual_expires_at=expires)
            record(
                junction,
                AuditEventType.COMMAND_RECEIVED,
                direction=direction,
                actor=actor,
                operator_command=command,
                metadata={"queued": False, "matches_active_transition": True},
            )
            return CommandResult(
                command,
                http_status=202,
                message="Manual green accepted; transition already targets this axis.",
            )
        _supersede_queued(junction, keep=command, actor=actor, reason="Newer manual command.")
        command.status = OperatorCommandStatus.QUEUED
        command.expires_at = expires
        command.processed_at = now
        command.save(update_fields=["status", "expires_at", "processed_at"])
        _set_mode(
            junction,
            JunctionMode.MANUAL,
            actor=actor,
            reason="Manual request queued behind active transition.",
        )
        _touch_junction(
            junction,
            manual_expires_at=max(
                filter(None, [junction.manual_expires_at, expires])
            ),
        )
        record(
            junction,
            AuditEventType.COMMAND_RECEIVED,
            direction=direction,
            actor=actor,
            operator_command=command,
            metadata={"queued": True, "active_transition": active.pk},
        )
        return CommandResult(
            command,
            http_status=202,
            message="Manual green queued; it will be applied after the active safe transition.",
        )

    desired = _desired_states(junction)
    actual = _actual_states(junction)
    if is_axis_green(desired, target_axis) and is_axis_green(actual, target_axis):
        command.status = OperatorCommandStatus.COMPLETED
        command.processed_at = now
        command.expires_at = expires
        command.save(update_fields=["status", "processed_at", "expires_at"])
        _set_mode(
            junction,
            JunctionMode.MANUAL,
            actor=actor,
            reason="Manual request for already-green axis.",
        )
        _touch_junction(junction, manual_expires_at=expires)
        return CommandResult(
            command, http_status=200, message="Axis is already confirmed GREEN; manual mode set."
        )

    try:
        transition = create_transition_locked(
            junction,
            target_axis=target_axis,
            origin=TransitionOrigin.MANUAL,
            target_direction=direction,
            operator_command=command,
            reason=f"Manual green request by {command.operator_name}.",
            actor=actor,
        )
    except (ConflictError, CommandRejectedError) as exc:
        return _reject(command, junction, str(exc), exc.code, actor=actor)

    command.status = (
        OperatorCommandStatus.ACCEPTED
        if transition is not None
        else OperatorCommandStatus.COMPLETED
    )
    command.expires_at = expires
    command.processed_at = now
    command.save(update_fields=["status", "expires_at", "processed_at"])
    _set_mode(
        junction,
        JunctionMode.MANUAL,
        actor=actor,
        reason="Operator manual override accepted.",
    )
    _touch_junction(junction, manual_expires_at=expires)
    record(
        junction,
        AuditEventType.COMMAND_RECEIVED,
        direction=direction,
        actor=actor,
        operator_command=command,
        metadata={
            "queued": False,
            "transition_id": transition.pk if transition else None,
        },
    )
    return CommandResult(
        command,
        http_status=202,
        message="Manual clearance sequence accepted; awaiting controller acknowledgements.",
    )


def _return_to_automatic(command, junction, *, actor, now):
    if junction.mode == JunctionMode.EMERGENCY:
        return _reject(
            command,
            junction,
            "Emergency mode is active; it clears when the emergency vehicle clears.",
            "EMERGENCY_ACTIVE",
            actor=actor,
        )
    if junction.mode in (JunctionMode.DEGRADED, JunctionMode.FAIL_SAFE):
        if junction.controller_status != ControllerStatus.ONLINE:
            return _reject(
                command,
                junction,
                "Controller must be ONLINE (ACK/heartbeat) before automatic recovery.",
                "CONTROLLER_NOT_ONLINE",
                actor=actor,
            )
        _supersede_queued(junction, actor=actor, reason="Return to automatic.")
        _set_mode(
            junction,
            JunctionMode.AUTOMATIC,
            actor=actor,
            reason="Operator recovered junction from degraded/fail-safe mode.",
        )
        _touch_junction(junction, degraded_reason="", manual_expires_at=None)
        command.status = OperatorCommandStatus.COMPLETED
        command.processed_at = now
        command.save(update_fields=["status", "processed_at"])
        record(
            junction,
            AuditEventType.RECOVERY,
            actor=actor,
            new_state={"mode": JunctionMode.AUTOMATIC},
            operator_command=command,
            metadata={"recovered_from": "DEGRADED_OR_FAIL_SAFE"},
        )
        return CommandResult(command, http_status=200, message="Automatic mode restored.")

    _supersede_queued(junction, actor=actor, reason="Return to automatic.")
    _set_mode(
        junction,
        JunctionMode.AUTOMATIC,
        actor=actor,
        reason="Operator returned junction to automatic.",
    )
    _touch_junction(junction, manual_expires_at=None)
    command.status = OperatorCommandStatus.COMPLETED
    command.processed_at = now
    command.save(update_fields=["status", "processed_at"])
    record(
        junction,
        AuditEventType.COMMAND_RECEIVED,
        actor=actor,
        operator_command=command,
        metadata={"returned_to": JunctionMode.AUTOMATIC},
    )
    return CommandResult(
        command,
        http_status=200,
        message=(
            "Automatic mode restored. Any in-flight clearance finishes safely; "
            "queued manual commands were cancelled."
        ),
    )


def _emergency_request(command, junction, *, actor, now):
    if junction.mode in (JunctionMode.FAIL_SAFE, JunctionMode.DEGRADED):
        return _reject(
            command,
            junction,
            "Junction is degraded/fail-safe; emergency green cannot be issued.",
            "RECOVERY_REQUIRED",
            actor=actor,
        )
    if junction.controller_status == ControllerStatus.OFFLINE:
        return _reject(
            command,
            junction,
            "Controller is OFFLINE; emergency green cannot be issued.",
            "CONTROLLER_OFFLINE",
            actor=actor,
        )
    if not command.direction:
        return _reject(
            command,
            junction,
            "Emergency request requires a direction.",
            "DIRECTION_REQUIRED",
            actor=actor,
        )
    target_axis = str(AXIS_OF[Direction(command.direction)])
    previous_mode = junction.mode
    active = _active_transition(junction)
    if active is not None and active.target_axis != target_axis:
        _cancel_transition(
            junction,
            active,
            status=TransitionStatus.CANCELLED,
            reason=f"Emergency preemption toward {target_axis}.",
            actor=actor,
        )
    if active is not None and active.target_axis == target_axis:
        command.status = OperatorCommandStatus.ACCEPTED
        command.processed_at = now
        command.save(update_fields=["status", "processed_at"])
        _set_mode(
            junction,
            JunctionMode.EMERGENCY,
            actor=actor,
            reason="Emergency request already being served.",
        )
        _touch_junction(
            junction,
            mode_before_emergency=(
                previous_mode
                if previous_mode != JunctionMode.EMERGENCY
                else junction.mode_before_emergency
            ),
        )
        return CommandResult(
            command, http_status=202, message="Emergency already being served."
        )

    try:
        transition = create_transition_locked(
            junction,
            target_axis=target_axis,
            origin=TransitionOrigin.EMERGENCY,
            target_direction=command.direction,
            operator_command=command,
            reason=f"Emergency request by {command.operator_name}.",
            actor=actor,
        )
    except (ConflictError, CommandRejectedError) as exc:
        return _reject(command, junction, str(exc), exc.code, actor=actor)

    command.status = OperatorCommandStatus.ACCEPTED
    command.processed_at = now
    command.save(update_fields=["status", "processed_at"])
    _set_mode(
        junction,
        JunctionMode.EMERGENCY,
        actor=actor,
        reason="Emergency override accepted.",
        metadata={"previous_mode": previous_mode},
    )
    _touch_junction(
        junction,
        mode_before_emergency=(
            previous_mode
            if previous_mode != JunctionMode.EMERGENCY
            else junction.mode_before_emergency
        ),
    )
    return CommandResult(
        command,
        http_status=202,
        message="Emergency clearance accepted; safety clearance sequence still applies.",
    )


# ---------------------------------------------------------------------------
# Worker-facing transitions (manual expiry, timeouts, queued commands)
# ---------------------------------------------------------------------------

def expire_manual_override(junction, *, now=None, actor: str = "worker") -> bool:
    now = now or _now()
    if junction.mode != JunctionMode.MANUAL:
        return False
    if junction.manual_expires_at is None or junction.manual_expires_at > now:
        return False

    for command in OperatorCommand.objects.select_for_update().filter(
        junction=junction,
        status__in=[OperatorCommandStatus.QUEUED, OperatorCommandStatus.PENDING],
        command_type=OperatorCommandType.MANUAL_GREEN_REQUEST,
    ):
        command.status = OperatorCommandStatus.EXPIRED
        command.rejection_reason = "Manual override expired."
        command.processed_at = now
        command.save(update_fields=["status", "rejection_reason", "processed_at"])
    _set_mode(
        junction,
        JunctionMode.AUTOMATIC,
        actor=actor,
        reason="Manual override expired.",
    )
    _touch_junction(junction, manual_expires_at=None)
    record(
        junction,
        AuditEventType.MANUAL_EXPIRED,
        actor=actor,
        previous_state={"mode": JunctionMode.MANUAL},
        new_state={"mode": JunctionMode.AUTOMATIC},
        metadata={"expired_at": now.isoformat()},
    )
    return True


def apply_next_queued_manual(junction, *, actor: str = "worker") -> Transition | None:
    if junction.mode != JunctionMode.MANUAL:
        return None
    if _active_transition(junction) is not None:
        return None
    if junction.controller_status == ControllerStatus.OFFLINE:
        return None
    now = _now()
    command = (
        OperatorCommand.objects.select_for_update()
        .filter(
            junction=junction,
            status=OperatorCommandStatus.QUEUED,
            command_type=OperatorCommandType.MANUAL_GREEN_REQUEST,
        )
        .order_by("requested_at", "id")
        .first()
    )
    if command is None:
        return None
    if command.expires_at is not None and command.expires_at <= now:
        command.status = OperatorCommandStatus.EXPIRED
        command.rejection_reason = "Manual override expired while queued."
        command.processed_at = now
        command.save(update_fields=["status", "rejection_reason", "processed_at"])
        return None
    try:
        transition = create_transition_locked(
            junction,
            target_axis=str(AXIS_OF[Direction(command.direction)]),
            origin=TransitionOrigin.MANUAL,
            target_direction=command.direction,
            operator_command=command,
            reason="Queued manual command now applied.",
            actor=actor,
        )
    except (ConflictError, CommandRejectedError):
        return None
    command.status = OperatorCommandStatus.ACCEPTED
    command.processed_at = now
    command.save(update_fields=["status", "processed_at"])
    return transition


def timeout_command_locked(
    junction, command, *, now=None, actor: str = "worker"
) -> bool:
    """Mark an expired controller command TIMEOUT and degrade safely."""
    now = now or _now()
    if command.status not in (
        ControllerCommandStatus.PENDING,
        ControllerCommandStatus.SENT,
        ControllerCommandStatus.DELAYED,
    ):
        return False
    if command.expires_at is None or command.expires_at > now:
        return False

    command.status = ControllerCommandStatus.TIMEOUT
    command.detail = "Controller ACK timeout."
    command.save(update_fields=["status", "detail"])
    _touch_junction(junction, controller_status=ControllerStatus.UNKNOWN)
    record(
        junction,
        AuditEventType.CONTROLLER_TIMEOUT,
        actor=actor,
        previous_state={"controller_command_status": "OUTSTANDING"},
        new_state={"controller_command_status": command.status},
        transition=command.transition,
        controller_command=command,
        metadata={"expires_at": command.expires_at.isoformat()},
    )
    if command.command_type == ControllerCommand.Type.FAIL_SAFE_ALL_RED:
        # Do not recursively spawn fail-safe commands.
        if junction.mode != JunctionMode.FAIL_SAFE:
            _set_mode(
                junction,
                JunctionMode.FAIL_SAFE,
                actor=actor,
                reason="Fail-safe all-red command timed out.",
            )
        return True

    if command.transition is not None:
        _cancel_transition(
            junction,
            command.transition,
            status=TransitionStatus.FAILED,
            reason="Controller command timeout.",
            actor=actor,
        )
    engage_fail_safe_locked(
        junction,
        reason="Controller command timeout.",
        controller_offline=True,
        actor=actor,
    )
    return True
