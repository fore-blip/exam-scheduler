"""部分项目受阻或达到优化时限时，患者仍能看到覆盖整张医嘱的参考顺序。"""

from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from backend.app import rules, service
from backend.app.models import DepartmentState


class RecommendationAvailabilityTests(TestCase):
    def setUp(self):
        waits = {"检验科": (24, 53), "超声科": (31, 93), "放射科": (15, 42),
                 "呼吸科": (11, 33), "心电科": (11, 28),
                 "脑电图室": (3, 12), "内镜中心": (2, 15), "眼科": (5, 18)}
        self.states = {dept: DepartmentState(dept, n, wait, serving_no=6, service_minutes=wait / n)
                       for dept, (n, wait) in waits.items()}
        self.now = datetime(2026, 11, 30, 9, 5)

    def test_screenshot_order_keeps_ready_exams_and_existing_tickets(self):
        codes = "EX01 EX06 EX02 EX03 EX07 EX04 EX08 EX19 EX15 EX16 EX20 EX30 EX24".split()
        tickets = dict(zip("EX03 EX01 EX02 EX07 EX06 EX04 EX08 EX15".split(), range(31, 39)))
        plan = service.recommend(codes, now=self.now, states=self.states, tickets=tickets)
        self.assertFalse(plan.feasible)
        self.assertIn(plan.route_status, ("OPTIMAL", "FEASIBLE"))
        self.assertCountEqual(plan.recommended_order(), codes)
        self.assertEqual({item["code"] for item in plan.deferred}, {"EX15", "EX19"})
        self.assertEqual(len(plan.steps), 11)
        self.assertEqual(plan.block_split, 7)
        self.assertEqual(plan.steps[0].ticket, tickets[plan.order()[0]])
        self.assertLess(plan.order().index("EX30"), plan.order().index("EX20"))

        restored = service.recommend(codes, now=self.now, states=self.states, tickets=tickets,
                                     preparation={"S01": True, "S02": True})
        self.assertTrue(restored.feasible)
        self.assertCountEqual(restored.order(), codes)
        self.assertEqual(restored.deferred, [])

    def test_blocked_order_propagates_and_preserves_prerequisite_first(self):
        plan = service.recommend(["EX18", "EX15"], now=self.now, states=self.states,
                                 preparation={"S02": True})
        self.assertEqual(plan.steps, [])
        self.assertEqual(plan.route_status, "ORDER_ONLY")
        self.assertEqual(plan.recommended_order(), ["EX15", "EX18"])
        self.assertIn("空腹", plan.deferred[0]["reasons"][0])
        self.assertIn("肝胆超声", plan.deferred[1]["reasons"][0])

    def test_missing_ecg_defers_only_echo(self):
        plan = service.recommend(["EX20", "EX24"], now=self.now, states=self.states)
        self.assertEqual(plan.order(), ["EX24"])
        self.assertEqual(plan.recommended_order(), ["EX24", "EX20"])
        self.assertIn("缺少前置检查「心电图」", plan.deferred[0]["reasons"][0])

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_closed_window_precedes_pending_preparation(self):
        plan = service.recommend(["EX19", "EX34", "EX24"], now=self.now.replace(hour=14), states=self.states)
        self.assertEqual(plan.order(), ["EX24"])
        self.assertEqual([item["code"] for item in plan.deferred], ["EX34", "EX19"])
        self.assertIn("时间窗", plan.conflicts[0])
        self.assertIn("膀胱充盈", plan.conflicts[1])

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_projected_window_failure_keeps_other_exams(self):
        plan = service.recommend(["EX24", "EX34"], now=self.now.replace(hour=10, minute=55),
                                 states=self.states)
        self.assertEqual(plan.order(), ["EX24"])
        self.assertEqual(plan.deferred[0]["code"], "EX34")
        self.assertIn("预计开始时间超过", plan.deferred[0]["reasons"][0])
        self.assertEqual(plan.route_status, "OPTIMAL")

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_zero_optimization_budget_yields_verified_complete_route(self):
        codes = list(rules.build_catalog(include_legacy=False))
        checks = rules.exam_checks()
        plan = service.recommend(
            codes, now=self.now, states=self.states, time_limit=0,
            preparation={row["condition_id"]: True for row in checks["conditions"]},
            confirmed=[row["rule_id"] for row in checks["prerequisite_checks"]],
        )
        self.assertTrue(plan.feasible)
        self.assertCountEqual(plan.order(), codes)
        self.assertEqual(plan.route_status, "FEASIBLE")
        self.assertIn("尚未证明最优", " ".join(plan.notes))
        by_code = {step.exam.code: step for step in plan.steps}
        self.assertGreaterEqual(by_code["EX20"].start_at, by_code["EX30"].finish_at + 10)
        self.assertLessEqual(by_code["EX16"].start_at, 145)
        self.assertLessEqual(by_code["EX34"].start_at, 115)
