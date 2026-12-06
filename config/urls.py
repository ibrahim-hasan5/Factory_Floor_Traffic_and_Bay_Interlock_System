"""Root URL configuration."""

from django.contrib import admin
from django.urls import include, path

from apps.common.views import HealthView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("apps.junctions.urls")),
    path("api/", include("apps.telemetry.urls")),
    path("api/", include("apps.controllers.urls")),
    path("api/", include("apps.audit.urls")),
    path("api/health", HealthView.as_view(), name="health"),
    path("", include("apps.junctions.console_urls")),
]
