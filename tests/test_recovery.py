from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.junctions.models import Junction, Signal
from apps.traffic.models import ControllerCommand, Transition
from apps.traffic.scheduler import recover, run_tick
from tests.helpers import (
    ack_latest,
    drive_transition_to_green,
    force_due,
    ingest,
    make_junction,
    outstanding_command,
    signal_map,
    tick,
)
from apps.traffic.scheduler import advance_transition


class CrashRecoveryTests(TestCase):
    def setUp(self):
        self.junction = make_junction("REC")
        ingest(self.junction, event_id="rec-1", vehicle_id="R1", sequence_no=1)
        tick()
        tick()

    def _walk_to_green_command(self):
        # yellow ACK -> IN_PROGRESS
        ack_latest(self.junction)
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        force_due(transition)
        advance_transition(transition.pk)
        ack_latest(self.junction)  # all red ACK -> IN_PROGRESS
        transition.refresh_from_db()
        force_due(transition)
        advance_transition(transition.pk)  # dispatch green, WAITING_ACK
        transition.refresh_from_db()
        self.assertEqual(transition.phase, "ACTIVATE_GREEN")
        self.assertEqual(transition.status, "WAITING_ACK")
        self.assertEqual(outstanding_command(self.junction).status, "SENT")
        return transition

    def test_stale_pending_green_is_never_applied(self):
        self._walk_to_green_command()
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        # Simulate a crash before the green command was dispatched: no command
        # exists and the scheduled phase is far overdue.
        ControllerCommand.objects.filter(transition=transition).update(
            status="CANCELLED"
        )
        Transition.objects.filter(pk=transition.pk).update(
            status="PENDING", phase_due_at=timezone.now() - timedelta(seconds=60)
        )
        report = recover(worker_id="recovery-test")
        self.assertGreaterEqual(report["stale_transitions_cancelled"], 1)
        transition.refresh_from_db()
        self.assertEqual(transition.status, "EXPIRED")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        self.assertFalse(
            ControllerCommand.objects.filter(
                junction=self.junction,
                desired_payload__signals__NORTH="GREEN",
                status="ACKED",
            ).exists()
        )

    def test_expired_waiting_ack_command_times_out_on_recovery(self):
        command = outstanding_command(self.junction)
        ControllerCommand.objects.filter(pk=command.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        report = recover(worker_id="recovery-test")
        self.assertGreaterEqual(report["timed_out_commands"], 1)
        command.refresh_from_db()
        self.assertEqual(command.status, "TIMEOUT")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")

    def test_valid_in_flight_transition_is_not_cancelled(self):
        ack_latest(self.junction)  # yellow ACK -> IN_PROGRESS with future due
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        recover(worker_id="recovery-test")
        transition.refresh_from_db()
        self.assertEqual(transition.status, "IN_PROGRESS")
        self.assertEqual(self.junction.mode, "AUTOMATIC")

    def test_active_axis_reconciled_from_actual_state(self):
        for direction in ("NORTH", "SOUTH"):
            Signal.objects.filter(junction=self.junction, direction=direction).update(
                actual_state="GREEN", desired_state="GREEN"
            )
        Junction.objects.filter(pk=self.junction.pk).update(active_axis=None)
        recover(worker_id="recovery-test")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.active_axis, "NS")

    def test_dormant_desired_actual_divergence_degrades(self):
        for direction in ("NORTH", "SOUTH"):
            Signal.objects.filter(junction=self.junction, direction=direction).update(
                actual_state="GREEN", desired_state="RED"
            )
        # Remove the in-flight transition/command so this is truly dormant.
        Transition.objects.filter(junction=self.junction).update(status="CANCELLED")
        ControllerCommand.objects.filter(junction=self.junction).update(status="CANCELLED")
        report = recover(worker_id="recovery-test")
        self.assertGreaterEqual(report["unsafe_states"], 1)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})

    def test_conflicting_persisted_actual_state_engages_fail_safe(self):
        for direction in ("NORTH", "SOUTH", "EAST"):
            Signal.objects.filter(junction=self.junction, direction=direction).update(
                actual_state="GREEN", desired_state="GREEN"
            )
        Transition.objects.filter(junction=self.junction).update(status="CANCELLED")
        ControllerCommand.objects.filter(junction=self.junction).update(status="CANCELLED")
        report = recover(worker_id="recovery-test")
        self.assertGreaterEqual(report["unsafe_states"], 1)
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "FAIL_SAFE")
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})
        # Stored actual history is not silently rewritten, but no unsafe
        # command is issued and the desired state is safe.
        self.assertEqual(
            Signal.objects.get(junction=self.junction, direction="NORTH").actual_state,
            "GREEN",
        )

    def test_orphaned_waiting_transition_rejected(self):
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        ControllerCommand.objects.filter(transition=transition).update(status="CANCELLED")
        report = recover(worker_id="recovery-test")
        self.assertGreaterEqual(report["stale_transitions_cancelled"], 1)
        transition.refresh_from_db()
        self.assertEqual(transition.status, "FAILED")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "DEGRADED")

    def test_worker_heartbeat_written(self):
        from apps.traffic.models import WorkerHeartbeat

        run_tick(worker_id="heartbeat-test")
        heartbeat = WorkerHeartbeat.objects.get(worker_id="heartbeat-test")
        self.assertIsNotNone(heartbeat.last_seen_at)
