from django.test import TestCase
from rest_framework.test import APIClient

from apps.junctions.models import Junction
from tests.helpers import ingest, make_junction, tick


class APIEnvelopeTests(TestCase):
    def setUp(self):
        self.junction = make_junction("API")
        self.client = APIClient()

    def test_health_endpoint(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"]["status"], "ok")
        self.assertTrue(response.data["data"]["database"])
        self.assertIn("worker", response.data["data"])

    def test_junction_list_and_detail(self):
        response = self.client.get("/api/junctions")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["data"][0]["code"], "API")
        detail = self.client.get(f"/api/junctions/{self.junction.pk}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["data"]["junction"]["id"], self.junction.pk)
        self.assertEqual(len(detail.data["data"]["directions"]), 4)

    def test_junction_detail_404_envelope(self):
        response = self.client.get("/api/junctions/99999")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["error"]["code"], "NOT_FOUND")

    def test_telemetry_api_response_envelope(self):
        response = self.client.post(
            "/api/telemetry/events",
            {
                "event_id": "api-telemetry-1",
                "junction_id": self.junction.pk,
                "vehicle_id": "API-T1",
                "vehicle_type": "TRUCK",
                "sequence_no": 1,
                "timestamp": "2026-01-01T10:00:00Z",
                "direction": "NORTH",
                "event_type": "VEHICLE_ARRIVED",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.data["data"]["applied"])
        self.assertEqual(response.data["data"]["status"], "APPLIED")

    def test_command_api_accepts_manual_request(self):
        response = self.client.post(
            f"/api/junctions/{self.junction.pk}/commands",
            {
                "command_type": "MANUAL_GREEN_REQUEST",
                "direction": "NORTH",
                "operator_name": "api-op",
                "note": "from api test",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["data"]["status"], "ACCEPTED")
        self.assertIn("transition", response.data["meta"])

    def test_command_list(self):
        self.client.post(
            f"/api/junctions/{self.junction.pk}/commands",
            {"command_type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"},
            format="json",
        )
        response = self.client.get(f"/api/junctions/{self.junction.pk}/commands")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["data"])

    def test_transition_list(self):
        ingest(self.junction, event_id="api-tr", vehicle_id="T", sequence_no=1)
        tick()
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/transitions?active=true"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]), 1)

    def test_controller_commands_list_outstanding(self):
        ingest(self.junction, event_id="api-cc", vehicle_id="T2", sequence_no=1)
        tick()
        tick()
        response = self.client.get(
            f"/api/controller/commands?junction_id={self.junction.pk}&status=OUTSTANDING"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]), 1)
        self.assertEqual(response.data["data"][0]["status"], "SENT")

    def test_heartbeat_restores_controller_online(self):
        Junction.objects.filter(pk=self.junction.pk).update(controller_status="OFFLINE")
        response = self.client.post(
            "/api/controller/heartbeat",
            {
                "junction_id": self.junction.pk,
                "status": "ONLINE",
                "controller_id": "PLC-SIM-1",
                "reason": "link restored",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.controller_status, "ONLINE")

    def test_invalid_limit_filter_is_400(self):
        response = self.client.get(
            f"/api/junctions/{self.junction.pk}/history?limit=0"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["error"]["code"], "VALIDATION_ERROR")

    def test_unknown_endpoint_returns_json_404(self):
        response = self.client.get("/api/not-a-real-endpoint")
        self.assertEqual(response.status_code, 404)
