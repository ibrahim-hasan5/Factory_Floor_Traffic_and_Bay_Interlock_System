from django.urls import path

from apps.junctions import console_views

urlpatterns = [
    path("", console_views.dashboard, name="console-dashboard"),
    path(
        "console/partials/dashboard/",
        console_views.dashboard_partial,
        name="console-dashboard-partial",
    ),
    path("audit/", console_views.audit_page, name="console-audit"),
    path(
        "console/partials/audit/",
        console_views.audit_partial,
        name="console-audit-partial",
    ),
    path("junctions/", console_views.junctions_page, name="console-junctions"),
]
