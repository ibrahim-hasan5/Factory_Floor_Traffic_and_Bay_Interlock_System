from rest_framework import status as http_status
from rest_framework.views import APIView

from apps.audit.models import AuditEvent
from apps.common.exceptions import ValidationError
from apps.common.locking import get_junction
from apps.common.responses import error_body, ok
from apps.junctions.models import Junction
from apps.junctions.selectors import (
    history_queryset,
    junction_overview_list,
    junction_snapshot,
    transition_summary,
)
from apps.junctions.serializers import (
    HistoryFilterSerializer,
    JunctionCreateSerializer,
    JunctionSerializer,
    OperatorCommandCreateSerializer,
    OperatorCommandSerializer,
    TransitionSerializer,
)
from apps.junctions.services import create_junction
from apps.traffic.models import OperatorCommand, Transition
from apps.traffic.services import ACTIVE_TRANSITION_STATUSES, submit_operator_command


class JunctionListCreateView(APIView):
    """GET /api/junctions, POST /api/junctions"""

    def get(self, request):
        return ok(junction_overview_list())

    def post(self, request):
        serializer = JunctionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        junction = create_junction(
            code=data["code"],
            name=data["name"],
            location=data.get("location", ""),
            timings={
                key: value
                for key, value in (data.get("timings") or {}).items()
                if value is not None
            },
            enabled_directions=[
                str(d) for d in data.get("enabled_directions", [])
            ]
            or None,
            actor=request.data.get("actor", "operator"),
        )
        return ok(
            junction_snapshot(junction),
            http_status=http_status.HTTP_201_CREATED,
        )


class JunctionDetailView(APIView):
    """GET /api/junctions/{id}"""

    def get(self, request, pk: int):
        junction = get_junction(pk)
        return ok(junction_snapshot(junction))


class JunctionCommandView(APIView):
    """POST /api/junctions/{id}/commands, GET .../commands"""

    def get(self, request, pk: int):
        junction = get_junction(pk)
        queryset = OperatorCommand.objects.filter(junction=junction).order_by(
            "-requested_at", "-id"
        )
        status_filter = request.query_params.get("status")
        if status_filter:
            queryset = queryset.filter(status=str(status_filter).upper())
        limit = min(max(int(request.query_params.get("limit", 50)), 1), 200)
        return ok(OperatorCommandSerializer(queryset[:limit], many=True).data)

    def post(self, request, pk: int):
        serializer = OperatorCommandCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        result = submit_operator_command(
            pk,
            command_type=data["command_type"],
            direction=data.get("direction"),
            operator_name=data.get("operator_name", "operator"),
            note=data.get("note", ""),
            expected_version=data.get("expected_version"),
        )
        junction = get_junction(pk)
        command_data = OperatorCommandSerializer(result.command).data
        transition = (
            Transition.objects.filter(operator_command=result.command)
            .order_by("-created_at", "-id")
            .first()
        )
        meta = {
            "message": result.message,
            "transition": transition_summary(transition),
            "snapshot_version": junction.version,
        }
        if result.http_status >= 400:
            body = error_body(
                "COMMAND_REJECTED",
                result.message or "Command rejected.",
                {"command": command_data, "command_id": result.command.pk},
            )
            body["meta"] = meta
            return ok_response(body, result.http_status)
        return ok(command_data, meta=meta, http_status=result.http_status)


def ok_response(body: dict, status_code: int):
    from rest_framework.response import Response

    return Response(body, status=status_code)


class JunctionHistoryView(APIView):
    """GET /api/junctions/{id}/history?event_type=&direction=&mode=&limit=&offset="""

    def get(self, request, pk: int):
        junction = get_junction(pk)
        filters = HistoryFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        data = filters.validated_data
        queryset = history_queryset(
            junction,
            {
                "event_type": data.get("event_type"),
                "direction": data.get("direction"),
                "mode": data.get("mode"),
                "since": data.get("since"),
            },
        )
        total = queryset.count()
        limit = data.get("limit", 100)
        offset = data.get("offset", 0)
        rows = queryset[offset : offset + limit]
        from apps.junctions.selectors import audit_summary

        return ok(
            [audit_summary(row) for row in rows],
            meta={
                "junction_id": junction.pk,
                "total": total,
                "limit": limit,
                "offset": offset,
                "filters": {
                    key: str(value)
                    for key, value in {
                        "event_type": data.get("event_type"),
                        "direction": data.get("direction"),
                        "mode": data.get("mode"),
                    }.items()
                    if value
                },
            },
        )


class JunctionTransitionView(APIView):
    """GET /api/junctions/{id}/transitions?active=true"""

    def get(self, request, pk: int):
        junction = get_junction(pk)
        queryset = Transition.objects.filter(junction=junction).order_by(
            "-created_at", "-id"
        )
        if request.query_params.get("active") == "true":
            queryset = queryset.filter(status__in=list(ACTIVE_TRANSITION_STATUSES))
        limit = min(max(int(request.query_params.get("limit", 50)), 1), 200)
        return ok(TransitionSerializer(queryset[:limit], many=True).data)
