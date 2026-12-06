from django.db import connection
from rest_framework.views import APIView

from apps.common.responses import ok
from apps.junctions.selectors import worker_status


class HealthView(APIView):
    """GET /api/health - liveness plus whether the transition worker is alive."""

    def get(self, request):
        database_ok = True
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except Exception:  # pragma: no cover - environment failure
            database_ok = False
        return ok(
            {
                "status": "ok" if database_ok else "degraded",
                "database": database_ok,
                "worker": worker_status(),
            }
        )
