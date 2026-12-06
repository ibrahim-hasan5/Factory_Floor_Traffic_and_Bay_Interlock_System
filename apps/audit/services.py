from __future__ import annotations

from apps.audit.models import AuditEvent
from apps.junctions.constants import AuditEventType


def record(
    junction,
    event_type: AuditEventType | str,
    *,
    direction: str | None = None,
    mode: str | None = None,
    previous_state: dict | None = None,
    new_state: dict | None = None,
    operator_command=None,
    transition=None,
    controller_command=None,
    actor: str = "system",
    metadata: dict | None = None,
) -> AuditEvent:
    """Append one audit row. Callers pass state snapshots explicitly so the
    history records what the system believed at that moment, not what it looks
    like later."""
    return AuditEvent.objects.create(
        junction=junction,
        event_type=str(event_type),
        direction=direction,
        mode=mode if mode is not None else junction.mode,
        previous_state=previous_state or {},
        new_state=new_state or {},
        operator_command_id=getattr(operator_command, "pk", None),
        transition_id=getattr(transition, "pk", None),
        controller_command_uid=getattr(controller_command, "command_uid", None),
        actor=actor,
        metadata=metadata or {},
    )
