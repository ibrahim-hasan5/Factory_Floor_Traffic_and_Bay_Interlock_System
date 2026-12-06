from rest_framework import serializers

from apps.junctions.constants import (
    AuditEventType,
    ControllerStatus,
    Direction,
    JunctionMode,
    OperatorCommandType,
)
from apps.junctions.models import Junction
from apps.traffic.models import ControllerCommand, OperatorCommand, Transition


class JunctionTimingSerializer(serializers.Serializer):
    yellow_seconds = serializers.IntegerField(min_value=1, max_value=30, required=False)
    all_red_seconds = serializers.IntegerField(min_value=1, max_value=30, required=False)
    min_green_seconds = serializers.IntegerField(min_value=1, max_value=120, required=False)
    max_green_seconds = serializers.IntegerField(min_value=5, max_value=600, required=False)
    manual_override_seconds = serializers.IntegerField(
        min_value=10, max_value=3600, required=False
    )
    command_timeout_seconds = serializers.IntegerField(
        min_value=3, max_value=120, required=False
    )


class JunctionCreateSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=20)
    name = serializers.CharField(max_length=120)
    location = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    enabled_directions = serializers.ListField(
        child=serializers.ChoiceField(choices=[d.value for d in Direction]),
        required=False,
        allow_empty=False,
    )
    timings = JunctionTimingSerializer(required=False)


class JunctionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Junction
        fields = [
            "id",
            "code",
            "name",
            "location",
            "is_active",
            "mode",
            "controller_status",
            "controller_id",
            "active_axis",
            "version",
            "created_at",
            "updated_at",
        ]


class OperatorCommandCreateSerializer(serializers.Serializer):
    command_type = serializers.ChoiceField(choices=[c.value for c in OperatorCommandType])
    direction = serializers.ChoiceField(
        choices=[d.value for d in Direction], required=False, allow_null=True
    )
    operator_name = serializers.CharField(max_length=80, required=False, default="operator")
    note = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    expected_version = serializers.IntegerField(min_value=0, required=False, allow_null=True)

    def validate(self, attrs):
        if (
            attrs["command_type"] != OperatorCommandType.RETURN_TO_AUTOMATIC
            and not attrs.get("direction")
        ):
            raise serializers.ValidationError(
                {"direction": "direction is required for this command type."}
            )
        return attrs


class OperatorCommandSerializer(serializers.ModelSerializer):
    junction_code = serializers.CharField(source="junction.code", read_only=True)

    class Meta:
        model = OperatorCommand
        fields = [
            "id",
            "junction_id",
            "junction_code",
            "command_type",
            "direction",
            "operator_name",
            "note",
            "status",
            "rejection_reason",
            "expected_version",
            "requested_at",
            "processed_at",
            "expires_at",
        ]


class ControllerCommandSerializer(serializers.ModelSerializer):
    transition_uid = serializers.UUIDField(
        source="transition.transition_uid", read_only=True, allow_null=True
    )

    class Meta:
        model = ControllerCommand
        fields = [
            "id",
            "command_uid",
            "junction_id",
            "transition_id",
            "transition_uid",
            "command_type",
            "desired_payload",
            "status",
            "controller_id",
            "attempts",
            "created_at",
            "sent_at",
            "ack_at",
            "expires_at",
            "delayed_until",
            "response_payload",
            "detail",
        ]


class ControllerAckSerializer(serializers.Serializer):
    command_uid = serializers.UUIDField()
    outcome = serializers.ChoiceField(choices=["ACK", "NACK", "OFFLINE", "DELAYED"])
    actual_signals = serializers.DictField(
        child=serializers.ChoiceField(choices=["RED", "YELLOW", "GREEN"]),
        required=False,
        allow_null=True,
    )
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    delay_seconds = serializers.IntegerField(min_value=1, max_value=300, required=False, default=3)
    controller_id = serializers.CharField(
        max_length=80, required=False, allow_blank=True, default="PLC-SIM-1"
    )

    def validate_actual_signals(self, value):
        if value is None:
            return value
        missing = {d.value for d in Direction} - set(value.keys())
        if missing:
            raise serializers.ValidationError(
                {"missing_directions": sorted(missing)}
            )
        unknown = set(value.keys()) - {d.value for d in Direction}
        if unknown:
            raise serializers.ValidationError(
                {"unknown_directions": sorted(unknown)}
            )
        return value


class ControllerHeartbeatSerializer(serializers.Serializer):
    junction_id = serializers.IntegerField(min_value=1)
    controller_id = serializers.CharField(max_length=80, required=False, default="PLC-SIM-1")
    status = serializers.ChoiceField(choices=[ControllerStatus.ONLINE, ControllerStatus.OFFLINE])
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")


class HistoryFilterSerializer(serializers.Serializer):
    event_type = serializers.ChoiceField(
        choices=[e.value for e in AuditEventType], required=False
    )
    direction = serializers.ChoiceField(choices=[d.value for d in Direction], required=False)
    mode = serializers.ChoiceField(choices=[m.value for m in JunctionMode], required=False)
    since = serializers.DateTimeField(required=False)
    limit = serializers.IntegerField(min_value=1, max_value=500, required=False, default=100)
    offset = serializers.IntegerField(min_value=0, required=False, default=0)


class TransitionSerializer(serializers.ModelSerializer):
    junction_code = serializers.CharField(source="junction.code", read_only=True)

    class Meta:
        model = Transition
        fields = [
            "id",
            "transition_uid",
            "junction_id",
            "junction_code",
            "target_axis",
            "target_direction",
            "origin",
            "status",
            "phase",
            "phase_due_at",
            "created_at",
            "completed_at",
            "reason",
            "version",
        ]
