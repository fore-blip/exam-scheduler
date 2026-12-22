"""主推荐入口及整数秒约束的回归测试。"""

from datetime import datetime
from itertools import permutations
from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions, rules, service
from backend.app.cp_sat import CpSatExamScheduler
from backend.app.estimator import QueueEstimator
from backend.app.models import Dependency, DepartmentState, Exam, TimeWindow
from backend.app.server import build_catalog_payload, build_recommend_payload, build_tickets_payload


class CpSatConstraintsTests(TestCase):
    def test_fastest_matches_exhaustive_simulation(self):
        exams = [Exam("A", "A", "甲", 5), Exam("B", "B", "乙", 10),
                 Exam("C", "C", "甲", 10), Exam("D", "D", "丙", 15)]
        states = [DepartmentState("甲", 10, 30), DepartmentState("乙", 0, 0),
                  DepartmentState("丙", 10, 40)]
        scheduler = CpSatExamScheduler(exams, [Dependency("R", "B", "C", 10)],
                                       [TimeWindow("W", "A", 0, 45)], QueueEstimator(states),
                                       travel_minutes=4)
        feasible = [scheduler.simulate(order) for order in permutations(exam.code for exam in exams)]
        expected = min(plan.total_minutes for plan in feasible if plan is not None)
        plan = scheduler.solve()
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertEqual(plan.total_minutes, expected)
        self.assertEqual(len(plan.order()), len(exams))

    def test_ticket_block_demotes_only_conflicting_item_and_marks_missed(self):
        exams = [Exam(code, code, department, 10) for code, department in zip("ABC", "甲乙丙")]
        states = [DepartmentState(department, 0, 0, serving_no=100, service_minutes=5)
                  for department in "甲乙丙"]
        scheduler = CpSatExamScheduler(exams, [], [TimeWindow("W", "C", 0, 120)],
                                       QueueEstimator(states), tickets={"A": 120, "B": 122}, travel_minutes=4)
        plan, demoted, dropped = service.solve_with_best_block(scheduler)
        self.assertEqual(plan.order(), ["A", "C", "B"])
        self.assertEqual(plan.block_split, 1)
        self.assertEqual(demoted, ["B"])
        self.assertFalse(dropped)
        self.assertEqual(plan.steps[0].start_at, 100)
        self.assertTrue(plan.steps[-1].missed)

    def test_same_department_shared_queue_respects_opening_time(self):
        exams = [Exam("A", "A", "甲", 5), Exam("B", "B", "甲", 10)]
        scheduler = CpSatExamScheduler(exams, [Dependency("R", "A", "B", 10)],
                                       [TimeWindow("W", "B", 60, 80)],
                                       QueueEstimator([DepartmentState("甲", 10, 30)]))
        plan = scheduler.solve()
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertEqual(plan.order(), ["A", "B"])
        self.assertEqual(plan.steps[1].start_at, 60)
        self.assertEqual(plan.steps[1].shared_with, "A")
        self.assertEqual(plan.steps[1].wait_minutes, 0)


class RecommendationIntegrationTests(TestCase):
    def setUp(self):
        prescriptions.reset()
        self.addCleanup(prescriptions.reset)
        clock = patch.object(data_source, "planning_now", return_value=data_source.SNAPSHOT_TIME)
        clock.start()
        self.addCleanup(clock.stop)
        self.states = {department["name"]: DepartmentState(department["name"], 0, 0, serving_no=1,
                                                           service_minutes=3, next_ticket=2)
                       for department in rules.EXECUTION_DEPARTMENTS}
        snapshot = patch.object(data_source, "get_snapshot", return_value=self.states)
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def test_catalog_and_new_rules_flow_through_prescription(self):
        catalog = build_catalog_payload()
        self.assertEqual({exam["code"] for exam in catalog["exams"]},
                         {f"EX{i:02d}" for i in range(1, 64)})
        self.assertEqual(catalog["recommendation_algorithm"], "CP-SAT")
        items = ["EX05", "EX18", "EX06", "EX01"]
        patient_id = "P001"
        prescriptions.issue(patient_id, items, dept_code="peds_med")
        blocked = build_recommend_payload({"patient_id": patient_id})
        self.assertEqual(blocked["status"], "PREPARATION_REQUIRED")
        self.assertIn("膀胱充盈", " ".join(blocked["conflicts"]))

        rx = prescriptions.issue(patient_id, items, dept_code="peds_med", states={"S01": True, "S02": True})
        prescriptions.set_patient_fasting(patient_id, rx.prescription_id, True)
        result = build_recommend_payload({"patient_id": patient_id})
        self.assertEqual(result["algorithm"], "CP-SAT")
        self.assertEqual(result["status"], "OPTIMAL")
        self.assertLess(result["order"].index("EX01"), result["order"].index("EX06"))
        self.assertLess(result["order"].index("EX06"), result["order"].index("EX05"))
        self.assertIn("建议间隔", " ".join(result["notes"]))

        with self.assertRaises(ValueError):
            prescriptions.take_tickets(patient_id, ["EX05"])
        with self.assertRaises(ValueError):
            prescriptions.take_tickets(patient_id, ["EX05", "EX06", "EX01"])
        with patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 2}):
            prescriptions.take_tickets(patient_id, ["EX01"])
        result = build_recommend_payload({"patient_id": patient_id})
        self.assertEqual(result["ticket_block_size"], 1)
        self.assertEqual(result["steps"][0]["code"], "EX01")
        self.assertEqual(result["steps"][0]["ticket"], 2)
        self.assertEqual(build_tickets_payload(patient_id)["recommended_order"], result["order"])

    def test_existing_ticket_and_unconfirmed_preparation_on_a_mixed_order(self):
        patient = "P001"
        items = ["EX15", "EX19", "EX24", "EX30", "EX20"]
        rx = prescriptions.issue(patient, items, states={"S01": True},
                                 appointments={"EX24": "2099-11-01T10:00"})
        prescriptions.set_patient_fasting(patient, rx.prescription_id, True)
        with patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 2}):
            prescriptions.take_tickets(patient, ["EX15"])
        prescriptions.issue(patient, items)

        result = build_recommend_payload({
            "patient_id": patient, "states": {"S01": True, "S02": True}, "tickets": {"EX15": 99},
        })
        self.assertFalse(result["feasible"])
        self.assertEqual(result["route_status"], "OPTIMAL")
        self.assertCountEqual(result["order"], ["EX15", "EX19", "EX30", "EX20"])
        self.assertEqual({step["code"] for step in result["steps"]}, {"EX30", "EX20"})
        self.assertEqual([item["code"] for item in result["imaging"]], ["EX24"])
        deferred = {item["code"]: item for item in result["deferred"]}
        self.assertEqual(set(deferred), {"EX15", "EX19"})
        self.assertEqual(deferred["EX15"]["ticket"], 2)
        self.assertIn("空腹", " ".join(deferred["EX15"]["reasons"]))
        self.assertNotIn("start_at", deferred["EX15"])
        self.assertEqual(result["comparison"], {})

        rx = prescriptions.issue(patient, items, states={"S01": True, "S02": True})
        prescriptions.set_patient_fasting(patient, rx.prescription_id, True)
        updated = build_recommend_payload({"patient_id": patient})
        self.assertTrue(updated["feasible"])
        self.assertEqual(updated["deferred"], [])
        self.assertEqual({step["code"]: step["ticket"] for step in updated["steps"]}["EX15"], 2)

    def test_external_confirmation_and_legacy_completed_code(self):
        self.assertFalse(build_recommend_payload({"codes": ["EX38"]})["feasible"])
        self.assertTrue(build_recommend_payload({"codes": ["EX38"], "confirmed": ["D07"]})["feasible"])
        plan = service.recommend(["EX20"], now=datetime(2026, 10, 31, 9),
                                 states=self.states, completed={"ECG": -5})
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertEqual(plan.steps[0].start_at, 5)
