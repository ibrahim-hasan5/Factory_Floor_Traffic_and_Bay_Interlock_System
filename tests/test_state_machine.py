from django.test import SimpleTestCase

from apps.traffic.state_machine import (
    SafetyInvariantError,
    active_axis,
    all_red_states,
    assert_legal_transition,
    build_clearance_plan,
    green_directions,
    is_axis_green,
    states_for_axis,
    validate_signal_states,
)


def ns_green():
    return {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "RED", "WEST": "RED"}


def ew_green():
    return {"NORTH": "RED", "SOUTH": "RED", "EAST": "GREEN", "WEST": "GREEN"}


class SafetyStateMachineTests(SimpleTestCase):
    def test_conflicting_greens_rejected(self):
        with self.assertRaises(SafetyInvariantError):
            validate_signal_states(
                {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "GREEN", "WEST": "GREEN"}
            )

    def test_yellow_on_one_axis_with_green_other_rejected(self):
        with self.assertRaises(SafetyInvariantError):
            validate_signal_states(
                {"NORTH": "GREEN", "SOUTH": "GREEN", "EAST": "YELLOW", "WEST": "RED"}
            )

    def test_active_axis_and_green_detection(self):
        self.assertEqual(active_axis(ns_green()), "NS")
        self.assertIsNone(active_axis(all_red_states()))
        self.assertEqual(set(green_directions(ns_green())), {"NORTH", "SOUTH"})
        self.assertTrue(is_axis_green(ns_green(), "NS"))
        self.assertFalse(is_axis_green(ns_green(), "EW"))

    def test_clearance_plan_always_has_yellow_red_green(self):
        plan = build_clearance_plan(ns_green(), "EW")
        self.assertEqual(plan.from_axis, "NS")
        self.assertEqual(plan.yellow_states, states_for_axis("NS", "YELLOW"))
        self.assertEqual(plan.all_red_states, all_red_states())
        self.assertEqual(plan.green_states, states_for_axis("EW", "GREEN"))
        for mapping in (plan.yellow_states, plan.all_red_states, plan.green_states):
            validate_signal_states(mapping)

    def test_clearance_from_idle_prewarns_target_in_yellow(self):
        plan = build_clearance_plan(all_red_states(), "EW")
        self.assertIsNone(plan.from_axis)
        self.assertEqual(plan.yellow_states, states_for_axis("EW", "YELLOW"))

    def test_direct_green_to_green_is_illegal(self):
        with self.assertRaises(SafetyInvariantError):
            assert_legal_transition(ns_green(), ew_green())

    def test_legal_clearance_edges(self):
        assert_legal_transition(ns_green(), states_for_axis("NS", "YELLOW"))
        assert_legal_transition(states_for_axis("NS", "YELLOW"), all_red_states())
        assert_legal_transition(all_red_states(), states_for_axis("EW", "YELLOW"))
        assert_legal_transition(all_red_states(), states_for_axis("EW", "GREEN"))
        assert_legal_transition(ns_green(), ns_green())

    def test_yellow_cannot_jump_axes_without_all_red(self):
        with self.assertRaises(SafetyInvariantError):
            assert_legal_transition(
                states_for_axis("NS", "YELLOW"), states_for_axis("EW", "YELLOW")
            )

    def test_invalid_state_rejected(self):
        with self.assertRaises(SafetyInvariantError):
            validate_signal_states(
                {"NORTH": "BLUE", "SOUTH": "RED", "EAST": "RED", "WEST": "RED"}
            )
        with self.assertRaises(SafetyInvariantError):
            validate_signal_states({"NORTH": "RED", "SOUTH": "RED", "EAST": "RED"})
