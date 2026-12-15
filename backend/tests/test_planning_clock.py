"""实时推荐、取号及可复现演示使用一致的规划时钟。"""

from datetime import datetime, time
from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions, rules
from backend.app.models import DepartmentState
from backend.app.server import build_recommend_payload, build_tickets_payload


class PlanningClockTests(TestCase):
    def setUp(self):
        self.queues = {
            dept["name"]: DepartmentState(dept["name"], 0, 0)
            for dept in rules.DEPARTMENTS
        }

    def test_planning_clock_reads_local_time_or_fixed_demo_minute(self):
        current = datetime(2026, 11, 30, 14, 27, 59, 231000)
        with patch.object(data_source, "datetime", wraps=datetime) as clock:
            clock.now.return_value = current
            with patch.object(data_source, "DEMO_TIME", None):
                self.assertEqual(data_source.planning_now(), current)
            with patch.object(data_source, "DEMO_TIME", time(9, 5)):
                self.assertEqual(data_source.planning_now(), datetime(2026, 11, 30, 9, 5))

    def test_same_order_closes_between_requests_and_whole_ticket_page_shares_one_snapshot(self):
        prescriptions.reset()
        self.addCleanup(prescriptions.reset)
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
