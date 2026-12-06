"""Idempotent, serialized telemetry ingestion.

Everything in this module runs inside a database transaction guarded by the
per-junction lock. Queue counts are never stored as mutable counters, so the
worst failure mode of a duplicate/misordered message is an ignored event, not
a negative or inflated-but-unrecoverable counter.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit.services import record
from apps.common.exceptions import ConflictError, ValidationError
from apps.common.locking import lock_junction
from apps.junctions.constants import (
    AuditEventType,
    TelemetryEventType,
    TelemetryStatus,
    VehicleType,
)
from apps.junctions.models import JunctionDirection
from apps.telemetry.models import TelemetryEvent, VehiclePresence, VehicleSequence


@dataclass
class IngestResult:
    event: TelemetryEvent
    duplicate: bool = False

    @property
    def http_status(self) -> int:
        if self.duplicate:
            return 200
        mapping = {
            TelemetryStatus.APPLIED: 201,
            TelemetryStatus.DUPLICATE: 200,
            TelemetryStatus.STALE_SEQUENCE: 409,
            TelemetryStatus.DIRECTION_MISMATCH: 409,
            TelemetryStatus.NO_MATCHING_VEHICLE: 200,
            TelemetryStatus.VEHICLE_ALREADY_PRESENT: 200,
        }
        return mapping.get(self.event.status, 200)


def _queue_counts(junction) -> dict[str, int]:
    result = {}
    for presence in VehiclePresence.objects.filter(junction=junction, is_active=True):
        result[presence.direction] = result.get(presence.direction, 0) + 1
    return result


def _advance_sequence(junction, vehicle_id: str, sequence_no: int, event_type: str):
    VehicleSequence.objects.update_or_create(
        junction=junction,
        vehicle_id=vehicle_id,
        defaults={"last_sequence_no": sequence_no, "last_event_type": event_type},
    )


def ingest_event(data: dict, *, actor: str = "telemetry") -> IngestResult:
    event_id = str(data["event_id"])
    junction_id = int(data["junction_id"])

    existing = TelemetryEvent.objects.filter(event_id=event_id).first()
    if existing is not None:
        return IngestResult(existing, duplicate=True)

    try:
        with transaction.atomic():
            junction = lock_junction(junction_id)
            if not junction.is_active:
                raise ConflictError(
                    f"Junction {junction.code} is inactive and cannot accept telemetry."
                )

            # Re-check while holding the per-junction lock in case an earlier
            # concurrent request committed between the optimistic check above
            # and acquiring the lock.
            existing = TelemetryEvent.objects.filter(event_id=event_id).first()
            if existing is not None:
                return IngestResult(existing, duplicate=True)

            direction_config = (
                JunctionDirection.objects.select_for_update()
                .filter(junction=junction, direction=data["direction"])
                .first()
            )
            if direction_config is None or not direction_config.enabled:
                raise ValidationError(
                    f"Direction {data['direction']} is not enabled on junction {junction.code}.",
                    details={"direction": data["direction"]},
                )

            event = TelemetryEvent.objects.create(
                event_id=event_id,
                junction=junction,
                vehicle_id=data["vehicle_id"],
                vehicle_type=data["vehicle_type"],
                sequence_no=data["sequence_no"],
                event_type=data["event_type"],
                direction=data["direction"],
                device_timestamp=data["timestamp"],
                received_at=timezone.now(),
                status=TelemetryStatus.APPLIED,
                applied=False,
                payload={k: str(v) for k, v in data.items()},
            )

            sequence = (
                VehicleSequence.objects.select_for_update()
                .filter(junction=junction, vehicle_id=data["vehicle_id"])
                .first()
            )
            if sequence is not None and data["sequence_no"] <= sequence.last_sequence_no:
                event.status = TelemetryStatus.STALE_SEQUENCE
                event.detail = (
                    f"sequence_no {data['sequence_no']} <= last accepted "
                    f"{sequence.last_sequence_no}"
                )
                event.save(update_fields=["status", "detail"])
                record(
                    junction,
                    AuditEventType.TELEMETRY_REJECTED,
                    direction=data["direction"],
                    actor=actor,
                    previous_state={"queue": _queue_counts(junction)},
                    new_state={"queue": _queue_counts(junction)},
                    metadata={
                        "event_id": event_id,
                        "vehicle_id": data["vehicle_id"],
                        "reason": TelemetryStatus.STALE_SEQUENCE,
                        "sequence_no": data["sequence_no"],
                        "last_sequence_no": sequence.last_sequence_no,
                    },
                )
                return IngestResult(event)

            presence = (
                VehiclePresence.objects.select_for_update()
                .filter(
                    junction=junction,
                    vehicle_id=data["vehicle_id"],
                    is_active=True,
                )
                .first()
            )
            before = _queue_counts(junction)
            applied = False

            if data["event_type"] == TelemetryEventType.VEHICLE_ARRIVED:
                if presence is not None:
                    event.status = TelemetryStatus.VEHICLE_ALREADY_PRESENT
                    event.detail = "Vehicle already has an active presence."
                else:
                    VehiclePresence.objects.create(
                        junction=junction,
                        direction=data["direction"],
                        vehicle_id=data["vehicle_id"],
                        vehicle_type=data["vehicle_type"],
                        sequence_no=data["sequence_no"],
                        arrived_at=timezone.now(),
                        arrival_event=event,
                    )
                    applied = True
            else:  # VEHICLE_CLEARED
                if presence is None:
                    event.status = TelemetryStatus.NO_MATCHING_VEHICLE
                    event.detail = "No active vehicle to clear; queue left unchanged."
                elif presence.direction != data["direction"]:
                    event.status = TelemetryStatus.DIRECTION_MISMATCH
                    event.detail = (
                        f"Vehicle is queued on {presence.direction}, "
                        f"clear event says {data['direction']}."
                    )
                else:
                    presence.is_active = False
                    presence.cleared_at = timezone.now()
                    presence.clear_event = event
                    presence.save(update_fields=["is_active", "cleared_at", "clear_event"])
                    applied = True

            if event.status != TelemetryStatus.DIRECTION_MISMATCH:
                # A well-formed clear/arrival that found no matching state is
                # still a consumed sequence number. This prevents replay of the
                # same stale message forever.
                _advance_sequence(
                    junction, data["vehicle_id"], data["sequence_no"], data["event_type"]
                )

            event.applied = applied
            event.save(update_fields=["status", "detail", "applied"])

            after = _queue_counts(junction)
            record(
                junction,
                AuditEventType.TELEMETRY_ACCEPTED if applied else AuditEventType.TELEMETRY_REJECTED,
                direction=data["direction"],
                actor=actor,
                previous_state={"queue": before},
                new_state={"queue": after},
                metadata={
                    "event_id": event_id,
                    "status": event.status,
                    "vehicle_id": data["vehicle_id"],
                    "vehicle_type": data["vehicle_type"],
                    "sequence_no": data["sequence_no"],
                    "event_type": data["event_type"],
                    "emergency": data["vehicle_type"] == VehicleType.EMERGENCY,
                },
            )
            if applied:
                record(
                    junction,
                    AuditEventType.QUEUE_CHANGED,
                    direction=data["direction"],
                    actor=actor,
                    previous_state={"queue": before},
                    new_state={"queue": after},
                    metadata={"event_id": event_id},
                )
            return IngestResult(event)
    except IntegrityError:
        # event_id is globally unique. A concurrent insert for another
        # junction can only reach this path; treat it as an idempotent retry.
        existing = TelemetryEvent.objects.filter(event_id=event_id).first()
        if existing is not None:
            return IngestResult(existing, duplicate=True)
        raise


def queue_age_stats(junction) -> dict:
    now = timezone.now()
    rows = VehiclePresence.objects.filter(junction=junction, is_active=True)
    stats = {}
    for presence in rows:
        entry = stats.setdefault(
            presence.direction, {"count": 0, "oldest_wait_seconds": 0}
        )
        entry["count"] += 1
        entry["oldest_wait_seconds"] = max(
            entry["oldest_wait_seconds"],
            max(0, int((now - presence.arrived_at).total_seconds())),
        )
    return stats
