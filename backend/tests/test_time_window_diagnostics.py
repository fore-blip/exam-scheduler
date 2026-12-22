"""推荐失败时，优先提示已错过的开放时间窗。"""

from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

from backend.app import rules, service
from backend.app.models import DepartmentState


@patch.object(rules, "ENFORCE_OPENING_HOURS", True)
class TimeWindowDiagnosticsTests(TestCase):
    def setUp(self):
        self.states = {
            row["name"]: DepartmentState(row["name"], 0, 0, serving_no=100, service_minutes=5)
            for row in rules.EXECUTION_DEPARTMENTS
        }

    def test_closed_windows_take_priority_over_simultaneous_calls(self):
        plan = service.recommend(
            ["EX01", "EX24", "EX16", "EX34"], now=datetime(2026, 10, 31, 11, 31),
            states=self.states, tickets={"EX01": 101, "EX24": 101},
        )
        self.assertEqual(plan.status, "INFEASIBLE")
        self.assertEqual(len(plan.conflicts), 2)
        self.assertTrue(any("全腹部超声" in message and "08:00–11:30" in message for message in plan.conflicts))
        self.assertTrue(any("肺功能" in message and "08:00–11:00" in message for message in plan.conflicts))
        self.assertNotIn("时间重叠", " ".join(plan.conflicts))

    def test_start_is_allowed_at_closing_but_not_after_it(self):
        closing = datetime(2026, 10, 31, 11)
        at_closing = service.recommend(["EX34"], now=closing, states=self.states)
        self.assertTrue(at_closing.feasible)
        self.assertEqual(at_closing.steps[0].start_at, 0)

        for delay in (timedelta(microseconds=1), timedelta(seconds=1)):
            with self.subTest(delay=delay):
                too_late = service.recommend(["EX34"], now=closing + delay, states=self.states)
                self.assertFalse(too_late.feasible)
                self.assertIn("已超过当天开放时间窗", too_late.conflicts[0])

    def test_estimated_start_after_close_is_reported_before_ticket_overlap(self):
        self.states["呼吸科"] = DepartmentState("呼吸科", 10, 20, serving_no=100, service_minutes=5)
        plan = service.recommend(
            ["EX01", "EX24", "EX34"], now=datetime(2026, 10, 31, 10, 55),
            states=self.states, tickets={"EX01": 101, "EX24": 101},
        )
        self.assertFalse(plan.feasible)
        self.assertIn("「肺功能」", plan.conflicts[0])
        self.assertIn("预计开始时间超过当天开放时间窗（08:00–11:00）", plan.conflicts[0])
        self.assertNotIn("时间重叠", " ".join(plan.conflicts))

    def test_first_integer_second_after_opening_remains_feasible(self):
        plan = service.recommend(["EX34"], now=datetime(2026, 10, 31, 7, 59, 59, 900000),
                                 states=self.states)
        self.assertTrue(plan.feasible)
        self.assertAlmostEqual(plan.steps[0].start_at, 1 / 60)

    def test_reordering_can_keep_the_time_window_feasible(self):
        plan = service.recommend(
            ["EX24", "EX34"], now=datetime(2026, 10, 31, 10, 55), states=self.states,
        )
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.order(), ["EX34", "EX24"])
        self.assertEqual(plan.conflicts, [])
