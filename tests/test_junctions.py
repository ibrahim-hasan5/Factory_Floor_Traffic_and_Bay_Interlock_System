from django.test import TestCase
from rest_framework.test import APIClient

from apps.junctions.models import Junction
from apps.junctions.selectors import junction_overview_list, junction_snapshot
from tests.helpers import make_junction


class DynamicJunctionTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_create_junction_via_api_with_custom_configuration(self):
        response = self.client.post(
            "/api/junctions",
            {
                "code": "B",
                "name": "Dispatch Bay East",
                "location": "Plant 2",
                "enabled_directions": ["NORTH", "SOUTH", "EAST", "WEST"],
                "timings": {
                    "yellow_seconds": 3,
                    "all_red_seconds": 1,
                    "min_green_seconds": 4,
                    "max_green_seconds": 20,
                    "manual_override_seconds": 60,
                    "command_timeout_seconds": 10,
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        junction = Junction.objects.get(code="B")
        self.assertEqual(junction.name, "Dispatch Bay East")
        self.assertEqual(junction.yellow_seconds, 3)
        self.assertEqual(junction.signals.count(), 4)
        self.assertEqual(junction.direction_configs.count(), 4)
        self.assertEqual(set(junction.signals.values_list("actual_state", flat=True)), {"RED"})

    def test_multiple_junctions_have_independent_state(self):
        first = make_junction("A")
        second = make_junction("B")
        self.assertNotEqual(first.pk, second.pk)
        snapshot_a = junction_snapshot(first)
        snapshot_b = junction_snapshot(second)
        self.assertEqual(snapshot_a["junction"]["code"], "A")
        self.assertEqual(snapshot_b["junction"]["code"], "B")
        overview = junction_overview_list()
        self.assertEqual({row["code"] for row in overview}, {"A", "B"})

    def test_duplicate_code_conflict(self):
        make_junction("A")
        response = self.client.post(
            "/api/junctions", {"code": "a", "name": "Duplicate"}, format="json"
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "CONFLICT")

    def test_invalid_timing_rejected(self):
        response = self.client.post(
            "/api/junctions",
            {
                "code": "C",
                "name": "Bad timings",
                "timings": {"yellow_seconds": 0, "all_red_seconds": 2},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Junction.objects.filter(code="C").exists())

    def test_min_green_must_be_less_than_max_green(self):
        response = self.client.post(
            "/api/junctions",
            {
                "code": "D",
                "name": "Bad ratios",
                "timings": {"min_green_seconds": 30, "max_green_seconds": 20},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_invalid_code_rejected(self):
        response = self.client.post(
            "/api/junctions", {"code": "!!!", "name": "Invalid"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_disabled_direction_not_schedulable(self):
        junction = make_junction("E")
        junction.direction_configs.filter(direction="WEST").update(enabled=False)
        snapshot = junction_snapshot(junction)
        west = next(d for d in snapshot["directions"] if d["direction"] == "WEST")
        self.assertFalse(west["enabled"])

    def test_junction_snapshot_contains_required_operator_fields(self):
        junction = make_junction("F")
        snapshot = junction_snapshot(junction)
        self.assertIn("mode", snapshot["junction"])
        self.assertIn("controller_status", snapshot["junction"])
        self.assertIn("transition", snapshot)
        self.assertIn("worker", snapshot)
        self.assertEqual(len(snapshot["directions"]), 4)
        for direction in snapshot["directions"]:
            self.assertIn("desired", direction)
            self.assertIn("actual", direction)
            self.assertIn("queue_count", direction)
