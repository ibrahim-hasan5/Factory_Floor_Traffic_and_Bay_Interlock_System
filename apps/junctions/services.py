"""Junction lifecycle services."""

from __future__ import annotations

import re

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.audit.services import record
from apps.common.exceptions import ConflictError, ValidationError
from apps.junctions.constants import (
    AXIS_OF,
    AuditEventType,
    Direction,
    JunctionMode,
    SignalState,
)
from apps.junctions.models import Junction, JunctionDirection, Signal

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9 _-]{0,19}$")
TIMING_BOUNDS = {
    "yellow_seconds": (1, 30),
    "all_red_seconds": (1, 30),
    "min_green_seconds": (1, 120),
    "max_green_seconds": (5, 600),
    "manual_override_seconds": (10, 3600),
    "command_timeout_seconds": (3, 120),
}


def _validate_timings(timings: dict) -> dict:
    cleaned = {}
    for field, value in timings.items():
        if field not in TIMING_BOUNDS:
            raise ValidationError(f"Unknown timing field {field!r}.")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{field} must be an integer.") from exc
        low, high = TIMING_BOUNDS[field]
        if not low <= number <= high:
            raise ValidationError(f"{field} must be between {low} and {high}.")
        cleaned[field] = number
    if (
        "min_green_seconds" in cleaned
        and "max_green_seconds" in cleaned
        and cleaned["min_green_seconds"] >= cleaned["max_green_seconds"]
    ):
        raise ValidationError(
            "min_green_seconds must be less than max_green_seconds.",
            details={
                "min_green_seconds": cleaned["min_green_seconds"],
                "max_green_seconds": cleaned["max_green_seconds"],
            },
        )
    return cleaned


def create_junction(
    *,
    code: str,
    name: str,
    location: str = "",
    timings: dict | None = None,
    enabled_directions: list[str] | None = None,
    actor: str = "operator",
) -> Junction:
    normalised_code = (code or "").strip().upper()
    if not CODE_RE.match(normalised_code):
        raise ValidationError(
            "Junction code must be 1-20 characters (letters, digits, space, _ or -) "
            "and start with a letter or digit.",
            details={"code": code},
        )
    if not (name or "").strip():
        raise ValidationError("Junction name is required.", details={"name": name})

    cleaned_timings = _validate_timings(timings or {})
    enabled = {str(d) for d in (enabled_directions or [d.value for d in Direction])}
    if not enabled:
        raise ValidationError("At least one direction must be enabled.")
    unknown = enabled - {d.value for d in Direction}
    if unknown:
        raise ValidationError(
            "Unknown directions.", details={"directions": sorted(unknown)}
        )

    with transaction.atomic():
        if Junction.objects.select_for_update().filter(code__iexact=normalised_code).exists():
            raise ConflictError(
                f"Junction code {normalised_code} already exists.",
                details={"code": normalised_code},
            )
        try:
            junction = Junction.objects.create(
                code=normalised_code,
                name=name.strip(),
                location=location.strip(),
                mode=JunctionMode.AUTOMATIC,
                **cleaned_timings,
            )
        except IntegrityError as exc:
            raise ConflictError(
                f"Junction code {normalised_code} already exists."
            ) from exc

        for order, direction in enumerate(Direction):
            JunctionDirection.objects.create(
                junction=junction,
                direction=direction.value,
                axis=str(AXIS_OF[direction]),
                enabled=direction.value in enabled,
                sort_order=order,
            )
            Signal.objects.create(
                junction=junction,
                direction=direction.value,
                desired_state=SignalState.RED,
                actual_state=SignalState.RED,
                desired_updated_at=timezone.now(),
                actual_updated_at=timezone.now(),
            )

        record(
            junction,
            AuditEventType.JUNCTION_CREATED,
            actor=actor,
            new_state={
                "code": junction.code,
                "name": junction.name,
                "enabled_directions": sorted(enabled),
                "timings": {
                    "yellow_seconds": junction.yellow_seconds,
                    "all_red_seconds": junction.all_red_seconds,
                    "min_green_seconds": junction.min_green_seconds,
                    "max_green_seconds": junction.max_green_seconds,
                },
            },
            metadata={"mode": junction.mode},
        )
    return junction
