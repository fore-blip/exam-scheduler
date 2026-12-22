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
            for dept in rules.EXECUTION_DEPARTMENTS
        }
        snapshot = patch.object(data_source, "get_snapshot", return_value=self.queues)
        snapshot.start()
        self.addCleanup(snapshot.stop)
        ticket = patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 21})
        self.upstream = ticket.start()
        self.addCleanup(ticket.stop)

    def test_preparation_and_external_record_gate_only_affected_items(self):
        items = ["EX01", "EX15", "EX19", "EX38", "EX24"]
        prescriptions.issue("P001", items, states={"S01": False}, appointments={"EX24": "2026-11-01T10:00"})
        rows = {row["code"]: row for row in build_tickets_payload("P001")["exams"]}
        for code, reason in [("EX15", "空腹"), ("EX19", "膀胱充盈"), ("EX38", "散瞳滴药")]:
            self.assertIn(reason, rows[code]["ticket_blockers"][0])
            with self.assertRaisesRegex(ValueError, reason):
                prescriptions.take_tickets("P001", ["EX01", code])
        self.upstream.assert_not_called()
        with self.assertRaisesRegex(ValueError, "分别"):
            prescriptions.take_tickets("P001", ["EX24", "EX01"])
        self.upstream.assert_not_called()
        for group, code in [("imaging", "EX24"), ("routine", "EX01")]:
            free_order = prescriptions.take_tickets(
                "P001", [code], group=group,
            )
            self.assertEqual([row["code"] for row in free_order["issued"]], [code])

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
        rx = prescriptions.issue("P001", ["EX17", "EX16"], states={"S01": True})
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
        prescriptions.issue("P001", ["EX01", "EX24", "EX25"],
                            appointments=dict.fromkeys(["EX24", "EX25"], "2026-11-01T10:00"))
        with patch.object(rules, "mutex_pairs", return_value=[("EX24", "EX25", "须确认影像项目")]):
            with self.assertRaisesRegex(ValueError, "互斥"):
                prescriptions.take_tickets("P001", ["EX24"], group="imaging")
            self.upstream.assert_not_called()
            self.assertEqual(len(prescriptions.take_tickets("P001", ["EX01"])["issued"]), 1)

    def test_scoped_prescriptions_keep_other_group_and_its_confirmations(self):
        prescriptions.issue("P001", ["EX15", "EX38"], group="routine", states={"S01": True}, confirmed=["D07"])
        rx = prescriptions.issue("P001", ["EX24", "EX25", "EX28"], group="imaging",
                                 appointments=dict.fromkeys(["EX24", "EX25", "EX28"], "2026-11-01T10:00"))
        self.assertCountEqual(rx.items, ["EX15", "EX38", "EX24", "EX25", "EX28"])
        self.assertTrue(rx.states["S01"])
        self.assertEqual(rx.confirmed_prerequisites, ["D07"])
        with self.assertRaisesRegex(ValueError, "分别"):
            prescriptions.issue("P001", ["EX01", "EX24"], group="routine")
        updated = prescriptions.issue("P001", ["EX01"], group="routine")
        self.assertCountEqual(updated.items, ["EX01", "EX24", "EX25", "EX28"])
        with self.assertRaisesRegex(ValueError, "分别"):
            prescriptions.take_tickets("P001", ["EX24"], group="routine")
        self.upstream.assert_not_called()

    def test_imaging_appointments_use_independent_modality_and_time_slot_queues(self):
        codes = ["EX24", "EX25", "EX27"]
        start = "2026-11-01T10:00"
        later = "2026-11-01T12:00"
        with self.assertRaisesRegex(ValueError, "预约开始时间"):
            prescriptions.issue("P001", codes, appointments={"EX24": start})
        for invalid in ("08:00", "10:30", "16:00"):
            with self.assertRaisesRegex(ValueError, "预约档位"):
                prescriptions.issue("P001", ["EX24"], appointments={"EX24": f"2026-11-01T{invalid}"})
        self.assertEqual(prescriptions.imaging_queue_snapshot(data_source.SNAPSHOT_TIME), [])
        for patient in ("P001", "P002", "P003"):
            prescriptions.issue(patient, codes, group="imaging", appointments=dict.fromkeys(codes, start))
        prescriptions.issue("P003", ["EX25"], group="imaging", appointments={"EX25": later})
        prescriptions.issue("P001", ["EX01"], group="routine")
        queues = prescriptions.imaging_queue_snapshot(data_source.SNAPSHOT_TIME)
        self.assertEqual(sum(q["reserved_count"] for q in queues), 7)
        self.assertFalse(any(q["issued_count"] for q in queues))
        with self.assertRaisesRegex(ValueError, "患者不能修改"):
            prescriptions.take_tickets("P001", ["EX24"], appointments={"EX24": later})
        with patch.object(data_source, "planning_now", return_value=datetime(2026, 11, 1, 12)):
            with self.assertRaisesRegex(ValueError, "预约时段已结束"):
                prescriptions.take_tickets("P001", ["EX24"])
            with self.assertRaisesRegex(ValueError, "预约时段已结束"):
                prescriptions.issue("P004", ["EX24"], appointments={"EX24": start})
        with patch.object(data_source, "planning_now", return_value=datetime(2026, 11, 1, 9, 5)):
            first = prescriptions.take_tickets("P001", codes)
            self.assertEqual(first["tickets"], dict.fromkeys(codes, 1))
            with self.assertRaisesRegex(ValueError, "已挂号"):
                prescriptions.issue("P001", codes, appointments={"EX24": later})
            second = prescriptions.take_tickets("P002", ["EX25"])
            third = prescriptions.take_tickets("P003", ["EX25"])
            self.assertEqual(second["tickets"]["EX25"], 2)
            self.assertEqual(third["tickets"]["EX25"], 1)
            rows = {exam["code"]: exam for exam in build_tickets_payload("P002")["exams"]}
            self.assertEqual(rows["EX25"]["appointment_queue"]["slot_start"], start)
            self.assertEqual(rows["EX25"]["appointment_queue"]["slot_end"], "2026-11-01T12:00")
            self.assertIsNone(rows["EX25"]["serving_no"])
            snapshot = prescriptions.imaging_queue_snapshot(datetime(2026, 11, 1, 12))
            ct = [queue for queue in snapshot if queue["modality"] == "CT"]
            self.assertEqual([(row["issued_count"], row["patient_count"], row["status"]) for row in ct],
                             [(2, 2, "closed"), (1, 1, "active")])
            self.assertEqual([(row["patient_id"], row["ticket"]) for row in ct[0]["bookings"]],
                             [("P001", 1), ("P002", 2)])
            self.assertEqual(prescriptions.imaging_queue_snapshot(
                datetime(2026, 11, 1, 12), day=datetime(2026, 11, 2).date(),
            ), [])
        self.upstream.assert_not_called()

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
        rx = prescriptions.issue("P001", ["EX15", "EX16", "EX19", "EX01"], states={"S01": True})
        for answer, reason in [(None, "请先在患者端确认"), (False, "您已选择未空腹")]:
            prescriptions.set_patient_fasting("P001", rx.prescription_id, answer)
            self.assertIs(prescriptions.get_patient("P001")["prescription"]["patient_fasting"], answer)
            with self.assertRaisesRegex(ValueError, reason):
                prescriptions.take_tickets("P001", ["EX01", "EX15", "EX16"])
            self.upstream.assert_not_called()
            plan = build_recommend_payload({"patient_id": "P001", "patient_fasting": True})
            self.assertEqual([step["code"] for step in plan["steps"]], ["EX01"])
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
        current = prescriptions.issue("P001", ["EX15"], states={"S01": True})
        with self.assertRaisesRegex(ValueError, "医嘱已变更"):
            prescriptions.set_patient_fasting("P001", rx.prescription_id, True)
        with self.assertRaisesRegex(ValueError, "有效"):
            prescriptions.set_patient_fasting("P001", current.prescription_id, 1)
        self.assertIsNone(current.patient_fasting)
        prescriptions.set_patient_fasting("P001", current.prescription_id, True)
        self.assertEqual(current.states, {"S01": True})
        self.assertTrue(build_recommend_payload({"patient_id": "P001"})["feasible"])
