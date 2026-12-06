from django.db import transaction

from apps.audit.services import record
from apps.common.locking import lock_junction
from apps.junctions.constants import AuditEventType, ControllerStatus, JunctionMode


def record_controller_heartbeat(
    junction_id: int,
    *,
    status: str,
    controller_id: str = "PLC-SIM-1",
    reason: str = "",
    actor: str = "controller",
):
    """Update controller availability only.

    A heartbeat never writes signal states. Actual states still require an ACK
    tied to a specific command, and recovering from DEGRADED/FAIL_SAFE still
    requires an explicit RETURN_TO_AUTOMATIC command.
    """
    normalized = str(status).upper()
    if normalized not in (ControllerStatus.ONLINE, ControllerStatus.OFFLINE):
        raise ValueError("status must be ONLINE or OFFLINE")
    with transaction.atomic():
        junction = lock_junction(junction_id)
        previous = junction.controller_status
        junction.controller_status = normalized
        if controller_id:
            junction.controller_id = controller_id
        junction.version += 1
        junction.save(
            update_fields=["controller_status", "controller_id", "version", "updated_at"]
        )
        record(
            junction,
            AuditEventType.CONTROLLER_HEARTBEAT,
            actor=actor,
            previous_state={"controller_status": previous},
            new_state={
                "controller_status": normalized,
                "mode": junction.mode,
            },
            metadata={"controller_id": controller_id, "reason": reason},
        )
    return junction
