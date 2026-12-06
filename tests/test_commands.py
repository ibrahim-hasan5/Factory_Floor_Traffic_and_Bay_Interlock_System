import io
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.junctions.models import Junction
from apps.traffic.models import OperatorCommand, Transition, WorkerHeartbeat
from apps.traffic.services import submit_operator_command
from tests.helpers import (
    drive_transition_to_green,
    ingest,
    make_active_green,
    make_junction,
    signal_map,
    tick,
)


class OperatorCommandTests(TestCase):
    def setUp(self):
        self.junction = make_junction("CMD")
        self.client = APIClient()

    def command(self, command_type, direction=None, **kwargs):
        return submit_operator_command(
            self.junction.pk,
            command_type=command_type,
            direction=direction,
            operator_name=kwargs.pop("operator_name", "op-1"),
            **kwargs,
        )

    def test_manual_green_creates_transition_and_manual_mode(self):
        result = self.command("MANUAL_GREEN_REQUEST", "NORTH")
        self.assertEqual(result.http_status, 202)
        self.assertEqual(result.command.status, "ACCEPTED")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "MANUAL")
        self.assertIsNotNone(self.junction.manual_expires_at)
        transition = Transition.objects.get(junction=self.junction)
        self.assertEqual(transition.origin, "MANUAL")
        self.assertEqual(transition.target_axis, "NS")

    def test_conflicting_manual_command_is_queued_and_newer_supersedes(self):
        first = self.command("MANUAL_GREEN_REQUEST", "NORTH")
        self.assertEqual(first.command.status, "ACCEPTED")
        second = self.command("MANUAL_GREEN_REQUEST", "EAST")
        self.assertEqual(second.http_status, 202)
        self.assertEqual(second.command.status, "QUEUED")
        third = self.command("MANUAL_GREEN_REQUEST", "WEST")
        self.assertEqual(third.command.status, "QUEUED")
        second.command.refresh_from_db()
        self.assertEqual(second.command.status, "SUPERSEDED")
        self.assertEqual(
            OperatorCommand.objects.filter(
                junction=self.junction, status="QUEUED"
            ).count(),
            1,
        )

    def test_queued_manual_applies_after_transition_completes(self):
        self.command("MANUAL_GREEN_REQUEST", "NORTH")
        queued = self.command("MANUAL_GREEN_REQUEST", "EAST")
        drive_transition_to_green(self.junction)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.active_axis, "NS")
        tick()
        queued.command.refresh_from_db()
        self.assertEqual(queued.command.status, "ACCEPTED")
        latest = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertEqual(latest.target_axis, "EW")

    def test_manual_expiry_returns_to_automatic(self):
        self.command("MANUAL_GREEN_REQUEST", "NORTH")
        drive_transition_to_green(self.junction)
        Junction.objects.filter(pk=self.junction.pk).update(
            manual_expires_at=timezone.now() - timedelta(seconds=1)
        )
        tick()
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "AUTOMATIC")
        self.assertIsNone(self.junction.manual_expires_at)

    def test_return_to_automatic_supersedes_queued_commands(self):
        self.command("MANUAL_GREEN_REQUEST", "NORTH")
        queued = self.command("MANUAL_GREEN_REQUEST", "EAST")
        result = self.command("RETURN_TO_AUTOMATIC")
        self.assertEqual(result.http_status, 200)
        queued.command.refresh_from_db()
        self.assertEqual(queued.command.status, "SUPERSEDED")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "AUTOMATIC")

    def test_manual_request_for_green_axis_completes_without_transition(self):
        make_active_green(self.junction, "NORTH")
        before = Transition.objects.count()
        result = self.command("MANUAL_GREEN_REQUEST", "NORTH")
        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.command.status, "COMPLETED")
        self.assertEqual(Transition.objects.count(), before)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "MANUAL")

    def test_emergency_command_creates_emergency_transition(self):
        result = self.command("EMERGENCY_REQUEST", "EAST")
        self.assertEqual(result.http_status, 202)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "EMERGENCY")
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertEqual(transition.origin, "EMERGENCY")
        self.assertEqual(transition.target_axis, "EW")

    def test_emergency_during_manual_restores_manual_mode_after_clear(self):
        self.command("MANUAL_GREEN_REQUEST", "NORTH")
        drive_transition_to_green(self.junction)
        manual_expiry = Junction.objects.get(pk=self.junction.pk).manual_expires_at
        ingest(
            self.junction,
            event_id="em-manual",
            vehicle_id="EM-M",
            vehicle_type="EMERGENCY",
            sequence_no=1,
            direction="EAST",
        )
        tick()  # preempt
        tick()  # dispatch yellow
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "EMERGENCY")
        self.assertEqual(self.junction.mode_before_emergency, "MANUAL")
        self.assertEqual(self.junction.manual_expires_at, manual_expiry)
        drive_transition_to_green(self.junction)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "EMERGENCY")
        ingest(
            self.junction,
            event_id="em-manual-clear",
            vehicle_id="EM-M",
            vehicle_type="EMERGENCY",
            sequence_no=2,
            direction="EAST",
            event_type="VEHICLE_CLEARED",
        )
        tick()
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "MANUAL")

    def test_emergency_command_rejected_in_fail_safe(self):
        Junction.objects.filter(pk=self.junction.pk).update(mode="FAIL_SAFE")
        result = self.command("EMERGENCY_REQUEST", "EAST")
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.command.rejection_reason.find("fail-safe") >= 0, True)

    def test_manual_rejected_while_emergency_mode(self):
        Junction.objects.filter(pk=self.junction.pk).update(mode="EMERGENCY")
        result = self.command("MANUAL_GREEN_REQUEST", "NORTH")
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.command.status, "REJECTED")

    def test_manual_rejected_when_controller_offline(self):
        Junction.objects.filter(pk=self.junction.pk).update(controller_status="OFFLINE")
        result = self.command("MANUAL_GREEN_REQUEST", "NORTH")
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.command.rejection_reason[:10], "Controller")

    def test_version_conflict_rejected(self):
        result = submit_operator_command(
            self.junction.pk,
            command_type="MANUAL_GREEN_REQUEST",
            direction="NORTH",
            expected_version=999,
        )
        self.assertEqual(result.http_status, 409)
        self.assertEqual(result.command.status, "REJECTED")
        self.assertIn("Version conflict", result.message)

    def test_invalid_direction_rejected(self):
        from apps.common.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            submit_operator_command(
                self.junction.pk,
                command_type="MANUAL_GREEN_REQUEST",
                direction="UP",
            )

    def test_command_api_rejection_uses_error_envelope(self):
        Junction.objects.filter(pk=self.junction.pk).update(controller_status="OFFLINE")
        response = self.client.post(
            f"/api/junctions/{self.junction.pk}/commands",
            {"command_type": "MANUAL_GREEN_REQUEST", "direction": "NORTH"},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"]["code"], "COMMAND_REJECTED")
        self.assertIn("command", response.data["error"]["details"])

    def test_manual_expiry_while_transition_in_flight_does_not_reverse_clearance(self):
        self.command("MANUAL_GREEN_REQUEST", "NORTH")
        tick()  # dispatch yellow
        Junction.objects.filter(pk=self.junction.pk).update(
            manual_expires_at=timezone.now() - timedelta(seconds=1)
        )
        tick()
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "AUTOMATIC")
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertIn(transition.status, ["WAITING_ACK", "IN_PROGRESS"])


class WorkerCommandTests(TransactionTestCase):
    """Regression coverage for the management command itself.

    The command previously read a non-existent ``verbose`` option, so every
    loop iteration raised KeyError, was swallowed by the safety backoff, and
    the worker never actually advanced a deadline.
    """

    def test_worker_once_runs_and_records_heartbeat(self):
        stdout = io.StringIO()
        call_command(
            "run_traffic_worker",
            once=True,
            verbosity=0,
            stdout=stdout,
        )
        heartbeat = WorkerHeartbeat.objects.get()
        self.assertGreaterEqual(heartbeat.last_seen_at, timezone.now() - timedelta(seconds=5))
        self.assertIn("Traffic worker", stdout.getvalue())

    def test_worker_once_prints_tick_at_high_verbosity(self):
        stdout = io.StringIO()
        call_command(
            "run_traffic_worker",
            once=True,
            verbosity=2,
            stdout=stdout,
        )
        self.assertIn("tick actions=", stdout.getvalue())
        self.assertIn("Traffic worker stopped.", stdout.getvalue())
