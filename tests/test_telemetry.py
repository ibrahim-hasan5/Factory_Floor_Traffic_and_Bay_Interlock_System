from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.telemetry.models import TelemetryEvent, VehiclePresence, VehicleSequence
from apps.telemetry.services import ingest_event
from tests.helpers import event_payload, ingest, make_junction, queue_count


class TelemetryIngestionTests(TestCase):
    def setUp(self):
        self.junction = make_junction("TEL")
        self.client = APIClient()
        self.url = "/api/telemetry/events"

    def post(self, payload):
        return self.client.post(self.url, payload, format="json")

    def test_malformed_payload_rejected_without_persistence(self):
        response = self.post({"event_id": "x"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["error"]["code"], "VALIDATION_ERROR")
        self.assertEqual(TelemetryEvent.objects.count(), 0)

    def test_unknown_vehicle_type_rejected(self):
        payload = event_payload(self.junction, vehicle_type="ROBOT")
        response = self.post(payload)
        self.assertEqual(response.status_code, 400)

    def test_duplicate_event_id_is_idempotent(self):
        payload = event_payload(self.junction, event_id="same-id", vehicle_id="V1")
        first = self.post(payload)
        second = self.post(payload)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.data["meta"]["duplicate"])
        self.assertFalse(second.data["meta"]["applied"])
        self.assertEqual(TelemetryEvent.objects.count(), 1)
        self.assertEqual(VehiclePresence.objects.filter(is_active=True).count(), 1)

    def test_duplicate_does_not_increment_queue(self):
        payload = event_payload(self.junction, event_id="dup-queue", vehicle_id="V2")
        ingest_event(payload)
        ingest_event(payload)
        ingest_event(payload)
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)

    def test_out_of_order_sequence_rejected_and_persisted(self):
        ingest(self.junction, event_id="seq-5", vehicle_id="V3", sequence_no=5)
        result = ingest(self.junction, event_id="seq-4", vehicle_id="V3", sequence_no=4)
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.event.status, "STALE_SEQUENCE")
        self.assertFalse(result.event.applied)
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)
        self.assertEqual(
            VehicleSequence.objects.get(vehicle_id="V3").last_sequence_no, 5
        )

    def test_clear_without_arrival_never_goes_negative(self):
        result = ingest(
            self.junction,
            event_id="clear-orphan",
            vehicle_id="V4",
            sequence_no=1,
            event_type="VEHICLE_CLEARED",
        )
        self.assertEqual(result.event.status, "NO_MATCHING_VEHICLE")
        self.assertEqual(queue_count(self.junction), 0)
        self.assertFalse(result.event.applied)

    def test_duplicate_arrival_with_new_event_id_does_not_double_count(self):
        ingest(self.junction, event_id="arr-1", vehicle_id="V5", sequence_no=1)
        result = ingest(self.junction, event_id="arr-2", vehicle_id="V5", sequence_no=2)
        self.assertEqual(result.event.status, "VEHICLE_ALREADY_PRESENT")
        self.assertFalse(result.event.applied)
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)

    def test_direction_mismatch_on_clear_is_rejected(self):
        ingest(self.junction, event_id="arr-d", vehicle_id="V6", sequence_no=1)
        result = ingest(
            self.junction,
            event_id="clear-d",
            vehicle_id="V6",
            sequence_no=2,
            direction="SOUTH",
            event_type="VEHICLE_CLEARED",
        )
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.event.status, "DIRECTION_MISMATCH")
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)

    def test_valid_clear_removes_presence(self):
        ingest(self.junction, event_id="arr-c", vehicle_id="V7", sequence_no=1)
        result = ingest(
            self.junction,
            event_id="clear-c",
            vehicle_id="V7",
            sequence_no=2,
            event_type="VEHICLE_CLEARED",
        )
        self.assertTrue(result.event.applied)
        self.assertEqual(queue_count(self.junction), 0)
        self.assertEqual(
            VehiclePresence.objects.get(vehicle_id="V7").is_active, False
        )

    def test_inactive_junction_rejects_events(self):
        self.junction.is_active = False
        self.junction.save(update_fields=["is_active"])
        response = self.post(event_payload(self.junction, event_id="inactive"))
        self.assertEqual(response.status_code, 409)

    def test_disabled_direction_rejected(self):
        self.junction.direction_configs.filter(direction="WEST").update(enabled=False)
        response = self.post(
            event_payload(self.junction, event_id="west", direction="WEST")
        )
        self.assertEqual(response.status_code, 400)

    def test_device_timestamp_persisted(self):
        ts = timezone.now() - timedelta(minutes=2)
        result = ingest(
            self.junction,
            event_id="ts-1",
            vehicle_id="V8",
            sequence_no=1,
            timestamp=ts,
        )
        self.assertEqual(result.event.device_timestamp, ts)
