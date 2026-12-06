from django.conf import settings
from django.http import Http404
from django.shortcuts import render

from apps.audit.models import AuditEvent
from apps.junctions.constants import (
    AuditEventType,
    Direction,
    JunctionMode,
    VehicleType,
)
from apps.junctions.models import Junction
from apps.junctions.selectors import (
    audit_summary,
    history_queryset,
    junction_overview_list,
    junction_snapshot,
)


def _junctions():
    return list(Junction.objects.order_by("code"))


def _selected_junction(request):
    junctions = _junctions()
    selected_id = request.GET.get("junction")
    if selected_id:
        try:
            selected_id = int(selected_id)
        except (TypeError, ValueError) as exc:
            raise Http404("Invalid junction id") from exc
        match = next((j for j in junctions if j.pk == selected_id), None)
        if match is None:
            raise Http404("Junction not found")
        return match, junctions
    return (junctions[0] if junctions else None), junctions


def _audit_filters(request):
    raw = {
        "event_type": request.GET.get("event_type", ""),
        "direction": request.GET.get("direction", ""),
        "mode": request.GET.get("mode", ""),
    }
    valid_event_types = {e.value for e in AuditEventType}
    valid_directions = {d.value for d in Direction}
    valid_modes = {m.value for m in JunctionMode}
    return {
        "event_type": raw["event_type"] if raw["event_type"] in valid_event_types else "",
        "direction": raw["direction"] if raw["direction"] in valid_directions else "",
        "mode": raw["mode"] if raw["mode"] in valid_modes else "",
    }


def _snapshot_or_404(junction):
    if junction is None:
        raise Http404("Junction not found")
    return junction_snapshot(junction)


def dashboard(request):
    junction, junctions = _selected_junction(request)
    snapshot = _snapshot_or_404(junction) if junction else None
    return render(
        request,
        "console/dashboard.html",
        {
            "junctions": junction_overview_list(),
            "selected_junction": junction,
            "snapshot": snapshot,
            "vehicle_types": [v.value for v in VehicleType],
            "directions": [d.value for d in Direction],
            "audit_event_types": [e.value for e in AuditEventType],
        },
    )


def dashboard_partial(request):
    junction, _ = _selected_junction(request)
    snapshot = _snapshot_or_404(junction) if junction else None
    return render(
        request,
        "console/_dashboard.html",
        {"snapshot": snapshot, "selected_junction": junction},
    )


def audit_page(request):
    junction, junctions = _selected_junction(request)
    filters = _audit_filters(request)
    rows = []
    if junction:
        rows = [
            audit_summary(row)
            for row in history_queryset(
                junction,
                {
                    "event_type": filters["event_type"] or None,
                    "direction": filters["direction"] or None,
                    "mode": filters["mode"] or None,
                },
            )[:200]
        ]
    return render(
        request,
        "console/audit.html",
        {
            "junctions": junction_overview_list(),
            "selected_junction": junction,
            "rows": rows,
            "filters": filters,
            "audit_event_types": [e.value for e in AuditEventType],
            "directions": [d.value for d in Direction],
            "modes": [m.value for m in JunctionMode],
        },
    )


def audit_partial(request):
    junction, _ = _selected_junction(request)
    filters = _audit_filters(request)
    rows = []
    if junction:
        rows = [
            audit_summary(row)
            for row in history_queryset(
                junction,
                {
                    "event_type": filters["event_type"] or None,
                    "direction": filters["direction"] or None,
                    "mode": filters["mode"] or None,
                },
            )[:200]
        ]
    return render(
        request,
        "console/_audit_table.html",
        {"rows": rows, "selected_junction": junction, "filters": filters},
    )


def junctions_page(request):
    return render(
        request,
        "console/junctions.html",
        {
            "junctions": junction_overview_list(),
            "selected_junction": None,
            "directions": [d.value for d in Direction],
            "timing_defaults": settings.TRAFFIC_DEFAULTS,
        },
    )
