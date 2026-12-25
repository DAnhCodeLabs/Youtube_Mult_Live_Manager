from __future__ import annotations

import re
import unittest
from unittest.mock import patch

from backend.notifications import (ACTIONS, format_connection_test, format_engine_restart, format_lifecycle_notification,
                                   format_operational_notification, plain_text)

ALLOWED_TAGS = re.compile(r"</?(?:b|i)>")


def assert_valid_html(test: unittest.TestCase, text: str) -> None:
    """Only <b>/<i> tags, balanced, and every other '<' or '&' escaped (Telegram HTML rules)."""
    stripped = ALLOWED_TAGS.sub("", text)
    test.assertNotIn("<", stripped)
    test.assertIsNone(re.search(r"&(?!amp;|lt;|gt;|quot;|#x27;)", stripped))
    for tag in ("b", "i"):
        test.assertEqual(text.count(f"<{tag}>"), text.count(f"</{tag}>"))


class NotificationFormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict("os.environ", {"COMPUTERNAME": "VPS-01"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def payload(self, kind: str, retry_count: int = 0) -> dict:
        return {
            "type": kind,
            "streamUid": "uid-1",
            "sessionId": "session-1",
            "name": "Livestream A",
            "run247": False,
            "duration": "02:39:29.123",
            "retryCount": retry_count,
            "occurredAt": "2026-08-25T10:11:12.123",
            "scheduleAt": "2026-08-25T10:00:00",
            "plannedEndAt": "2026-08-25T12:39:29.123",
            "retryAt": "2026-08-25T10:11:17.123",
            "downtimeMs": 3_400,
            "totalDowntimeMs": 3_400,
            "wallDeviationMs": 2_625,
            "mediaSentMs": 9_569_123,
            "mediaTargetMs": 9_569_123,
            "errorClass": "NETWORK_CONNECTION_RESET",
        }

    def test_every_lifecycle_message_follows_the_compact_layout(self) -> None:
        for kind in ("scheduled", "started", "retrying", "recovered", "cancelled", "stopped", "completed",
                     "completed_degraded", "failed"):
            with self.subTest(kind=kind):
                notification = format_lifecycle_notification(self.payload(kind, 1))
                self.assertIsNotNone(notification)
                lines = notification.text.splitlines()  # type: ignore[union-attr]
                self.assertIn("Livestream A", lines[0])
                self.assertTrue(lines[0].split(" ", 1)[1].startswith("<b>"))
                self.assertEqual(lines[-1], "<i>LiveSolis · VPS-01 · 10:11:12 25/08</i>")
                self.assertLessEqual(len(lines), 5)
                assert_valid_html(self, notification.text)  # type: ignore[union-attr]

    def test_names_and_reasons_are_escaped_for_telegram_html(self) -> None:
        payload = {**self.payload("failed"), "name": "Lo-fi <Night> & Rain", "errorClass": None, "reason": "bad <tag> & more"}
        text = format_lifecycle_notification(payload).text  # type: ignore[union-attr]
        self.assertIn("Lo-fi &lt;Night&gt; &amp; Rain", text)
        self.assertIn("bad &lt;tag&gt; &amp; more", text)
        assert_valid_html(self, text)
        self.assertIn("Lo-fi <Night> & Rain", plain_text(text))

    def test_failures_always_tell_the_operator_what_to_do(self) -> None:
        for error_class, action in ACTIONS.items():
            text = format_lifecycle_notification({**self.payload("failed"), "errorClass": error_class}).text  # type: ignore[union-attr]
            self.assertIn(f"👉 {action}", text)
        unknown = format_lifecycle_notification({**self.payload("failed"), "errorClass": "SOMETHING"}).text  # type: ignore[union-attr]
        self.assertIn("👉 Mở Thông số máy → Mở thư mục log", unknown)
        degraded = format_lifecycle_notification(self.payload("completed_degraded")).text  # type: ignore[union-attr]
        self.assertIn("👉 Kiểm tra video trên YouTube Studio", degraded)

    def test_retry_noise_is_reduced_but_milestones_are_kept(self) -> None:
        self.assertIsNotNone(format_lifecycle_notification(self.payload("retrying", 1)))
        self.assertIsNone(format_lifecycle_notification(self.payload("retrying", 2)))
        self.assertIsNone(format_lifecycle_notification(self.payload("retrying", 4)))
        self.assertIsNotNone(format_lifecycle_notification(self.payload("retrying", 10)))

    def test_recovery_and_completion_are_immediately_readable(self) -> None:
        recovered = format_lifecycle_notification({**self.payload("recovered", 2), "totalDowntimeMs": 65_000})
        completed = format_lifecycle_notification(self.payload("completed"))
        self.assertIn("Gián đoạn: <b>3,4 giây</b> · sau 2 lần thử", recovered.text)  # type: ignore[union-attr]
        self.assertIn("Tổng gián đoạn phiên: 00:01:05", recovered.text)  # type: ignore[union-attr]
        self.assertIn("Đã phát: <b>02:39:29</b> · lệch giờ +2,6 giây", completed.text)  # type: ignore[union-attr]
        started = format_lifecycle_notification(self.payload("started")).text  # type: ignore[union-attr]
        self.assertIn("Chế độ: Lặp 02:39:29.123", started)
        self.assertIn("Kết thúc dự kiến: <b>12:39:29 · 25/08</b>", started)
        forever = format_lifecycle_notification({**self.payload("started"), "run247": True}).text  # type: ignore[union-attr]
        self.assertIn("Chạy tới khi bấm Dừng", forever)

    def test_recovered_dedupe_key_changes_for_later_outage(self) -> None:
        first = format_lifecycle_notification(self.payload("recovered", 1))
        second = format_lifecycle_notification(self.payload("recovered", 2))
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first.key, second.key)  # type: ignore[union-attr]

    def test_once_completion_describes_eof_without_legacy_duration_or_deviation(self) -> None:
        payload = {**self.payload("completed"), "playbackMode": "once", "duration": "00:00:00", "sourceDurationMs": 600_000}
        notification = format_lifecycle_notification(payload)
        self.assertIn("Đã phát hết video: <b>00:10:00</b>", notification.text)
        self.assertNotIn("lệch giờ", notification.text)
        self.assertIn("Phát một lượt (00:10:00)",
                      format_lifecycle_notification({**payload, "type": "started"}).text)  # type: ignore[union-attr]

    def test_technical_and_lifecycle_logs_do_not_duplicate_notifications(self) -> None:
        base = {"level": "ERROR", "timestamp": "10:00:00", "message": "failure"}
        self.assertIsNone(format_operational_notification({**base, "category": "technical"}))
        self.assertIsNone(format_operational_notification({**base, "category": "lifecycle"}))
        self.assertIsNotNone(format_operational_notification({**base, "category": "operations"}))

    def test_operational_and_service_messages_share_the_layout(self) -> None:
        alert = format_operational_notification({"level": "ERROR", "category": "downloads", "timestamp": "1",
                                                 "message": "Ocean <Sunset>: tải Google Drive thất bại"})
        lines = alert.text.splitlines()  # type: ignore[union-attr]
        self.assertEqual(lines[0], "❌ <b>Lỗi hệ thống</b> · Ocean &lt;Sunset&gt;")
        self.assertEqual(lines[1], "Tải Google Drive thất bại")
        warning = format_operational_notification({"level": "WARN", "category": "operations", "timestamp": "1", "message": "RAM cao"})
        self.assertTrue(warning.text.startswith("⚠️ <b>Cảnh báo hệ thống</b>\nRAM cao"))  # type: ignore[union-attr]
        for text in (format_engine_restart("heartbeat <stale>"), format_connection_test()):
            assert_valid_html(self, text)
            self.assertIn("LiveSolis · VPS-01", text.splitlines()[-1])
        self.assertIn("heartbeat &lt;stale&gt;", format_engine_restart("heartbeat <stale>"))


if __name__ == "__main__":
    unittest.main()
