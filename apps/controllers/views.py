from rest_framework.views import APIView

from apps.common.locking import get_junction
from apps.common.responses import ok
from apps.controllers.services import record_controller_heartbeat
from apps.junctions.serializers import (
    ControllerAckSerializer,
    ControllerCommandSerializer,
    ControllerHeartbeatSerializer,
)
from apps.traffic.models import ControllerCommand
from apps.traffic.services import handle_controller_ack


class ControllerAckView(APIView):
    """POST /api/controller/ack

    Simulates the PLC reporting ACK / NACK / OFFLINE / DELAYED. This endpoint
    intentionally never writes an actual signal unless a valid ACK payload is
    supplied (or the simulator is explicitly asked to apply the command).
    """

    def post(self, request):
        serializer = ControllerAckSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        result = handle_controller_ack(
            data["command_uid"],
            data["outcome"],
            actual_signals=data.get("actual_signals"),
            reason=data.get("reason", ""),
            delay_seconds=data.get("delay_seconds", 3),
            controller_id=data.get("controller_id", ""),
        )
        return ok(
            ControllerCommandSerializer(result.command).data,
            meta={
                "already_processed": result.already_processed,
                "safety_violation": result.safety_violation,
                "message": result.message,
                "junction": get_junction(result.command.junction_id).code,
            },
        )


class ControllerHeartbeatView(APIView):
    """POST /api/controller/heartbeat

    Updates availability only. It is the recovery path from OFFLINE, but it
    does not fabricate actual signal states or clear degraded mode.
    """

    def post(self, request):
        serializer = ControllerHeartbeatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        junction = record_controller_heartbeat(
            data["junction_id"],
            status=data["status"],
            controller_id=data.get("controller_id", "PLC-SIM-1"),
            reason=data.get("reason", ""),
        )
        return ok(
            {
                "junction_id": junction.pk,
                "junction_code": junction.code,
                "controller_status": junction.controller_status,
                "mode": junction.mode,
                "version": junction.version,
            }
        )


class ControllerCommandListView(APIView):
    """GET /api/controller/commands?junction_id=&status=&limit="""

    def get(self, request):
        junction_id = request.query_params.get("junction_id")
        queryset = ControllerCommand.objects.select_related("junction", "transition").order_by(
            "-created_at", "-id"
        )
        if junction_id:
            queryset = queryset.filter(junction_id=junction_id)
        status_filter = request.query_params.get("status")
        if status_filter:
            if status_filter.upper() == "OUTSTANDING":
                queryset = queryset.filter(status__in=["PENDING", "SENT", "DELAYED"])
            else:
                queryset = queryset.filter(status=status_filter.upper())
        limit = min(max(int(request.query_params.get("limit", 50)), 1), 200)
        return ok(ControllerCommandSerializer(queryset[:limit], many=True).data)
