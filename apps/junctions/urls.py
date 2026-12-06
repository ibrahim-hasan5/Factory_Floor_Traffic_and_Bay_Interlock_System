from django.urls import path

from apps.junctions.views import (
    JunctionCommandView,
    JunctionDetailView,
    JunctionHistoryView,
    JunctionListCreateView,
    JunctionTransitionView,
)

urlpatterns = [
    path("junctions", JunctionListCreateView.as_view(), name="junction-list-create"),
    path("junctions/<int:pk>", JunctionDetailView.as_view(), name="junction-detail"),
    path(
        "junctions/<int:pk>/commands",
        JunctionCommandView.as_view(),
        name="junction-commands",
    ),
    path(
        "junctions/<int:pk>/history",
        JunctionHistoryView.as_view(),
        name="junction-history",
    ),
    path(
        "junctions/<int:pk>/transitions",
        JunctionTransitionView.as_view(),
        name="junction-transitions",
    ),
]
