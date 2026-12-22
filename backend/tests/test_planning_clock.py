"""Web 演示使用当前时钟显示行程，开放时段不会阻止推荐或实际取号。"""

from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions, rules
from backend.app.models import DepartmentState
from backend.app.server import build_catalog_payload, build_recommend_payload, build_tickets_payload


class PlanningClockTests(TestCase):
    def setUp(self):
        self.queues = {
            dept["name"]: DepartmentState(dept["name"], 1, 5, serving_no=20, service_minutes=5, next_ticket=21)
            for dept in rules.EXECUTION_DEPARTMENTS
        }

    def test_planning_clock_reads_local_time(self):
        current = datetime(2026, 11, 30, 14, 27, 59, 231000)
        with patch.object(data_source, "datetime", wraps=datetime) as clock:
            clock.now.return_value = current
            self.assertEqual(data_source.planning_now(), current)

    def test_catalog_only_shows_active_opening_hours(self):
        self.assertTrue(rules.build_windows())
        with patch.object(data_source, "get_snapshot", return_value=self.queues):
            self.assertTrue(all(exam["window"] is None for exam in build_catalog_payload()["exams"]))

    def test_recommend_and_take_tickets_before_opening_and_after_closing(self):
        self.addCleanup(prescriptions.reset)
        for hour in (5, 23):
            with self.subTest(hour=hour):
                prescriptions.reset()
                rx = prescriptions.issue("P001", ["EX24", "EX34", "EX16", "EX30", "EX20"], states={"S01": True},
                                         appointments={"EX24": "2099-11-01T10:00"})
                now = datetime(2026, 11, 30, hour, 45)
                with patch.object(data_source, "planning_now", return_value=now) as clock, \
                     patch.object(data_source, "get_snapshot", return_value=self.queues) as snapshot, \
                     patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 21}) as upstream:
                    route = build_recommend_payload({"patient_id": "P001"})
                    self.assertEqual(route["snapshot_time"], now.isoformat())
                    self.assertEqual([d["code"] for d in route["deferred"]], ["EX16"])
                    self.assertIn("空腹", route["deferred"][0]["reasons"][0])
                    steps = {s["code"]: s for s in route["steps"]}
                    self.assertLess(steps["EX34"]["start_at"], 120)
                    self.assertGreaterEqual(steps["EX20"]["start_at"], steps["EX30"]["finish_at"] + 10)
                    page = build_tickets_payload("P001")
                    rows = {item["code"]: item for item in page["exams"]}
                    self.assertEqual(rows["EX34"]["ticket_blockers"], [])
                    self.assertEqual(rows["EX34"]["route_notes"], [])
                    self.assertIn("空腹", rows["EX16"]["ticket_blockers"][0])
                    self.assertEqual(rows["EX20"]["requires_open"], ["EX30"])
                    self.assertEqual(rows["EX34"]["call_eta"], 5)
                    self.assertEqual(rows["EX24"]["group"], "imaging")
                    # 推荐与取号页各自只取一次时钟与队列快照。
                    self.assertEqual(clock.call_count, 2)
                    self.assertEqual([call.args for call in snapshot.call_args_list], [(now,), (now,)])

                    with self.assertRaisesRegex(ValueError, "空腹"):
                        prescriptions.take_tickets("P001", ["EX34", "EX16"], mode="custom")
                    upstream.assert_not_called()
                    prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
                    imaging_result = prescriptions.take_tickets("P001", ["EX24"], group="imaging")
                    self.assertEqual([row["code"] for row in imaging_result["issued"]], ["EX24"])
                    upstream.assert_not_called()
                    selected = ["EX34", "EX16"]
                    result = prescriptions.take_tickets("P001", selected, mode="custom", group="routine")
                    self.assertEqual([row["code"] for row in result["issued"]], selected)
                    updated = build_recommend_payload({"patient_id": "P001"})
                    self.assertTrue(updated["feasible"])
                    self.assertEqual(updated["deferred"], [])
                    self.assertEqual(updated["order"][:len(selected)], selected)
                    self.assertEqual(upstream.call_count, len(selected))

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_opening_hours_gate_recommendation_and_booking(self):
        prescriptions.issue("P001", ["EX24", "EX34"], appointments={"EX24": "2099-11-01T10:00"})
        opening = datetime(2026, 11, 30, 10)
        closed = datetime(2026, 11, 30, 14, 27)
        with patch.object(data_source, "planning_now", side_effect=[opening, closed, closed]) as clock, \
             patch.object(data_source, "get_snapshot", return_value=self.queues) as snapshot, \
             patch.object(data_source, "take_ticket") as upstream:
            morning = build_recommend_payload({"patient_id": "P001"})
            self.assertEqual(morning["snapshot_time"], opening.isoformat())
            self.assertTrue(morning["feasible"])
            afternoon = build_tickets_payload("P001")
            self.assertEqual(afternoon["snapshot_time"], closed.isoformat())
            self.assertEqual(afternoon["recommended_order"], ["EX34"])
            row = next(item for item in afternoon["exams"] if item["code"] == "EX34")
            self.assertIn("时间窗", row["ticket_blockers"][0])
            self.assertIn("时间窗", row["route_notes"][0])
            with self.assertRaisesRegex(ValueError, "肺功能.*时间窗"):
                prescriptions.take_tickets("P001", ["EX34"])
            self.assertEqual(clock.call_count, 3)
            self.assertEqual([call.args[0] for call in snapshot.call_args_list], [opening, closed, closed])
            upstream.assert_not_called()
