from django.urls import path

from apps.telemetry.views import TelemetryEventIngestView

urlpatterns = [
    path("telemetry/events", TelemetryEventIngestView.as_view(), name="telemetry-events"),
]
