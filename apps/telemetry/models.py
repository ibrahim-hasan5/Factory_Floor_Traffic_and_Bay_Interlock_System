from django.db import models
from django.utils import timezone

from apps.junctions.constants import (
    Direction,
    TelemetryEventType,
    TelemetryStatus,
    VehicleType,
)


def _choices(enum_cls):
    return [(member.value, member.value) for member in enum_cls]


class TelemetryEvent(models.Model):
    """Every received telemetry message is persisted, including messages that
    were rejected as stale. Nothing fails silently.

    The unique event_id is the database-level idempotency guard: two concurrent
    copies of the same event cannot both be applied.
    """

    event_id = models.CharField(max_length=120, unique=True)
    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.PROTECT, related_name="telemetry_events"
    )
    vehicle_id = models.CharField(max_length=80)
    vehicle_type = models.CharField(max_length=30, choices=_choices(VehicleType))
    sequence_no = models.PositiveBigIntegerField()
    event_type = models.CharField(
        max_length=30, choices=_choices(TelemetryEventType)
    )
    direction = models.CharField(max_length=10, choices=_choices(Direction))
    device_timestamp = models.DateTimeField()
    received_at = models.DateTimeField(default=timezone.now, db_index=True)

    status = models.CharField(
        max_length=32, choices=_choices(TelemetryStatus), default=TelemetryStatus.APPLIED
    )
    applied = models.BooleanField(default=False)
    detail = models.CharField(max_length=255, blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-received_at", "-id"]
        indexes = [
            models.Index(fields=["junction", "-received_at"]),
            models.Index(fields=["junction", "direction", "received_at"]),
            models.Index(fields=["vehicle_id", "sequence_no"]),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} {self.event_id} ({self.status})"


class VehiclePresence(models.Model):
    """An active vehicle waiting at an approach. Queue counts are derived from
    this table, never maintained as an independent mutable counter, so a crash
    cannot desynchronise the count. Clearing sets is_active=False."""

    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.CASCADE, related_name="vehicle_presences"
    )
    direction = models.CharField(max_length=10, choices=_choices(Direction))
    vehicle_id = models.CharField(max_length=80)
    vehicle_type = models.CharField(max_length=30, choices=_choices(VehicleType))
    sequence_no = models.PositiveBigIntegerField()
    arrived_at = models.DateTimeField(default=timezone.now, db_index=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    arrival_event = models.ForeignKey(
        TelemetryEvent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="arrivals",
    )
    clear_event = models.ForeignKey(
        TelemetryEvent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="clearances",
    )

    class Meta:
        ordering = ["arrived_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["junction", "vehicle_id"],
                condition=models.Q(is_active=True),
                name="one_active_presence_per_vehicle",
            )
        ]
        indexes = [
            models.Index(fields=["junction", "direction", "is_active"]),
            models.Index(fields=["junction", "vehicle_type", "is_active"]),
        ]

    def __str__(self) -> str:
        state = "active" if self.is_active else "cleared"
        return f"{self.vehicle_id} {self.direction} ({state})"

    @property
    def waiting_seconds(self) -> int:
        end = self.cleared_at or timezone.now()
        return max(0, int((end - self.arrived_at).total_seconds()))


class VehicleSequence(models.Model):
    """Last accepted sequence number per vehicle. Guards against out-of-order
    delivery within one vehicle's stream. Per-vehicle sequences are used
    because independent vehicles have independent streams; comparing sequence
    numbers across vehicles would be meaningless."""

    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.CASCADE, related_name="vehicle_sequences"
    )
    vehicle_id = models.CharField(max_length=80)
    last_sequence_no = models.PositiveBigIntegerField()
    last_event_type = models.CharField(
        max_length=30, choices=_choices(TelemetryEventType)
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("junction", "vehicle_id")]
        indexes = [models.Index(fields=["junction", "vehicle_id"])]

    def __str__(self) -> str:
        return f"{self.vehicle_id}@{self.junction.code} seq={self.last_sequence_no}"
