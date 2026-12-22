"""医嘱和取号入口的前置检查校验。"""

from unittest import TestCase
from unittest.mock import patch

from backend.app import data_source, prescriptions


class PrescriptionPrerequisiteTests(TestCase):
    def setUp(self):
        prescriptions.reset()
        self.addCleanup(prescriptions.reset)

    def test_issue_rejects_missing_ecg_and_keeps_existing_prescription(self):
        valid = prescriptions.issue("P001", ["EX01", "EX20", "EX30"], dept_code="peds_med")

        with self.assertRaisesRegex(ValueError, "缺少前置检查.*心电图"):
            prescriptions.issue("P001", ["EX01", "EX20"], dept_code="peds_med")

        self.assertIs(prescriptions.get_by_patient("P001"), valid)

    def test_issue_accepts_legacy_ecg_and_an_absent_order_only_project(self):
        rx = prescriptions.issue("P001", ["EX20", "ECG", "EX05"], dept_code="peds_med")
        self.assertEqual(rx.items, ["EX20", "ECG", "EX05"])

    def test_stale_prescription_blocks_ticket_batch_before_calling_upstream(self):
        rx = prescriptions.issue("P001", ["EX01", "EX30", "EX20"], dept_code="peds_med")
        with patch.object(data_source, "take_ticket", return_value={"ok": True, "ticket": 7}) as upstream:
            prescriptions.take_tickets("P001", ["EX30"])
            rx.items.remove("EX30")  # 模拟升级前已有的缺项医嘱及残留号码。
            upstream.reset_mock()

            with self.assertRaisesRegex(ValueError, "缺少前置检查.*心电图"):
                prescriptions.take_tickets("P001", ["EX01", "EX20"])

            upstream.assert_not_called()
        self.assertEqual(prescriptions.get_patient("P001")["tickets"], {"EX30": 7})
