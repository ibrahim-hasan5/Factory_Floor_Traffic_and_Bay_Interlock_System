import threading

from django.db import close_old_connections, connection
from django.test import TransactionTestCase

from apps.junctions.models import Junction
from apps.telemetry.models import TelemetryEvent, VehiclePresence
from apps.telemetry.services import ingest_event
from apps.traffic.models import OperatorCommand, Transition
from apps.traffic.scheduler import maybe_schedule
from apps.traffic.services import submit_operator_command
from tests.helpers import (
    drive_transition_to_green,
    event_payload,
    make_junction,
    queue_count,
    signal_map,
    tick,
)


def run_threads(target, count=5):
    barrier = threading.Barrier(count)
    results = [None] * count
    errors = [None] * count

    def wrapper(index):
        try:
            close_old_connections()
            barrier.wait(timeout=10)
            results[index] = target(index)
        except Exception as exc:  # surfaced by assertion below
            errors[index] = exc
        finally:
            close_old_connections()

    threads = [
        threading.Thread(target=wrapper, args=(i,), daemon=True) for i in range(count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads), "concurrent worker timed out"
    assert not any(errors), f"thread errors: {errors}"
    return results


class ConcurrentTelemetryTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.junction = make_junction("CON")

    def test_simultaneous_duplicate_events_apply_exactly_once(self):
        payload = event_payload(
            self.junction, event_id="concurrent-dup", vehicle_id="C-DUP", sequence_no=1
        )

        statuses = run_threads(
            lambda index: ingest_event(payload).duplicate, count=5
        )

        self.assertEqual(statuses.count(False), 1)
        self.assertEqual(statuses.count(True), 4)
        self.assertEqual(TelemetryEvent.objects.count(), 1)
        self.assertEqual(
            VehiclePresence.objects.filter(junction=self.junction, is_active=True).count(),
            1,
        )
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)

    def test_concurrent_clears_never_make_queue_negative(self):
        ingest_event(
            event_payload(
                self.junction, event_id="base-arr", vehicle_id="C-CLEAR", sequence_no=1
            )
        )

        def clear(index):
            return ingest_event(
                event_payload(
                    self.junction,
                    event_id=f"clear-{index}",
                    vehicle_id="C-CLEAR",
                    sequence_no=2 + index,
                    event_type="VEHICLE_CLEARED",
                )
            ).event.status

        run_threads(clear, count=5)
        self.assertEqual(queue_count(self.junction, "NORTH"), 0)
        self.assertEqual(
            VehiclePresence.objects.filter(
                junction=self.junction, vehicle_id="C-CLEAR", is_active=True
            ).count(),
            0,
        )

    def test_concurrent_arrivals_same_vehicle_keep_single_presence(self):
        def arrive(index):
            return ingest_event(
                event_payload(
                    self.junction,
                    event_id=f"same-{index}",
                    vehicle_id="C-SAME",
                    sequence_no=index + 1,
                )
            ).event.status

        statuses = run_threads(arrive, count=5)
        self.assertEqual(queue_count(self.junction, "NORTH"), 1)
        self.assertEqual(
            VehiclePresence.objects.filter(
                junction=self.junction, vehicle_id="C-SAME", is_active=True
            ).count(),
            1,
        )


class ConcurrentCommandTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.junction = make_junction("CCM")

    def test_conflicting_manual_commands_are_serialized(self):
        def request(index):
            direction = "NORTH" if index % 2 == 0 else "EAST"
            result = submit_operator_command(
                self.junction.pk,
                command_type="MANUAL_GREEN_REQUEST",
                direction=direction,
                operator_name=f"op-{index}",
            )
            return result.command.status

        statuses = run_threads(request, count=2)
        self.assertEqual(sorted(statuses), ["ACCEPTED", "QUEUED"])
        self.assertEqual(
            Transition.objects.filter(
                junction=self.junction,
                status__in=["PENDING", "WAITING_ACK", "IN_PROGRESS"],
            ).count(),
            1,
        )
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "MANUAL")
        # No GREEN has been issued yet; the first command must go through the
        # YELLOW -> ALL_RED sequence.
        self.assertEqual(set(signal_map(self.junction).values()), {"RED"})

        # Apply the queued operator intent and ensure the two releases never
        # overlap as green.
        drive_transition_to_green(self.junction)
        first = set(signal_map(self.junction, "actual").values())
        self.assertEqual(first, {"GREEN", "RED"})
        if signal_map(self.junction, "actual")["NORTH"] == "GREEN":
            self.assertNotEqual(signal_map(self.junction, "actual")["EAST"], "GREEN")
        tick()
        drive_transition_to_green(self.junction)
        actual = signal_map(self.junction, "actual")
        ns_green = actual["NORTH"] == actual["SOUTH"] == "GREEN"
        ew_green = actual["EAST"] == actual["WEST"] == "GREEN"
        self.assertTrue(ns_green or ew_green)
        self.assertFalse(ns_green and ew_green)

    def test_same_expected_version_allows_only_one_command(self):
        Junction.objects.filter(pk=self.junction.pk).update(version=0)

        def request(index):
            return submit_operator_command(
                self.junction.pk,
                command_type="MANUAL_GREEN_REQUEST",
                direction="NORTH" if index == 0 else "EAST",
                expected_version=0,
            )

        results = run_threads(request, count=2)
        statuses = sorted(result.http_status for result in results)
        self.assertEqual(statuses, [202, 409])
        rejected = [r for r in results if r.http_status == 409][0]
        self.assertEqual(rejected.command.status, "REJECTED")

    def test_simultaneous_scheduler_ticks_create_one_transition(self):
        ingest_event(
            event_payload(self.junction, event_id="sched-con", vehicle_id="S1", sequence_no=1)
        )

        results = run_threads(
            lambda index: maybe_schedule(self.junction.pk), count=3
        )
        self.assertEqual(
            Transition.objects.filter(junction=self.junction).count(), 1
        )
        self.assertEqual(
            Transition.objects.filter(
                junction=self.junction,
                status__in=["PENDING", "WAITING_ACK", "IN_PROGRESS"],
            ).count(),
            1,
        )
