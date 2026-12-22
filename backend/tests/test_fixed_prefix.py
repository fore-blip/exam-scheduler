from datetime import datetime
from itertools import permutations
from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions, rules, service
from backend.app.cp_sat import CpSatExamScheduler
from backend.app.estimator import QueueEstimator
from backend.app.models import DepartmentState, Exam


class FixedPrefixTests(TestCase):
    def setUp(self):
        prescriptions.reset()
        self.addCleanup(prescriptions.reset)
        self.queues = {dept["name"]: DepartmentState(dept["name"], 0, 0, serving_no=20,
                                                     service_minutes=5, next_ticket=21)
                       for dept in rules.EXECUTION_DEPARTMENTS}
        for name, result in [("planning_now", datetime(2026, 11, 30, 9)),
                             ("get_snapshot", self.queues), ("take_ticket", {"ok": True, "ticket": 21})]:
            mock = patch.object(data_source, name, return_value=result)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def test_suffix_matches_shortest_feasible_permutation_and_fallback_keeps_prefix(self):
        exams = [Exam(code, code, dept, 5) for code, dept in zip("ABCDE", "甲乙甲丙乙")]
        states = [DepartmentState(dept, 0, wait) for dept, wait in zip("甲乙丙", (0, 40, 10))]
        scheduler = CpSatExamScheduler(exams, [], [], QueueEstimator(states), travel_minutes=4,
                                       fixed_prefix=["C", "A"])
        expected = min(scheduler.simulate(["C", "A", *tail]).total_minutes
                       for tail in permutations("BDE"))
        plan = scheduler.solve()
        self.assertEqual(plan.order()[:2], ["C", "A"])
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertEqual(plan.total_minutes, expected)
        verified = scheduler.verify_reference_route()
        self.assertEqual(verified.order()[:2], ["C", "A"])
        self.assertCountEqual(verified.order(), "ABCDE")

    def test_batches_retry_recommended_tickets_and_reissued_prescription(self):
        rx = prescriptions.issue("P001", ["EX01", "EX03", "EX02", "EX17", "EX30", "EX19"])
        # 推荐取号的顺序不会转成患者主动选择，未确认膀胱充盈的项目不影响其他项目。
        default = prescriptions.take_tickets("P001", ["EX17"])
        self.assertEqual(default["fixed_prefix"], [])
        custom = prescriptions.take_tickets("P001", ["EX03", "EX02"], mode="custom", prescription_id=rx.prescription_id)
        self.assertEqual(custom["fixed_prefix"], ["EX03", "EX02"])
        retry = prescriptions.take_tickets("P001", ["EX03", "EX02"], mode="custom")
        self.assertEqual(retry["issued"], [])
        extended = prescriptions.take_tickets("P001", ["EX02", "EX30"], mode="custom")
        self.assertEqual(extended["fixed_prefix"], ["EX03", "EX02", "EX30"])
        self.assertEqual(self.take_ticket.call_count, 4)
        plan = service.recommend(rx.items, fixed_prefix=extended["fixed_prefix"], tickets=extended["tickets"],
                                 now=data_source.planning_now(), states=self.queues)
        self.assertEqual(plan.order()[:3], extended["fixed_prefix"])
        self.assertEqual(plan.block_split, 3)
        self.assertEqual([row["code"] for row in plan.deferred], ["EX19"])
        self.assertCountEqual(plan.recommended_order(), rx.items)
        prescriptions.issue("P001", ["EX01", "EX03", "EX30"])
        self.assertEqual(prescriptions.get_patient("P001")["fixed_prefix"], ["EX03", "EX30"])
        with self.assertRaisesRegex(ValueError, "医嘱已更新"):
            prescriptions.take_tickets("P001", ["EX01"], mode="custom", prescription_id=rx.prescription_id)
        self.assertEqual(self.take_ticket.call_count, 4)

    def test_legacy_prerequisite_ticket_cannot_be_skipped_by_custom_route(self):
        prescriptions.issue("P001", ["EX30", "EX20", "EX17"])
        prescriptions.take_tickets("P001", ["EX30"])
        with self.assertRaisesRegex(ValueError, "前置检查「心电图」"):
            prescriptions.take_tickets("P001", ["EX17", "EX20"], mode="custom")
        self.take_ticket.assert_called_once()
        self.assertEqual(prescriptions.get_patient("P001")["fixed_prefix"], [])

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_chosen_prefix_cannot_push_another_exam_out_of_its_window(self):
        self.planning_now.return_value = datetime(2026, 11, 30, 10, 55)
        prescriptions.issue("P001", ["EX17", "EX34"])
        with self.assertRaisesRegex(ValueError, "肺功能.*时间窗"):
            prescriptions.take_tickets("P001", ["EX17"], mode="custom")
        self.take_ticket.assert_not_called()
        self.assertEqual(prescriptions.get_patient("P001")["fixed_prefix"], [])
        chosen = prescriptions.take_tickets("P001", ["EX34", "EX17"], mode="custom")
        self.assertEqual(chosen["fixed_prefix"], ["EX34", "EX17"])
        plan = service.recommend(["EX34", "EX17"], now=self.planning_now.return_value.replace(hour=14),
                                 states=self.queues, fixed_prefix=chosen["fixed_prefix"], tickets=chosen["tickets"])
        self.assertEqual(plan.order(), ["EX17"])
        self.assertEqual([row["code"] for row in plan.deferred], ["EX34"])
        self.assertIn("时间窗", plan.conflicts[0])

    def test_withdrawn_fasting_pauses_only_affected_prefix_then_restores_it(self):
        rx = prescriptions.issue("P001", ["EX15", "EX17", "EX30"], states={"S01": True})
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        prescriptions.take_tickets("P001", ["EX15"], mode="custom")
        prescriptions.set_patient_fasting("P001", rx.prescription_id, None)
        custom = prescriptions.take_tickets("P001", ["EX30"], mode="custom")
        self.assertEqual(custom["fixed_prefix"], ["EX15", "EX30"])
        options = dict(now=self.planning_now.return_value, states=self.queues,
                       preparation=rx.states,
                       fixed_prefix=custom["fixed_prefix"], tickets=custom["tickets"])
        paused = service.recommend(rx.items, patient_fasting_status=rx.fasting_status, **options)
        self.assertEqual(paused.order(), ["EX30", "EX17"])
        self.assertEqual([row["code"] for row in paused.deferred], ["EX15"])
        self.assertEqual(paused.block_split, 1)
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        resumed = service.recommend(rx.items, patient_fasting_status=rx.fasting_status, **options)
        self.assertEqual(resumed.order(), ["EX15", "EX30", "EX17"])
        self.assertEqual(resumed.block_split, 2)

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_order_only_preserves_paused_preferences(self):
        plan = service.recommend(["EX16", "EX34"], now=datetime(2026, 11, 30, 13), states=self.queues,
                                 fixed_prefix=["EX34", "EX16"], preparation={"S01": True})
        self.assertEqual(plan.route_status, "ORDER_ONLY")
        self.assertEqual(plan.recommended_order(), ["EX34", "EX16"])

    def test_new_prescription_can_add_a_prerequisite_to_a_pinned_item(self):
        prescriptions.issue("P001", ["EX18", "EX17"], states={"S02": True})
        old = prescriptions.take_tickets("P001", ["EX18"], mode="custom")
        rx = prescriptions.issue("P001", ["EX15", "EX18", "EX17"], states={"S01": True, "S02": True})
        self.assertIn("肝胆超声", rx.note)
        self.assertIn("膀胱超声", rx.note)
        self.assertEqual(prescriptions.get_patient("P001")["fixed_prefix"], [])
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        updated = prescriptions.take_tickets("P001", ["EX15"], mode="custom")
        self.assertEqual(updated["tickets"]["EX18"], old["tickets"]["EX18"])
        plan = service.recommend(rx.items, patient_fasting_status=rx.fasting_status, preparation=rx.states,
                                 fixed_prefix=updated["fixed_prefix"], tickets=updated["tickets"],
                                 now=self.planning_now.return_value, states=self.queues)
        self.assertTrue(plan.feasible)
        self.assertLess(plan.order().index("EX15"), plan.order().index("EX18"))

    def test_partial_queue_failure_and_retry_preserve_only_issued_preferences(self):
        prescriptions.issue("P001", ["EX17", "EX01", "EX30"])
        self.take_ticket.side_effect = [{"ok": True, "ticket": 21}, {"ok": False, "error": "科室暂停发号"},
                                        {"ok": True, "ticket": 22}, {"ok": True, "ticket": 23}]
        with self.assertRaisesRegex(ValueError, "科室暂停发号.*心电图.*21号.*刷新"):
            prescriptions.take_tickets("P001", ["EX30", "EX17", "EX01"], mode="custom")
        self.assertEqual(prescriptions.get_patient("P001")["fixed_prefix"], ["EX30"])
        retry = prescriptions.take_tickets("P001", ["EX30", "EX17", "EX01"], mode="custom")
        self.assertEqual(retry["fixed_prefix"], ["EX30", "EX17", "EX01"])
        self.assertEqual([row["code"] for row in retry["issued"]], ["EX17", "EX01"])
