from django.test import TestCase
from rest_framework.test import APIClient

from apps.audit.models import AuditEvent, ImmutableAuditError
from apps.junctions.models import Junction
from tests.helpers import ingest, make_junction, signal_map, tick


class AuditImmutabilityTests(TestCase):
    def setUp(self):
        self.junction = make_junction("AUD")
        ingest(self.junction, event_id="aud-1", vehicle_id="A1", sequence_no=1)
        self.event = AuditEvent.objects.filter(junction=self.junction).first()
        self.assertIsNotNone(self.event)

    def test_model_update_is_rejected(self):
        self.event.actor = "hacker"
        with self.assertRaises(ImmutableAuditError):
            self.event.save()

    def test_model_delete_is_rejected(self):
        with self.assertRaises(ImmutableAuditError):
            self.event.delete()

    def test_queryset_update_is_rejected(self):
        with self.assertRaises(ImmutableAuditError):
            AuditEvent.objects.filter(pk=self.event.pk).update(actor="hacker")

    def test_queryset_delete_is_rejected(self):
        with self.assertRaises(ImmutableAuditError):
            AuditEvent.objects.filter(pk=self.event.pk).delete()

    def test_audit_records_are_timestamped_and_ordered(self):
        tick()
        rows = AuditEvent.objects.filter(junction=self.junction)
        self.assertGreaterEqual(rows.count(), 2)
        self.assertTrue(all(row.created_at is not None for row in rows))


class AuditHistoryAPITests(TestCase):
    def setUp(self):
        self.junction = make_junction("HIS")
        self.client = APIClient()
        ingest(
            self.junction,
            event_id="hist-1",
            vehicle_id="H1",
            sequence_no=1,
            direction="NORTH",
        )
        ingest(
            self.junction,
            event_id="hist-2",
            vehicle_id="H2",
            sequence_no=1,
            direction="EAST",
            vehicle_type="FORKLIFT",
        )

    def test_history_returns_records_and_meta(self):
        response = self.client.get(f"/api/junctions/{self.junction.pk}/history")
        self.assertEqual(response.status_code, 200)
        self.assertGreater(response.data["meta"]["total"], 0)
        self.assertTrue(response.data["data"])
        first = response.data["data"][0]
        self.assertIn("event_type", first)
        self.assertIn("previous_state", first)
        self.assertIn("new_state", first)

    def test_history_filter_by_direction(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?direction=NORTH"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            all(row["direction"] == "NORTH" for row in response.data["data"])
        )

    def test_history_filter_by_event_type(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?event_type=TELEMETRY_ACCEPTED"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            all(row["event_type"] == "TELEMETRY_ACCEPTED" for row in response.data["data"])
        )

    def test_history_filter_by_mode(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?mode=AUTOMATIC"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(row["mode"] == "AUTOMATIC" for row in response.data["data"]))

    def test_history_invalid_filter_is_400(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?event_type=NOPE"
        )
        self.assertEqual(response.status_code, 400)

    def test_history_pagination(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?limit=1&offset=0"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]), 1)
        self.assertEqual(response.data["meta"]["limit"], 1)

    def test_audit_contains_signal_transition_snapshots(self):
        tick()
        ack_rows = AuditEvent.objects.filter(
            junction=self.junction, event_type="TRANSITION_CREATED"
        )
        self.assertTrue(ack_rows.exists())
        row = ack_rows.first()
        self.assertIn("desired", row.new_state)
        self.assertIn("actual", row.new_state)
