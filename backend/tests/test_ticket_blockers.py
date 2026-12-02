from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions, rules
from backend.app.models import DepartmentState, TimeWindow
from backend.app.server import build_recommend_payload, build_tickets_payload


class TicketBlockerTests(TestCase):
    def setUp(self):
        prescriptions.reset()
        self.addCleanup(prescriptions.reset)
        clock = patch.object(data_source, "planning_now", return_value=data_source.SNAPSHOT_TIME)
        clock.start()
        self.addCleanup(clock.stop)
        self.queues = {
            dept["name"]: DepartmentState(dept["name"], 0, 0, serving_no=20,
                                          service_minutes=5, next_ticket=21)
            for dept in rules.DEPARTMENTS
        }
        snapshot = patch.object(data_source, "get_snapshot", return_value=self.queues)
        snapshot.start()
        self.addCleanup(snapshot.stop)
        ticket = patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 21})
        self.upstream = ticket.start()
        self.addCleanup(ticket.stop)

    def test_preparation_and_external_record_gate_only_affected_items(self):
        items = ["EX01", "EX15", "EX19", "EX38", "EX24"]
        prescriptions.issue("P001", items, states={"S01": False})
        rows = {row["code"]: row for row in build_tickets_payload("P001")["exams"]}
        for code, reason in [("EX15", "空腹"), ("EX19", "膀胱充盈"), ("EX38", "散瞳滴药")]:
            self.assertIn(reason, rows[code]["ticket_blockers"][0])
            with self.assertRaisesRegex(ValueError, reason):
                prescriptions.take_tickets("P001", ["EX01", code])
        self.upstream.assert_not_called()
        free_order = prescriptions.take_tickets("P001", ["EX24", "EX01"])
        self.assertEqual([row["code"] for row in free_order["issued"]], ["EX24", "EX01"])

        rx = prescriptions.issue("P001", items, states={"S01": True, "S02": True}, confirmed=["D07"])
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        recovered = prescriptions.take_tickets("P001", ["EX19", "EX15", "EX38"])
        self.assertEqual(set(recovered["tickets"]), set(items))

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_expired_window_precedes_preparation_and_no_partial_tickets(self):
        prescriptions.issue("P001", ["EX01", "EX15", "EX34"])
        with patch.object(data_source, "planning_now", return_value=datetime(2026, 10, 31, 11, 0, 0, 1)):
            with self.assertRaisesRegex(ValueError, "^「肺功能」已超过当天开放时间窗") as cm:
                prescriptions.take_tickets("P001", ["EX01", "EX15", "EX34"])
        self.assertIn("空腹", str(cm.exception))
        self.upstream.assert_not_called()

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_batch_ticket_numbers_change_window_feasibility(self):
        rx = prescriptions.issue("P001", ["EX17", "EX16"])
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        # 下一号恰好赶上 11:30，而同一批的再下一号要 11:35 才能叫到。
        with patch.object(data_source, "planning_now", return_value=datetime(2026, 10, 31, 11, 25)):
            rows = build_tickets_payload("P001")["exams"]
            self.assertTrue(all(not row["ticket_blockers"] for row in rows))
            with self.assertRaisesRegex(ValueError, "全腹部超声.*预计叫到时已超过当天开放时间窗"):
                prescriptions.take_tickets("P001", ["EX17", "EX16"])
            self.upstream.assert_not_called()
            result = prescriptions.take_tickets("P001", ["EX16", "EX17"])
            self.assertEqual([row["code"] for row in result["issued"]], ["EX16", "EX17"])

    def test_configured_mutex_does_not_block_unrelated_items(self):
        prescriptions.issue("P001", ["EX01", "EX24", "EX25"])
        with patch.object(rules, "mutex_pairs", return_value=[("EX24", "EX25", "须确认影像项目")]):
            with self.assertRaisesRegex(ValueError, "互斥"):
                prescriptions.take_tickets("P001", ["EX01", "EX24"])
            self.upstream.assert_not_called()
            self.assertEqual(len(prescriptions.take_tickets("P001", ["EX01"])["issued"]), 1)

    def test_ticketed_prerequisite_requires_its_current_preparation(self):
        items = ["EX15", "EX18", "EX01"]
        rx = prescriptions.issue("P001", items, states={"S01": True, "S02": True})
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        prescriptions.take_tickets("P001", ["EX15"])
        prescriptions.issue("P001", items, states={"S02": True})
        self.upstream.reset_mock()

        rows = {row["code"]: row for row in build_tickets_payload("P001")["exams"]}
        self.assertTrue(rows["EX15"]["taken"])
        self.assertIn("空腹", rows["EX18"]["ticket_blockers"][0])
        with self.assertRaisesRegex(ValueError, "肝胆超声.*空腹") as cm:
            prescriptions.take_tickets("P001", ["EX01", "EX18"])
        self.assertEqual(str(cm.exception), rows["EX18"]["ticket_blockers"][0])
        self.upstream.assert_not_called()

        rx = prescriptions.issue("P001", items, states={"S01": True, "S02": True})
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        rows = {row["code"]: row for row in build_tickets_payload("P001")["exams"]}
        self.assertFalse(rows["EX18"]["ticket_blockers"])
        result = prescriptions.take_tickets("P001", ["EX18"])
        self.assertEqual([row["code"] for row in result["issued"]], ["EX18"])

    @patch.object(rules, "ENFORCE_OPENING_HOURS", True)
    def test_predicted_new_ticket_miss_does_not_propagate_or_apply_to_existing_number(self):
        rx = prescriptions.issue("P001", ["EX15", "EX18"], states={"S01": True, "S02": True})
        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        catalog = rules.build_catalog()
        window = TimeWindow("TEST", "EX15", 8 * 60, 9 * 60 + 7)
        now = datetime(2026, 10, 31, 9, 5)
        with patch.object(rules, "build_windows", return_value=[window]):
            reasons = prescriptions.ticket_blockers(rx, catalog, self.queues, now=now)
        self.assertIn("预计叫到时", reasons["EX15"][0])
        self.assertNotIn("EX18", reasons)

        prescriptions.take_tickets("P001", ["EX15"])
        with patch.object(rules, "build_windows", return_value=[window]):
            reasons = prescriptions.ticket_blockers(rx, catalog, self.queues, now=now)
        self.assertEqual(reasons, {})

    def test_concurrent_retries_issue_only_one_ticket(self):
        prescriptions.issue("P001", ["EX01"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: prescriptions.take_tickets("P001", ["EX01"]), range(2)))
        self.assertEqual(sorted(len(result["issued"]) for result in results), [0, 1])
        self.upstream.assert_called_once()

    def test_patient_confirmation_controls_booking_and_route_on_current_prescription(self):
        rx = prescriptions.issue("P001", ["EX15", "EX16", "EX19", "EX24"], states={"S01": True})
        for answer, reason in [(None, "请先在患者端确认"), (False, "您已选择未空腹")]:
            prescriptions.set_patient_fasting("P001", rx.prescription_id, answer)
            self.assertIs(prescriptions.get_patient("P001")["prescription"]["patient_fasting"], answer)
            with self.assertRaisesRegex(ValueError, reason):
                prescriptions.take_tickets("P001", ["EX24", "EX15", "EX16"])
            self.upstream.assert_not_called()
            plan = build_recommend_payload({"patient_id": "P001", "patient_fasting": True})
            self.assertEqual([step["code"] for step in plan["steps"]], ["EX24"])
            for row in plan["deferred"]:
                if row["code"] in {"EX15", "EX16"}:
                    self.assertIn(reason, row["reasons"][0])

        prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        plan = build_recommend_payload({"patient_id": "P001"})
        self.assertEqual({row["code"] for row in plan["deferred"]}, {"EX19"})
        result = prescriptions.take_tickets("P001", ["EX16", "EX15"])
        self.assertEqual([row["code"] for row in result["issued"]], ["EX16", "EX15"])

        prescriptions.set_patient_fasting("P001", rx.prescription_id, None)
        withdrawn = build_recommend_payload({"patient_id": "P001"})
        self.assertCountEqual([row["code"] for row in withdrawn["deferred"]], ["EX15", "EX16", "EX19"])
        self.assertEqual(prescriptions.get_patient("P001")["tickets"], result["tickets"])

    def test_patient_fasting_cannot_override_doctor_or_update_another_order(self):
        rx = prescriptions.issue("P001", ["EX15"], states={"S01": False})
        with self.assertRaisesRegex(ValueError, "医生"):
            prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        with self.assertRaisesRegex(ValueError, "医生"):
            prescriptions.take_tickets("P001", ["EX15"])
        with self.assertRaisesRegex(ValueError, "医嘱已变更"):
            prescriptions.set_patient_fasting("P002", rx.prescription_id, True)
        current = prescriptions.issue("P001", ["EX15"])
        with self.assertRaisesRegex(ValueError, "医嘱已变更"):
            prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        with self.assertRaisesRegex(ValueError, "有效"):
            prescriptions.set_patient_fasting("P001", current.prescription_id, 1)
        self.assertIsNone(current.patient_fasting)
        prescriptions.set_patient_fasting("P001", current.prescription_id, True)
        self.assertEqual(current.states, {})
        self.assertTrue(build_recommend_payload({"patient_id": "P001"})["feasible"])
