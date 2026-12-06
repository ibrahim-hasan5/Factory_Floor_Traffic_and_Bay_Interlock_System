from rest_framework.views import APIView

from apps.common.locking import get_junction
from apps.common.responses import ok
from apps.junctions.selectors import audit_summary, history_queryset
from apps.junctions.serializers import HistoryFilterSerializer


class JunctionHistoryAPIView(APIView):
    """GET /api/junctions/{id}/history (alias module boundary for filtering)."""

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
        return ok(
            [audit_summary(row) for row in queryset[offset : offset + limit]],
            meta={"total": total, "limit": limit, "offset": offset},
        )
