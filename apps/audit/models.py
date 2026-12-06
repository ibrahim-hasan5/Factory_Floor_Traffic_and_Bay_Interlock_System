from django.db import models
from django.utils import timezone

from apps.junctions.constants import (
    AuditEventType,
    Direction,
    JunctionMode,
)


class ImmutableAuditError(Exception):
    """Raised on any attempt to mutate an audit record."""


class AuditQuerySet(models.QuerySet):
    def update(self, **kwargs):  # noqa: D401
        raise ImmutableAuditError("Audit records are append-only and cannot be updated.")

    def delete(self):
        raise ImmutableAuditError("Audit records are append-only and cannot be deleted.")

    def bulk_update(self, objs, fields, **kwargs):
        raise ImmutableAuditError("Audit records are append-only and cannot be updated.")


class AuditEvent(models.Model):
    """Append-only operational history. There is deliberately no update/delete
    API, and the model/queryset enforce immutability as a second line of
    defence so a future view cannot mutate history accidentally."""

    junction = models.ForeignKey(
        "junctions.Junction", on_delete=models.PROTECT, related_name="audit_events"
    )
    event_type = models.CharField(
        max_length=40, choices=[(e.value, e.value) for e in AuditEventType], db_index=True
    )
    direction = models.CharField(
        max_length=10, choices=[(d.value, d.value) for d in Direction],
        null=True,
        blank=True,
    )
    mode = models.CharField(
        max_length=20,
        choices=[(m.value, m.value) for m in JunctionMode],
        blank=True,
        default="",
    )

    previous_state = models.JSONField(default=dict, blank=True)
    new_state = models.JSONField(default=dict, blank=True)

    operator_command_id = models.PositiveBigIntegerField(null=True, blank=True)
    transition_id = models.PositiveBigIntegerField(null=True, blank=True)
    controller_command_uid = models.UUIDField(null=True, blank=True)
    actor = models.CharField(max_length=80, default="system")
    metadata = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    objects = AuditQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["junction", "-created_at"]),
            models.Index(fields=["junction", "event_type", "-created_at"]),
            models.Index(fields=["junction", "direction", "-created_at"]),
            models.Index(fields=["junction", "mode", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.event_type}@{self.junction.code} {self.created_at:%Y-%m-%d %H:%M:%S}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableAuditError(
                "Audit records are append-only; update attempted on "
                f"AuditEvent(pk={self.pk})."
            )
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableAuditError("Audit records are append-only and cannot be deleted.")
