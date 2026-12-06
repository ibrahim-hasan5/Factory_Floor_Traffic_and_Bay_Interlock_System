from rest_framework.views import APIView

from apps.common.responses import ok
from apps.telemetry.serializers import TelemetryEventSerializer, TelemetryIngestSerializer
from apps.telemetry.services import ingest_event


class TelemetryEventIngestView(APIView):
    """POST /api/telemetry/events

    Accepts an intent-like telemetry fact and returns the persisted processing
    outcome. A duplicate event_id is idempotent (200). A stale sequence is a
    conflict (409). Queue mutations are transactional and never negative.
    """

    def post(self, request):
        serializer = TelemetryIngestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = ingest_event(serializer.validated_data)
        return ok(
            TelemetryEventSerializer(result.event).data,
            meta={
                "duplicate": result.duplicate,
                "applied": bool(result.event.applied and not result.duplicate),
                "idempotent": result.duplicate,
            },
            http_status=result.http_status,
        )
