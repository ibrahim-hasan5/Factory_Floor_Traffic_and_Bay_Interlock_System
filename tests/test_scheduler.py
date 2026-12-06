from datetime import datetime, timedelta, timezone as dt_timezone

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.junctions.models import Junction
from apps.traffic.models import Transition
from apps.traffic.priority import VehicleCandidate, decide, score_axes, score_direction
from apps.traffic.scheduler import maybe_schedule
from tests.helpers import (
    ack_latest,
    drive_transition_to_green,
    force_due,
    ingest,
    make_active_green,
    make_junction,
    signal_map,
    tick,
)
from apps.traffic.scheduler import advance_transition

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc)


def candidate(direction, vehicle_type="TRUCK", age=0):
    return VehicleCandidate(
        direction=direction,
        vehicle_type=vehicle_type,
        arrived_at=NOW - timedelta(seconds=age),
    )


class PriorityScoringTests(SimpleTestCase):
    def test_score_is_deterministic(self):
        vehicles = [
            candidate("NORTH", "TRUCK", 10),
            candidate("EAST", "FORKLIFT", 40),
            candidate("EAST", "EMERGENCY", 5),
        ]
        first = score_axes(vehicles, NOW)
        second = score_axes(vehicles, NOW)
        self.assertEqual(first["NS"].score, second["NS"].score)
        self.assertEqual(first["EW"].score, second["EW"].score)

    def test_higher_priority_type_outweighs_equal_queue(self):
        vehicles = [
            candidate("NORTH", "EMPLOYEE_VEHICLE", 10),
            candidate("EAST", "TRUCK", 10),
        ]
        scores = score_axes(vehicles, NOW)
        self.assertGreater(scores["EW"].score, scores["NS"].score)
        decision = decide(
            vehicles,
            NOW,
            active_axis=None,
            enabled_directions=["NORTH", "SOUTH", "EAST", "WEST"],
        )
        self.assertEqual(decision.target_axis, "EW")
        self.assertEqual(decision.action, "START")

    def test_emergency_preempts_active_green(self):
        vehicles = [
            candidate("NORTH", "TRUCK", 1),
            candidate("EAST", "EMERGENCY", 0),
        ]
        decision = decide(
            vehicles,
            NOW,
            active_axis="NS",
            active_green_seconds=0,
            min_green_seconds=60,
        )
        self.assertEqual(decision.action, "PREEMPT")
        self.assertEqual(decision.target_axis, "EW")
        self.assertEqual(decision.reason, "EMERGENCY_WAITING")

    def test_emergency_on_active_axis_does_not_switch(self):
        vehicles = [candidate("NORTH", "EMERGENCY", 2)]
        decision = decide(vehicles, NOW, active_axis="NS", active_green_seconds=0)
        self.assertNotEqual(decision.action, "PREEMPT")
        self.assertEqual(decision.target_axis, "NS")

    def test_max_green_starvation_guard_switches_even_with_low_score(self):
        vehicles = [
            candidate("NORTH", "TRUCK", 1),
            candidate("NORTH", "TRUCK", 2),
            candidate("EAST", "EMPLOYEE_VEHICLE", 3),
        ]
        decision = decide(
            vehicles,
            NOW,
            active_axis="NS",
            active_green_seconds=45,
            min_green_seconds=8,
            max_green_seconds=45,
        )
        self.assertEqual(decision.action, "SWITCH")
        self.assertEqual(decision.target_axis, "EW")
        self.assertEqual(decision.reason, "MAX_GREEN_STARVATION_GUARD")

    def test_long_wait_gets_starvation_bonus(self):
        fresh = score_direction("EAST", [candidate("EAST", "EMPLOYEE_VEHICLE", 0)], NOW)
        starved = score_direction("EAST", [candidate("EAST", "EMPLOYEE_VEHICLE", 120)], NOW)
        self.assertEqual(fresh.starvation_bonus, 0)
        self.assertEqual(starved.starvation_bonus, 15 * 60)
        self.assertGreater(starved.score, fresh.score)

    def test_min_green_holds_until_elapsed(self):
        vehicles = [
            candidate("NORTH", "TRUCK", 1),
            candidate("EAST", "EMERGENCY", 0),
        ]
        decision = decide(
            vehicles,
            NOW,
            active_axis="NS",
            active_green_seconds=1,
            min_green_seconds=8,
        )
        self.assertEqual(decision.action, "PREEMPT")

    def test_no_traffic_returns_none(self):
        decision = decide([], NOW, active_axis=None)
        self.assertEqual(decision.action, "NONE")


class SchedulerIntegrationTests(TestCase):
    def setUp(self):
        self.junction = make_junction("SCH")

    def test_waiting_vehicle_creates_transition_and_yellow(self):
        ingest(self.junction, event_id="sch-1", vehicle_id="T1", sequence_no=1)
        tick()
        transition = Transition.objects.get(junction=self.junction)
        self.assertEqual(transition.status, "PENDING")
        tick()
        transition.refresh_from_db()
        self.assertEqual(transition.phase, "CLEAR_YELLOW")
        self.assertEqual(transition.status, "WAITING_ACK")
        self.assertEqual(
            signal_map(self.junction),
            {"NORTH": "YELLOW", "SOUTH": "YELLOW", "EAST": "RED", "WEST": "RED"},
        )

    def test_direct_green_to_green_never_commanded(self):
        make_active_green(self.junction, "NORTH")
        start = signal_map(self.junction, "actual")
        self.assertEqual(start["NORTH"], "GREEN")
        ingest(
            self.junction,
            event_id="ew-arrival",
            vehicle_id="E1",
            sequence_no=1,
            direction="EAST",
        )
        Junction.objects.filter(pk=self.junction.pk).update(
            active_since=timezone.now() - timedelta(seconds=60)
        )
        tick()
        tick()
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        desired = signal_map(self.junction)
        self.assertEqual(desired["NORTH"], "YELLOW")
        self.assertEqual(desired["EAST"], "RED")
        self.assertEqual(transition.phase, "CLEAR_YELLOW")
        self.assertNotEqual(desired["EAST"], "GREEN")

    def test_emergency_clearance_sequence_uses_actual_confirmations(self):
        make_active_green(self.junction, "NORTH")
        ingest(
            self.junction,
            event_id="em-east",
            vehicle_id="EM1",
            vehicle_type="EMERGENCY",
            sequence_no=1,
            direction="EAST",
        )
        tick()  # create emergency transition
        tick()  # dispatch yellow
        seen = []
        # YELLOW confirmed
        ack_latest(self.junction)
        seen.append(signal_map(self.junction, "actual"))
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        from tests.helpers import force_due
        from apps.traffic.scheduler import advance_transition

        force_due(transition)
        advance_transition(transition.pk)
        ack_latest(self.junction)
        seen.append(signal_map(self.junction, "actual"))
        transition.refresh_from_db()
        force_due(transition)
        advance_transition(transition.pk)
        ack_latest(self.junction)
        seen.append(signal_map(self.junction, "actual"))

        self.assertEqual(seen[0]["NORTH"], "YELLOW")
        self.assertEqual(seen[0]["EAST"], "RED")
        self.assertEqual(set(seen[1].values()), {"RED"})
        self.assertEqual(seen[2]["EAST"], "GREEN")
        self.assertEqual(seen[2]["NORTH"], "RED")
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.active_axis, "EW")

    def test_starvation_switches_after_max_green(self):
        make_active_green(self.junction, "NORTH")
        # Simulate that the NS green has already exceeded its maximum.
        Junction.objects.filter(pk=self.junction.pk).update(
            active_since=timezone.now() - timedelta(seconds=46)
        )
        ingest(
            self.junction,
            event_id="starved",
            vehicle_id="E2",
            vehicle_type="EMPLOYEE_VEHICLE",
            sequence_no=1,
            direction="EAST",
        )
        tick()
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertEqual(transition.target_axis, "EW")
        self.assertEqual(transition.origin, "AUTOMATIC")

    def test_emergency_preempts_active_green(self):
        make_active_green(self.junction, "NORTH")
        ingest(
            self.junction,
            event_id="em-pre",
            vehicle_id="EM2",
            vehicle_type="EMERGENCY",
            sequence_no=1,
            direction="EAST",
        )
        tick()
        self.junction.refresh_from_db()
        self.assertEqual(self.junction.mode, "EMERGENCY")
        transition = Transition.objects.filter(junction=self.junction).latest("id")
        self.assertEqual(transition.target_axis, "EW")
        self.assertEqual(transition.origin, "EMERGENCY")
        # Clearance begins on the next worker tick; still no conflicting green.
        self.assertEqual(signal_map(self.junction)["NORTH"], "GREEN")
        tick()
        self.assertEqual(signal_map(self.junction)["NORTH"], "YELLOW")
        self.assertEqual(signal_map(self.junction)["EAST"], "RED")

    def test_fail_safe_mode_does_not_schedule(self):
        Junction.objects.filter(pk=self.junction.pk).update(mode="FAIL_SAFE")
        ingest(self.junction, event_id="fs-1", vehicle_id="T2", sequence_no=1)
        tick()
        self.assertFalse(Transition.objects.filter(junction=self.junction).exists())
