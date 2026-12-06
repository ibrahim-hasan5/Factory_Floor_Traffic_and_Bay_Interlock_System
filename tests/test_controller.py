from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.junctions.models import Junction
from apps.traffic.models import ControllerCommand, Transition
from apps.traffic.services import handle_controller_ack, submit_operator_command
from tests.helpers import (
    ack_latest,
    ingest,
    latest_command,
    make_junction,
    outstanding_command,
    signal_map,
    tick,
)


class ControllerAcknowledgementTests(TestCase):
    def setUp(self):
        self.junction = make_junction("CTL")
        self.client = APIClient()

    def start_yellow_command(self):
        ingest(self.junction, event_id="ctl-arr", vehicle_id="C1", sequence_no=1)
        tick()
        tick()
        command = outstanding_command(self.junction)
        self.assertIsNotNone(command)
        self.assertEqual(command.status, "SENT")
        return command

    def test_ack_updates_actual_and_starts_yellow_dwell(self):
        command = self.start_yellow_command()
        self.assertTrue(command.desired_payload["signals"]["NORTH"] == "YELLOW")
        result = handle_controller_ack(command.command_uid, "ACK")
        self.assertEqual(result.command.status, "ACKED")
        self.assertEqual(
            signal_map(self.junction, "actual"),
            {"NORTH": "YELLOW", "SOUTH": "YELLOW", "EAST": "RED", "WEST": "RED"},
        )
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertEqual(transition.status, "IN_PROGRESS")
        self.assertIsNotNone(transition.phase_due_at)
        self.assertGreater(transition.phase_due_at, timezone.now())

    def test_duplicate_ack_is_idempotent(self):
        command = self.start_yellow_command()
        handle_controller_ack(command.command_uid, "ACK")
        second = handle_controller_ack(command.command_uid, "ACK")
        self.assertTrue(second.already_processed)
        self.assertEqual(second.command.status, "ACKED")

    def test_nack_engages_degraded_and_desires_all_red(self):
        command = self.start_yellow_command()
        handle_controller_ack(command.command_uid, "NACK", reason="PLC fault")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        transition = Transition.objects.get(pk=command.transition_id)
        self.assertEqual(transition.status, "FAILED")
        self.assertFalse(
            Transition.objects.filter(junction=self.junction, status__in=["PENDING", "WAITING_ACK", "IN_PROGRESS"]).exists()
        )
        fail_safe = ControllerCommand.objects.filter(
            junction=self.junction, command_type="FAIL_SAFE_ALL_RED"
        ).latest("id")
        self.assertEqual(fail_safe.status, "SENT")

    def test_offline_marks_controller_offline_and_degrades(self):
        command = self.start_yellow_command()
        handle_controller_ack(command.command_uid, "OFFLINE", reason="cable cut")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.controller_status, "OFFLINE")
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        fail_safe = ControllerCommand.objects.filter(
            junction=self.junction, command_type="FAIL_SAFE_ALL_RED"
        ).latest("id")
        self.assertEqual(fail_safe.status, "OFFLINE")

    def test_timeout_engages_degraded(self):
        command = self.start_yellow_command()
        ControllerCommand.objects.filter(pk=command.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        tick()
        command.refresh_from_db()
        self.assertEqual(command.status, "TIMEOUT")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(self.junction.controller_status, "UNKNOWN")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        transition = Transition.objects.get(pk=command.transition_id)
        self.assertEqual(transition.status, "FAILED")

    def test_delayed_ack_keeps_transition_waiting_then_accepts(self):
        command = self.start_yellow_command()
        result = handle_controller_ack(
            command.command_uid, "DELAYED", delay_seconds=2, reason="busy"
        )
        self.assertEqual(result.command.status, "DELAYED")
        self.assertIsNotNone(result.command.delayed_until)
        self.assertEqual(
            signal_map(self.junction, "actual")["NORTH"], "RED"
        )
        transition = Transition.objects.get(pk=command.transition_id)
        self.assertEqual(transition.status, "WAITING_ACK")
        accepted = handle_controller_ack(command.command_uid, "ACK")
        self.assertEqual(accepted.command.status, "ACKED")
        self.assertEqual(signal_map(self.junction, "actual")["NORTH"], "YELLOW")

    def test_ack_mismatch_degrades(self):
        command = self.start_yellow_command()
        handle_controller_ack(
            command.command_uid,
            "ACK",
            actual_signals={
                "NORTH": "RED",
                "SOUTH": "RED",
                "EAST": "RED",
                "WEST": "RED",
            },
        )
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        self.assertEqual(
            ControllerCommand.objects.get(pk=command.pk).status, "NACKED"
        )

    def test_unsafe_ack_payload_is_not_persisted_and_fails_safe(self):
        command = self.start_yellow_command()
        result = handle_controller_ack(
            command.command_uid,
            "ACK",
            actual_signals={
                "NORTH": "GREEN",
                "SOUTH": "GREEN",
                "EAST": "GREEN",
                "WEST": "GREEN",
            },
        )
        self.assertTrue(result.safety_violation)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "FAIL_SAFE")
        actual = signal_map(self.junction, "actual")
        self.assertEqual(set(actual.values()), {"RED"})
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})

    def test_fail_safe_ack_then_return_to_automatic(self):
        command = self.start_yellow_command()
        handle_controller_ack(command.command_uid, "NACK")
        fail_safe = ControllerCommand.objects.filter(
            junction=self.junction, command_type="FAIL_SAFE_ALL_RED", status="SENT"
        ).latest("id")
        handle_controller_ack(fail_safe.command_uid, "ACK")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(self.junction.controller_status, "ONLINE")
        result = submit_operator_command(
            self.junction.pk, command_type="RETURN_TO_AUTOMATIC"
        )
        self.assertEqual(result.http_status, 200)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "AUTOMATIC")

    def test_return_to_automatic_rejected_while_controller_offline(self):
        command = self.start_yellow_command()
        handle_controller_ack(command.command_uid, "OFFLINE")
        result = submit_operator_command(
            self.junction.pk, command_type="RETURN_TO_AUTOMATIC"
        )
        self.assertEqual(result.http_status, 409)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")

    def test_ack_api_validation(self):
        response = self.client.post(
            "/api/controller/ack",
            {"command_uid": "00000000-0000-0000-0000-000000000000", "outcome": "ACK"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["error"]["code"], "NOT_FOUND")

    def test_unknown_outcome_rejected(self):
        response = self.client.post(
            "/api/controller/ack",
            {"command_uid": "00000000-0000-0000-0000-000000000000", "outcome": "MAYBE"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
