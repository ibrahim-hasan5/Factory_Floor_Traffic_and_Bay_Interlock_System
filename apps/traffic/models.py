import uuid

from django.db import models
from django.utils import timezone

from apps.junctions.constants import (
    ControllerCommandStatus,
    Direction,
    OperatorCommandStatus,
    OperatorCommandType,
    TransitionOrigin,
    TransitionPhase,
    TransitionStatus,
)


def _choices(enum_cls):
    return [(member.value, member.value) for member in enum_cls]


class OperatorCommand(models.Model):
    """An operator intent. It is deliberately not a signal-state write: the
    domain engine decides whether and how to honour it."""

    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.CASCADE, related_name="commands"
    )
    command_type = models.CharField(
        max_length=40, choices=_choices(OperatorCommandType)
    )
    direction = models.CharField(
        max_length=10, choices=_choices(Direction), null=True, blank=True
    )
    operator_name = models.CharField(max_length=80, default="operator")
    note = models.CharField(max_length=255, blank=True, default="")

    status = models.CharField(
        max_length=20,
        choices=_choices(OperatorCommandStatus),
        default=OperatorCommandStatus.PENDING,
    )
    rejection_reason = models.CharField(max_length=255, blank=True, default="")
    expected_version = models.PositiveBigIntegerField(null=True, blank=True)

    requested_at = models.DateTimeField(default=timezone.now, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at", "-id"]
        indexes = [
            models.Index(fields=["junction", "status", "requested_at"]),
            models.Index(fields=["junction", "command_type", "requested_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.command_type}@{self.junction.code} ({self.status})"


class Transition(models.Model):
    """One complete clearance sequence toward a target axis.

    Persisted before any signal is commanded, so a worker crash or restart can
    inspect (and if stale reject) the in-flight operation. `phase_due_at` is
    the DB-backed timer that replaces blocking sleeps.
    """

    transition_uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.CASCADE, related_name="transitions"
    )
    target_axis = models.CharField(max_length=2, choices=[("NS", "NS"), ("EW", "EW")])
    target_direction = models.CharField(
        max_length=10, choices=_choices(Direction), null=True, blank=True
    )
    origin = models.CharField(
        max_length=20, choices=_choices(TransitionOrigin), default=TransitionOrigin.AUTOMATIC
    )
    status = models.CharField(
        max_length=20,
        choices=_choices(TransitionStatus),
        default=TransitionStatus.PENDING,
    )
    phase = models.CharField(
        max_length=20,
        choices=_choices(TransitionPhase),
        default=TransitionPhase.CLEAR_YELLOW,
    )

    operator_command = models.ForeignKey(
        OperatorCommand,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transitions",
    )

    phase_due_at = models.DateTimeField(null=True, blank=True)
    phase_started_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    reason = models.CharField(max_length=255, blank=True, default="")
    detail = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["junction", "status", "created_at"]),
            models.Index(fields=["junction", "phase_due_at"]),
            models.Index(fields=["status", "phase_due_at"]),
        ]
        constraints = [
            # Database-level guarantee, not just an application check: two
            # workers cannot create two concurrent clearance sequences on one
            # junction.
            models.UniqueConstraint(
                fields=["junction"],
                condition=models.Q(
                    status__in=["PENDING", "WAITING_ACK", "IN_PROGRESS"]
                ),
                name="one_active_transition_per_junction",
            )
        ]

    def __str__(self) -> str:
        return (
            f"T{self.pk} {self.junction.code}->{self.target_axis} "
            f"{self.phase}/{self.status}"
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in {
            TransitionStatus.COMPLETED,
            TransitionStatus.CANCELLED,
            TransitionStatus.FAILED,
            TransitionStatus.EXPIRED,
        }


class ControllerCommand(models.Model):
    """A command sent to the (simulated) PLC.

    Desired signals live in this payload until the controller ACKs. Only an ACK
    carrying an actual-signal payload may update Signal.actual_state.
    """

    class Type(models.TextChoices):
        SET_SIGNALS = "SET_SIGNALS", "SET_SIGNALS"
        FAIL_SAFE_ALL_RED = "FAIL_SAFE_ALL_RED", "FAIL_SAFE_ALL_RED"

    command_uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.CASCADE, related_name="controller_commands"
    )
    transition = models.ForeignKey(
        Transition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="controller_commands",
    )
    command_type = models.CharField(
        max_length=30, choices=Type.choices, default=Type.SET_SIGNALS
    )
    desired_payload = models.JSONField(default=dict)
    status = models.CharField(
        max_length=20,
        choices=_choices(ControllerCommandStatus),
        default=ControllerCommandStatus.PENDING,
    )
    controller_id = models.CharField(max_length=80, blank=True, default="PLC-SIM-1")
    attempts = models.PositiveSmallIntegerField(default=0)

    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    ack_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    delayed_until = models.DateTimeField(null=True, blank=True)
    response_payload = models.JSONField(default=dict, blank=True)
    detail = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["junction", "status", "created_at"]),
            models.Index(fields=["status", "expires_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.command_type} {self.command_uid} ({self.status})"

    @property
    def is_outstanding(self) -> bool:
        return self.status in {
            ControllerCommandStatus.PENDING,
            ControllerCommandStatus.SENT,
            ControllerCommandStatus.DELAYED,
        }


class WorkerHeartbeat(models.Model):
    """Lets the console report truthfully whether the background transition
    worker is running, instead of implying transitions happen on their own."""

    worker_id = models.CharField(max_length=80, unique=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    last_tick_ms = models.PositiveIntegerField(default=0)
    processed_actions = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(default=timezone.now)
    recovery_report = models.JSONField(default=dict, blank=True)

    def __str__(self) -> str:
        return f"worker {self.worker_id} @ {self.last_seen_at}"
