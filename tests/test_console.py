from django.test import TestCase
from django.urls import reverse

from apps.junctions.templatetags.traffic_ui import state_brief
from tests.helpers import make_junction


class ConsoleViewTests(TestCase):
    def test_dashboard_without_junctions_shows_setup_state(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No junction is available")
        self.assertContains(response, "seed_demo")

    def test_dashboard_and_partial_show_live_read_model(self):
        junction = make_junction("UI-1")
        response = self.client.get("/", {"junction": junction.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "LIVE INTERSECTION")
        self.assertContains(response, junction.code)
        self.assertContains(response, "Desired ≠ actual")

        partial = self.client.get(
            "/console/partials/dashboard/", {"junction": junction.pk}
        )
        self.assertEqual(partial.status_code, 200)
        self.assertContains(partial, "status-strip")
        self.assertContains(partial, "APPROACH DEMAND")
        self.assertNotContains(partial, "controller_command_status")
        self.assertContains(partial, "No transition in progress")

    def test_dashboard_unknown_junction_is_404(self):
        response = self.client.get("/", {"junction": 999999})
        self.assertEqual(response.status_code, 404)

    def test_audit_page_and_partial_filters(self):
        junction = make_junction("UI-2", online=False)
        page = self.client.get("/audit/", {"junction": junction.pk})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "APPEND-ONLY EVENT LOG")
        self.assertEqual(len(page.context["rows"]), 1)
        self.assertEqual(page.context["rows"][0]["event_type"], "JUNCTION_CREATED")

        filtered = self.client.get(
            "/audit/",
            {"junction": junction.pk, "event_type": "TELEMETRY_ACCEPTED"},
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.context["rows"], [])
        self.assertContains(filtered, "No audit rows match these filters")

        partial = self.client.get(
            "/console/partials/audit/",
            {"junction": junction.pk, "event_type": "JUNCTION_CREATED"},
        )
        self.assertEqual(partial.status_code, 200)
        self.assertContains(partial, "Junction Created")
        self.assertNotContains(partial, "No audit rows match these filters")

    def test_audit_rejects_unknown_filter_values_but_renders(self):
        junction = make_junction("UI-3", online=False)
        response = self.client.get(
            "/audit/",
            {
                "junction": junction.pk,
                "event_type": "NOT_A_REAL_EVENT",
                "direction": "SIDEWAYS",
                "mode": "TURBO",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["filters"]["event_type"], "")
        self.assertEqual(response.context["filters"]["direction"], "")
        self.assertEqual(response.context["filters"]["mode"], "")
        self.assertEqual(len(response.context["rows"]), 1)

    def test_junctions_page_contains_form_and_inventory(self):
        junction = make_junction("UI-4")
        response = self.client.get("/junctions/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create a junction")
        self.assertContains(response, 'id="create-junction-form"')
        self.assertContains(response, junction.code)
        self.assertContains(response, "POST /api/junctions")

    def test_console_urls_are_named(self):
        self.assertEqual(reverse("console-dashboard"), "/")
        self.assertEqual(reverse("console-audit"), "/audit/")
        self.assertEqual(reverse("console-junctions"), "/junctions/")


class StateBriefFilterTests(TestCase):
    def test_empty_snapshot(self):
        self.assertEqual(state_brief({}), "—")
        self.assertEqual(state_brief(None), "—")

    def test_signal_snapshot(self):
        text = state_brief(
            {
                "desired": {"NORTH": "RED", "SOUTH": "RED", "EAST": "YELLOW", "WEST": "YELLOW"},
                "actual": {"NORTH": "RED", "SOUTH": "RED", "EAST": "GREEN", "WEST": "GREEN"},
            }
        )
        self.assertIn("D:N:R S:R E:Y W:Y", text)
        self.assertIn("A:N:R S:R E:G W:G", text)

    def test_transition_and_controller_snapshots_never_dump_json(self):
        transition = state_brief(
            {"phase": "CLEAR_YELLOW", "status": "WAITING_ACK", "target_axis": "NS"}
        )
        self.assertEqual(
            transition, "phase=CLEAR_YELLOW / status=WAITING_ACK / target=NS"
        )
        controller = state_brief(
            {
                "controller_command_status": "SENT",
                "signals": {"NORTH": "RED", "SOUTH": "RED", "EAST": "RED", "WEST": "RED"},
            }
        )
        self.assertIn("S:N:R S:R E:R W:R", controller)
        self.assertIn("cmd=SENT", controller)
        self.assertNotIn("{", controller)
