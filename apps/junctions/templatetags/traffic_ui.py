"""Presentation helpers only. No safety logic lives in templates."""

from __future__ import annotations

import json

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()

_SHORT = {"NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W"}
_STATE_CODE = {"RED": "R", "YELLOW": "Y", "GREEN": "G"}


@register.filter
def state_brief(value) -> str:
    """Compact, human-readable snapshot: 'D:N:R S:R E:G W:G / A:...'.

    Audit payloads contain several shapes; this filter deliberately summarises
    them instead of dumping raw JSON into the activity stream.
    """
    if not isinstance(value, dict) or not value:
        return "—"

    def signal_text(snapshot) -> str:
        if not isinstance(snapshot, dict):
            return ""
        return " ".join(
            f"{_SHORT.get(direction, str(direction)[:1])}:"
            f"{_STATE_CODE.get(str(state), str(state))}"
            for direction, state in snapshot.items()
        )

    parts = []
    desired = signal_text(value.get("desired"))
    actual = signal_text(value.get("actual"))
    signals = signal_text(value.get("signals"))
    if desired:
        parts.append("D:" + desired)
    if actual:
        parts.append("A:" + actual)
    if signals:
        parts.append("S:" + signals)
    for key, label in (
        ("phase", "phase"),
        ("status", "status"),
        ("mode", "mode"),
        ("active_axis", "axis"),
        ("target_axis", "target"),
        ("origin", "origin"),
        ("transition", "transition"),
        ("controller_command_status", "cmd"),
        ("direction", "direction"),
    ):
        item = value.get(key)
        if item not in (None, "", []):
            parts.append(f"{label}={item}")
    if parts:
        return " / ".join(parts)

    queue = value.get("queue")
    if isinstance(queue, dict):
        rendered = " ".join(
            f"{_SHORT.get(direction, str(direction)[:1])}:{count}"
            for direction, count in queue.items()
            if count
        )
        return "Q:" + rendered if rendered else "queue empty"

    scalars = [
        f"{key}={item}"
        for key, item in value.items()
        if item not in (None, "", [], {}) and not isinstance(item, (dict, list))
    ]
    if scalars:
        return " ".join(scalars[:3])
    return f"{len(value)} field(s)"



@register.filter
def short_uid(value) -> str:
    if not value:
        return "—"
    text = str(value)
    return text[:8].upper()


@register.filter
def pretty_enum(value) -> str:
    if not value:
        return "—"
    return str(value).replace("_", " ").title()


@register.filter
def mode_class(value) -> str:
    return {
        "AUTOMATIC": "mode-auto",
        "MANUAL": "mode-manual",
        "EMERGENCY": "mode-emergency",
        "DEGRADED": "mode-degraded",
        "FAIL_SAFE": "mode-failsafe",
    }.get(str(value), "mode-unknown")


@register.filter
def event_class(value) -> str:
    value = str(value)
    if value in {"SAFETY_VIOLATION", "FAIL_SAFE_ENGAGED"}:
        return "evt-critical"
    if value in {
        "CONTROLLER_NACK",
        "CONTROLLER_OFFLINE",
        "CONTROLLER_TIMEOUT",
        "COMMAND_REJECTED",
        "TRANSITION_FAILED",
    }:
        return "evt-danger"
    if value in {"MANUAL_EXPIRED", "TRANSITION_CANCELLED", "TELEMETRY_REJECTED"}:
        return "evt-warn"
    if value in {"TRANSITION_COMPLETED", "CONTROLLER_ACK", "RECOVERY", "JUNCTION_CREATED"}:
        return "evt-ok"
    return "evt-neutral"


@register.filter
def vehicle_label(value) -> str:
    return {
        "EMERGENCY": "Emergency",
        "TRUCK": "Truck",
        "FORKLIFT": "Forklift",
        "EMPLOYEE_VEHICLE": "Employee",
    }.get(str(value), str(value))


@register.filter
def json_compact(value) -> str:
    try:
        return json.dumps(value, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "—"
