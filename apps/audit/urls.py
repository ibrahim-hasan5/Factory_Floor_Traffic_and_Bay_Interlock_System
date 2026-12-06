from django.urls import path

from apps.audit.views import JunctionHistoryAPIView

urlpatterns = [
    path(
        "audit/junctions/<int:pk>/history",
        JunctionHistoryAPIView.as_view(),
        name="audit-history",
    ),
]
