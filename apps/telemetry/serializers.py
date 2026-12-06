from rest_framework import serializers

from apps.junctions.constants import (
    Direction,
    TelemetryEventType,
    VehicleType,
)
from apps.telemetry.models import TelemetryEvent


class TelemetryIngestSerializer(serializers.Serializer):
    event_id = serializers.CharField(max_length=120, allow_blank=False, trim_whitespace=True)
    vehicle_id = serializers.CharField(max_length=80, allow_blank=False, trim_whitespace=True)
    vehicle_type = serializers.ChoiceField(choices=[v.value for v in VehicleType])
    sequence_no = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    timestamp = serializers.DateTimeField()
    junction_id = serializers.IntegerField(min_value=1)
    direction = serializers.ChoiceField(choices=[d.value for d in Direction])
    event_type = serializers.ChoiceField(choices=[e.value for e in TelemetryEventType])

    def validate_event_id(self, value):
        if not value.strip():
            raise serializers.ValidationError("event_id must not be blank.")
        return value.strip()

    def validate_vehicle_id(self, value):
        if not value.strip():
            raise serializers.ValidationError("vehicle_id must not be blank.")
        return value.strip()


class TelemetryEventSerializer(serializers.ModelSerializer):
    junction_code = serializers.CharField(source="junction.code", read_only=True)

    class Meta:
        model = TelemetryEvent
        fields = [
            "id",
            "event_id",
            "junction_id",
            "junction_code",
            "vehicle_id",
            "vehicle_type",
            "sequence_no",
            "event_type",
            "direction",
            "device_timestamp",
            "received_at",
            "status",
            "applied",
            "detail",
        ]
