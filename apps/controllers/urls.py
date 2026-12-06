from django.urls import path

from apps.controllers.views import (
    ControllerAckView,
    ControllerCommandListView,
    ControllerHeartbeatView,
)

urlpatterns = [
    path("controller/ack", ControllerAckView.as_view(), name="controller-ack"),
    path(
        "controller/heartbeat",
        ControllerHeartbeatView.as_view(),
        name="controller-heartbeat",
    ),
    path(
        "controller/commands",
        ControllerCommandListView.as_view(),
        name="controller-commands",
    ),
]
