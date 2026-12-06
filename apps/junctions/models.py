from django.db import models
from django.utils import timezone

from apps.junctions.constants import (
    AXIS_OF,
    ControllerStatus,
    Direction,
    JunctionMode,
    SignalState,
)


def _choices(enum_cls):
    return [(member.value, member.value) for member in enum_cls]


class Junction(models.Model):
    """A physical intersection. Nothing in the domain engine is tied to a code
    such as "A"; all junction-specific configuration lives in these rows."""

    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=120)
    location = models.CharField(max_length=200, blank=True, default="")
    is_active = models.BooleanField(default=True)

    mode = models.CharField(
        max_length=20, choices=_choices(JunctionMode), default=JunctionMode.AUTOMATIC
    )
    controller_status = models.CharField(
        max_length=20,
        choices=_choices(ControllerStatus),
        default=ControllerStatus.UNKNOWN,
    )
    controller_id = models.CharField(max_length=80, blank=True, default="PLC-SIM-1")

    active_axis = models.CharField(
        max_length=2,
        choices=[("NS", "NS"), ("EW", "EW")],
        null=True,
        blank=True,
    )
    active_since = models.DateTimeField(null=True, blank=True)

    yellow_seconds = models.PositiveSmallIntegerField(default=5)
    all_red_seconds = models.PositiveSmallIntegerField(default=2)
    min_green_seconds = models.PositiveSmallIntegerField(default=8)
    max_green_seconds = models.PositiveSmallIntegerField(default=45)
    manual_override_seconds = models.PositiveSmallIntegerField(default=120)
    command_timeout_seconds = models.PositiveSmallIntegerField(default=15)

    manual_expires_at = models.DateTimeField(null=True, blank=True)
    mode_before_emergency = models.CharField(
        max_length=20, choices=_choices(JunctionMode), null=True, blank=True
    )
    degraded_reason = models.TextField(blank=True, default="")

    # Monotonic optimistic-concurrency token. Every state-changing operation
    # increments it while holding the junction row lock.
    version = models.PositiveBigIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code"]
        indexes = [models.Index(fields=["code", "is_active"])]

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"

    @property
    def is_manually_controlled(self) -> bool:
        return self.mode == JunctionMode.MANUAL

    @property
    def seconds_since_green(self) -> int:
        if not self.active_since:
            return 0
        return max(0, int((timezone.now() - self.active_since).total_seconds()))


class JunctionDirection(models.Model):
    """Per-junction direction configuration (enabled flags, axis mapping)."""

    junction = models.ForeignKey(
        Junction, on_delete=models.CASCADE, related_name="direction_configs"
    )
    direction = models.CharField(max_length=10, choices=_choices(Direction))
    axis = models.CharField(max_length=2, choices=[("NS", "NS"), ("EW", "EW")])
    enabled = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "direction"]
        unique_together = [("junction", "direction")]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(direction__in=["NORTH", "SOUTH"], axis="NS")
                    | models.Q(direction__in=["EAST", "WEST"], axis="EW")
                ),
                name="direction_axis_mapping_valid",
            )
        ]

    def __str__(self) -> str:
        return f"{self.junction.code}:{self.direction}"

    def save(self, *args, **kwargs):
        # The axis mapping is a safety property, not merely display metadata.
        expected = str(AXIS_OF[self.direction])
        if self.axis != expected:
            raise ValueError(
                f"Direction {self.direction} belongs to axis {expected}, not {self.axis}"
            )
        super().save(*args, **kwargs)


class Signal(models.Model):
    """Desired is what the traffic engine wants; actual is what the PLC
    confirmed. They must never be collapsed into a single field."""

    junction = models.ForeignKey(
        Junction, on_delete=models.CASCADE, related_name="signals"
    )
    direction = models.CharField(max_length=10, choices=_choices(Direction))
    desired_state = models.CharField(
        max_length=10, choices=_choices(SignalState), default=SignalState.RED
    )
    actual_state = models.CharField(
        max_length=10, choices=_choices(SignalState), default=SignalState.RED
    )
    desired_updated_at = models.DateTimeField(default=timezone.now)
    actual_updated_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["direction"]
        unique_together = [("junction", "direction")]
        indexes = [models.Index(fields=["junction", "direction"])]

    def __str__(self) -> str:
        return (
            f"{self.junction.code}:{self.direction} "
            f"desired={self.desired_state} actual={self.actual_state}"
        )

    @property
    def is_diverged(self) -> bool:
        return self.desired_state != self.actual_state
