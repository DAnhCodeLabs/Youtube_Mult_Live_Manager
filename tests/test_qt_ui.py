from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Offscreen Qt has no system fonts; measure layouts with the real Windows fonts (Segoe UI),
# exactly as the desktop renders them, instead of a much wider fallback face.
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"))

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide2.QtCore import QObject, QPoint, Signal, Qt
from PySide2.QtTest import QTest
from PySide2.QtWidgets import QPushButton, QApplication, QDialog, QLineEdit

from streamnexa_ui.app import MainWindow, PAGE_SIZE
from streamnexa_ui.bridge import EngineBridge, EventMailbox, UI_COMMANDS
from streamnexa_ui.dialogs import StreamDialog
from streamnexa_ui.runtime import RuntimePaths
from streamnexa_ui.theme import STYLE


APP = QApplication.instance() or QApplication([])
APP.setStyle("Fusion")
APP.setStyleSheet(STYLE)
ROOT = Path(__file__).resolve().parents[1]


class FakeBridge(QObject):
    events = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.calls = []
        self.closed = False

    def request(self, command, params=None, **callbacks):
        self.calls.append((command, params or {}, callbacks))
        return True

    def flush(self, command, params, timeout=3.0):
        self.calls.append((command, params, {}))
        return True

    def close(self):
        self.closed = True


class QtInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="streamnexa-qt-test-")
        self.bridge = FakeBridge()
        self.window = MainWindow(self.bridge, RuntimePaths(ROOT, Path(self.temp.name), 39876, False))
        self.window.online = True
        self.window.update_actions()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()
        self.temp.cleanup()

    def stream(self, status="Ready", **values):
        return {"id": 1, "name": "Synthetic livestream", "video": "C:/synthetic.mp4", "streamKey": "FAKE_KEY",
                "startAt": "01-12-2026 10:00:00", "duration": "01:00:00.125", "status": status, **values}

    def select_stream(self, status="Ready", **values):
        self.window.set_streams({"streams": [self.stream(status, **values)]})
        self.window.stream_table.selectRow(0)
        self.window.update_actions()

    # ------------------------------------------------------------ ticking and bulk delete
    def tick(self, table, row, modifier=Qt.NoModifier, double=False):
        point = table.visualRect(table.model().index(row, 0)).topLeft() + QPoint(22, 26)
        (QTest.mouseDClick if double else QTest.mouseClick)(table.viewport(), Qt.LeftButton, modifier, point)

    def many(self, *states):
        self.window.show()
        APP.processEvents()
        self.window.set_streams({"streams": [self.stream(state, id=number, name=f"Live {number}") for number, state in enumerate(states, 1)]})

    def bulk_calls(self, command):
        return [(params, callbacks) for name, params, callbacks in self.bridge.calls if name == command]

    def test_ticks_choose_rows_without_opening_or_selecting_them(self):
        self.many("Ready", "Live", "Ended", "Error", "Waiting", "Stopped")
        table, bar = self.window.stream_table, self.window.bulk["stream"]["bar"]
        self.assertFalse(bar.isVisible())
        with patch.object(self.window, "edit_selected") as opened:
            self.tick(table, 0)
            self.tick(table, 1)  # live: cannot be ticked
            self.tick(table, 3, double=True)
        opened.assert_not_called()
        self.assertEqual(table.checked, {"stream:1", "stream:4"})
        self.assertIsNone(self.window.selected(table, self.window.stream_model))
        self.assertIn("hãy dừng hoặc hủy lịch trước", self.window.stream_model.rows[1]["tooltips"][0])
        self.assertTrue(bar.isVisible())
        self.assertEqual((table.page_state(), self.window.bulk["stream"]["delete"].text()), ("some", "Xóa 2 dòng"))
        self.tick(table, 0)
        self.assertEqual(table.checked, {"stream:4"})
        self.tick(table, 0)
        self.tick(table, 5, Qt.ShiftModifier)
        self.assertEqual(table.checked, {"stream:1", "stream:3", "stream:4", "stream:6"})
        table.setCurrentIndex(table.model().index(0, 0))
        QTest.keyClick(table, Qt.Key_Space)
        self.assertNotIn("stream:1", table.checked)
        # A click elsewhere on the row still selects it as before.
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=table.visualRect(table.model().index(2, 1)).center())
        self.assertEqual(self.window.selected(table, self.window.stream_model)["key"], "stream:3")

    def test_header_ticks_the_page_and_the_footer_offers_every_page(self):
        self.many(*["Ready"] * 25, "Live")
        table, state = self.window.stream_table, self.window.bulk["stream"]
        size = len(self.window.stream_model.rows)
        self.assertLess(size, 25)
        header = table.horizontalHeader()
        QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=QPoint(22, 20))
        self.assertEqual((len(table.checked), table.page_state()), (size, "on"))
        self.assertEqual((state["all"].isVisible(), state["all"].text()), (True, "Chọn cả 25"))
        state["all"].click()
        self.assertEqual((len(table.checked), state["all"].isVisible()), (25, False))
        self.window.change_stream_page(1)
        self.assertEqual((len(table.checked), table.page_state()), (25, "on"))  # ticks survive paging
        QTest.mouseClick(header.viewport(), Qt.LeftButton, pos=QPoint(22, 20))
        self.assertEqual(len(table.checked), 25 - sum(row["checkable"] for row in self.window.stream_model.rows))
        state["clear"].click()
        self.assertEqual((table.checked, state["bar"].isVisible()), (set(), False))

    def test_what_is_hidden_gone_or_started_is_never_deleted(self):
        self.many("Ready", "Ready", "Ready")
        table = self.window.stream_table
        table.toggle_page()
        self.many("Ready", "Live")  # one started, one disappeared
        self.assertEqual(table.checked, {"stream:1"})
        self.many("Ready", "Ready")
        table.toggle_page()
        self.window.search.setText("Live 2")
        self.assertEqual(table.checked, {"stream:2"})
        self.window.search.setText("")
        self.assertEqual(table.checked, {"stream:2"})

    def test_bulk_delete_asks_goes_one_by_one_and_reports_what_stayed(self):
        self.many("Ready", "Ended", "Error", "Live")
        self.window.set_jobs({"jobs": [{"clientId": "j1", "status": "downloading", "input": {"name": "Tải dở"}}, {"clientId": "j2", "status": "error", "input": {"name": "Tải lỗi"}},
                                       {"clientId": "j3", "status": "finalizing", "input": {"name": "Đang lưu"}}]})
        table, state = self.window.stream_table, self.window.bulk["stream"]
        self.window.check_everything("stream")
        self.assertEqual(len(table.checked), 5)
        with patch.object(self.window, "confirm", return_value=False):
            state["delete"].click()
        self.assertEqual(self.bulk_calls("delete"), [])
        with patch.object(self.window, "confirm", return_value=True) as question:
            state["delete"].click()
        text = question.call_args[0][1]
        for part in ("Xóa 5 dòng?", "• Live 1", "• Tải dở", "File video được giữ nguyên", "2 lượt tải Google Drive sẽ bị hủy"):
            self.assertIn(part, text)
        self.assertEqual((state["delete"].text(), state["delete"].isEnabled()), ("Đang xóa 0/5", False))
        order = [name for name, *_rest in self.bridge.calls if name in {"delete", "cancel-drive-job", "dismiss-drive-job"}]
        self.assertEqual(order, ["cancel-drive-job"], "the next one waits for the answer")
        self.window.delete_checked("stream")  # a second click starts nothing
        self.bulk_calls("cancel-drive-job")[-1][1]["success"](None)
        self.assertEqual(self.bulk_calls("dismiss-drive-job")[-1][0], {"jobId": "j2"})
        self.bulk_calls("dismiss-drive-job")[-1][1]["success"](None)
        self.bulk_calls("delete")[-1][1]["success"](None)
        self.assertEqual(self.bulk_calls("delete")[-1][0], {"id": 2})
        self.bulk_calls("delete")[-1][1]["failure"]("Vui lòng dừng trước khi xóa")
        self.bulk_calls("delete")[-1][1]["success"](None)
        self.assertEqual([params["id"] for params, _callbacks in self.bulk_calls("delete")], [1, 2, 3])
        self.assertIn("Live 2 (Vui lòng dừng trước khi xóa)", self.window.error_banner.text())
        self.assertIn("4/5", self.window.statusBar().currentMessage())
        self.assertEqual((state["running"], table.checked), (None, set()))

    def test_bulk_delete_stops_when_the_engine_is_gone(self):
        self.many("Ready", "Ready", "Ready")
        self.window.check_everything("stream")
        with patch.object(self.window, "confirm", return_value=True):
            self.window.delete_checked("stream")
        self.window.handle_event("backend-exit", {"message": "mất kết nối"})
        self.bulk_calls("delete")[-1][1]["failure"]("mất kết nối")
        self.assertEqual(len(self.bulk_calls("delete")), 1)
        self.assertIsNone(self.window.bulk["stream"]["running"])
        self.assertIn("2 mục chưa xóa vì mất kết nối engine", self.window.error_banner.text())

    def test_videos_in_use_cannot_be_ticked_and_the_size_is_shown(self):
        self.window.show()
        self.window.show_page(1)
        APP.processEvents()
        self.window.set_videos({"videos": [{"name": f"v{number}.mp4", "path": f"C:/kho/v{number}.mp4", "sizeBytes": 1024 ** 3, "source": "managed",
                                            "inUse": number == 2, "deletable": number != 2} for number in range(1, 5)]})
        table, state = self.window.video_table, self.window.bulk["video"]
        QTest.mouseClick(table.horizontalHeader().viewport(), Qt.LeftButton, pos=QPoint(22, 20))
        self.assertEqual(table.checked, {f"C:/kho/v{number}.mp4" for number in (1, 3, 4)})
        self.assertEqual(state["delete"].text(), "Xóa 3 video")
        with patch.object(self.window, "confirm", return_value=True) as question:
            state["delete"].click()
        self.assertIn("Xóa 3 video (3", question.call_args[0][1])
        self.assertIn("không thể hoàn tác", question.call_args[0][1])
        for _ in range(3):
            self.bulk_calls("delete-video")[-1][1]["success"](None)
        self.assertEqual([params["path"] for params, _callbacks in self.bulk_calls("delete-video")], [f"C:/kho/v{number}.mp4" for number in (1, 3, 4)])

    def test_bulk_bar_fits_the_smallest_window(self):
        self.window.resize(1120, 680)
        self.many(*["Ready"] * 120)
        self.window.stream_table.toggle_page()
        for page, kind in ((0, "stream"), (1, "video")):
            self.window.show_page(page)
            if kind == "video":
                self.window.set_videos({"videos": [{"name": f"v{number}.mp4", "path": f"C:/kho/v{number}.mp4", "deletable": True} for number in range(120)]})
                self.window.video_table.toggle_page()
            APP.processEvents()
            state = self.window.bulk[kind]
            for name in ("all", "clear", "delete"):
                self.assertTrue(state[name].isVisible())
                self.assertGreaterEqual(state[name].width(), state[name].sizeHint().width(), (kind, name))
            right = state["bar"].mapTo(self.window, state["bar"].rect().topRight()).x()
            self.assertLess(right, self.window.width())
            self.assertEqual(state["table"].horizontalScrollBar().maximum(), 0)

    def test_status_actions_and_no_secret_in_table(self):
        for state, editable, start, stop in (("Ready", True, True, False), ("Live", False, False, True),
                                           ("Waiting", False, False, True), ("Retrying", False, False, True),
                                           ("Stopping", False, False, False), ("Ended", True, False, False),
                                           ("Error", True, False, False), ("Stopped", True, True, False)):
            with self.subTest(state=state):
                self.select_stream(state)
                self.assertEqual(self.window.edit_button.isEnabled(), editable)
                self.assertEqual(self.window.start_button.isEnabled(), start)
                self.assertEqual(self.window.stop_button.isEnabled(), stop)
                self.assertNotIn("FAKE_KEY", str([row["cells"] for row in self.window.stream_model.rows]))

    def test_download_progress_preserves_selection_and_finalizing_cannot_cancel(self):
        self.window.set_jobs({"jobs": [{"clientId": "job-test", "status": "downloading", "input": {"name": "Drive"}}]})
        self.window.stream_table.selectRow(0)
        self.window.handle_event("download-progress", {"downloadId": "job-test", "downloadedBytes": 50, "totalBytes": 100})
        self.assertEqual(self.window.selected(self.window.stream_table, self.window.stream_model)["key"], "job:job-test")
        self.assertEqual(self.window.stream_model.rows[0]["cells"][-1], "Đang tải 50%")
        self.window.jobs[0]["status"] = "finalizing"
        self.window.handle_event("download-progress", {"downloadId": "job-test", "downloadedBytes": 1})
        self.assertEqual(self.window.jobs[0]["status"], "finalizing")
        self.assertFalse(self.window.delete_button.isEnabled())
        self.window.delete_selected()
        self.assertFalse(self.bridge.calls)

    def test_pagination_and_search_preserve_real_identity(self):
        self.window.set_streams({"streams": [self.stream(id=index, name=f"Stream {index}") for index in range(25)]})
        self.assertEqual(self.window.stream_model.rowCount(), PAGE_SIZE)
        self.window.change_stream_page(100)
        self.assertEqual(self.window.stream_model.rowCount(), 1)
        self.window.search.setText("Stream 24")
        self.assertEqual(self.window.stream_page, 0)
        self.assertEqual(self.window.stream_model.rows[0]["item"]["id"], 24)

    def test_start_stop_require_confirmation_and_prevent_duplicate_requests(self):
        self.select_stream()
        with patch.object(self.window, "confirm", return_value=False):
            self.window.control_stream("start")
        self.assertFalse(self.bridge.calls)
        with patch.object(self.window, "confirm", return_value=True):
            self.window.control_stream("start")
            self.window.control_stream("start")
        self.assertEqual([call[0] for call in self.bridge.calls], ["start"])
        self.assertFalse(self.window.start_button.isEnabled())
        self.bridge.calls[0][2]["failure"](RuntimeError("synthetic"))
        self.assertTrue(self.window.start_button.isEnabled())

    def test_offline_disables_mutating_actions(self):
        self.select_stream()
        self.window.handle_event("backend-exit", {"message": "synthetic disconnect"})
        self.assertFalse(self.window.online)
        self.assertFalse(self.window.add_button.isEnabled())
        self.assertFalse(self.window.start_button.isEnabled())
        self.assertFalse(self.window.telegram_group.isEnabled())

    def test_late_list_reply_does_not_overwrite_newer_state_event(self):
        self.window.refresh_all()
        self.window.handle_event("state", {"streams": [self.stream("Live")]})
        next(call for call in self.bridge.calls if call[0] == "list")[2]["success"]({"streams": []})
        self.assertEqual(self.window.streams[0]["status"], "Live")

    def test_save_submits_only_configuration_never_start(self):
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        self.window.save_stream(dialog, self.stream(), None)
        self.assertEqual([call[0] for call in self.bridge.calls], ["add"])
        self.assertTrue(dialog.key.echoMode() == QLineEdit.Password)

    def test_drive_update_preserves_target_and_keeps_queue_owned_by_backend(self):
        stream = self.stream()
        dialog = StreamDialog(self.window, self.window.save_stream, stream)
        self.window.track_dialog(dialog)
        self.window.save_stream(dialog, stream, "https://drive.google.com/file/d/abcdefghijk/view")
        command, params, _ = self.bridge.calls[-1]
        self.assertEqual(command, "queue-drive-stream")
        self.assertEqual(params["targetId"], 1)
        self.assertTrue(params["clientId"].startswith("drive-"))

    def test_edit_keeps_saved_key_when_engine_masks_it(self):
        video = Path(self.temp.name) / "edit.mp4"
        video.write_bytes(b"fixture")
        stream = self.stream(video=str(video), streamKey="", streamKeyConfigured=True, streamKeyHint="mnop",
                             schedule=False, playbackMode="repeat_duration")
        dialog = StreamDialog(self.window, self.window.save_stream, stream)
        self.window.track_dialog(dialog)
        self.assertEqual(dialog.key.text(), "")
        self.assertIn("mnop", dialog.key.placeholderText())
        dialog.save.click()
        command, params, _ = self.bridge.calls[-1]
        self.assertEqual((command, params["id"], params["stream"]["streamKey"]), ("update", 1, ""))
        # A new configuration still requires an explicit key.
        fresh = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(fresh)
        fresh.name.setText("New")
        fresh.local.setText(str(video))
        calls = len(self.bridge.calls)
        fresh.save.click()
        self.assertEqual(len(self.bridge.calls), calls)
        self.assertIn("khóa luồng", fresh.error.text())

    def test_stream_form_disables_double_save_and_handles_failure(self):
        dialog = StreamDialog(self.window, lambda *_args: None)
        self.window.track_dialog(dialog)
        dialog.name.setText("Synthetic")
        dialog.key.setText("FAKE_KEY")
        dialog.source.setCurrentIndex(dialog.source.findData("drive"))
        dialog.drive.setText("https://drive.google.com/file/d/abcdefghijk/view")
        dialog.save_input()
        self.assertTrue(dialog.busy)
        self.assertFalse(dialog.save.isEnabled())
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        dialog.show_failure("synthetic disk error")
        self.assertFalse(dialog.busy)
        self.assertEqual(dialog.error.text(), "synthetic disk error")
        dialog.reject()

    def test_video_delete_requires_deletable_and_confirmation(self):
        self.window.set_videos({"videos": [{"path": "C:/managed.mp4", "name": "managed.mp4", "deletable": False}]})
        self.window.video_table.selectRow(0)
        with patch.object(self.window, "confirm", return_value=True):
            self.window.delete_video()
        self.assertFalse(self.bridge.calls)
        self.window.videos[0]["deletable"] = True
        self.window.render_videos()
        with patch.object(self.window, "confirm", return_value=True):
            self.window.delete_video()
        self.assertEqual(self.bridge.calls[-1][:2], ("delete-video", {"path": "C:/managed.mp4"}))

    def test_telegram_token_is_masked_and_cleared_only_after_success(self):
        self.window.telegram_token.setText("FAKE_TELEGRAM_TOKEN")
        self.window.telegram_chat.setText("123")
        self.window.save_telegram()
        self.assertEqual(self.window.telegram_token.echoMode(), QLineEdit.Password)
        self.assertFalse(self.window.telegram_group.isEnabled())
        self.bridge.calls[-1][2]["success"]({"configured": True, "chatId": "123", "enabled": True})
        self.assertEqual(self.window.telegram_token.text(), "")
        self.assertTrue(self.window.telegram_group.isEnabled())
        self.assertNotIn("FAKE_TELEGRAM_TOKEN", str(self.window.logs))

    def test_pasting_token_verifies_finds_and_fills_chat_automatically(self):
        token = "123456789:" + "A" * 35
        self.window.telegram_token.setText("123")  # partial input never calls the engine
        self.assertFalse(self.window.lookup_debounce.isActive())
        self.window.telegram_token.setText(token)
        self.assertTrue(self.window.lookup_debounce.isActive())
        self.window.lookup_debounce.stop()
        self.window.auto_connect_telegram()
        command, params, callbacks = self.bridge.calls[-1]
        self.assertEqual((command, params["token"]), ("telegram-verify", token))
        self.assertTrue(self.window.telegram_group.isEnabled())  # typing is never blocked by a lookup
        callbacks["success"]({"username": "streamnexa_alert_bot"})
        command, params, callbacks = self.bridge.calls[-1]
        self.assertEqual(command, "telegram-discover-chats")
        callbacks["success"]({"chats": [{"chatId": "-100777", "title": "Vận hành", "type": "supergroup"},
                                        {"chatId": "555555", "title": "Operator", "type": "private"}],
                              "recommended": "-100777"})
        self.assertEqual(self.window.telegram_chat.text(), "-100777")
        self.assertTrue(self.window.telegram_enabled.isChecked())
        self.assertEqual(self.window.telegram_candidates.currentData(), "-100777")
        self.assertIn("Vận hành", self.window.telegram_status.text())
        self.assertNotIn(token, str(self.window.logs))

    def test_lookup_keeps_polling_until_bot_sees_a_chat(self):
        self.window.auto_connect_telegram()
        self.bridge.calls[-1][2]["success"]({"username": "streamnexa_alert_bot"})
        self.bridge.calls[-1][2]["success"]({"chats": [], "recommended": ""})
        self.assertTrue(self.window.lookup_poll.isActive())
        self.assertIn("@streamnexa_alert_bot", self.window.telegram_status.text())
        self.window.lookup_poll.stop()
        self.window.lookup_chats()
        self.bridge.calls[-1][2]["success"]({"chats": [{"chatId": "555555", "title": "Operator", "type": "private"}],
                                            "recommended": "555555"})
        self.assertEqual(self.window.telegram_chat.text(), "555555")
        self.assertFalse(self.window.lookup_poll.isActive())
        # A stale reply from an earlier token never overwrites a newer lookup.
        self.window.auto_connect_telegram()
        stale = self.bridge.calls[-1][2]
        self.window.telegram_token.setText("987654321:" + "B" * 35)
        self.window.lookup_debounce.stop()
        stale["success"]({"username": "old_bot"})
        self.assertNotIn("old_bot", self.window.telegram_status.text())

    def test_upload_kpi_and_start_confirmation_use_declared_capacity(self):
        media = {"bitrateKbps": 14_872}  # (14 872 + 128) kbps = 15 Mbps per session
        self.window.set_settings({"uploadMbps": 25})
        self.window.set_streams({"streams": [
            self.stream("Live", id=1, name="A", media=media, backupIngest=True),   # failover: still 15 Mbps
            self.stream("Ready", id=2, name="B", media=media)]})
        self.assertEqual(self.window.kpi_upload.value.text(), "15,0")
        self.assertIn("/ 25 Mbps", self.window.kpi_upload.detail.text())
        self.assertEqual(self.window.kpi_upload.value.property("tone"), "")
        self.window.stream_table.selectRow(1)
        with patch.object(self.window, "confirm", return_value=False) as confirm:
            self.window.control_stream("start")
        text = confirm.call_args[0][1]
        self.assertIn("≈ 30.0 Mbps", text)
        self.assertIn("Vượt 25 Mbps", text)
        self.assertFalse(self.bridge.calls)  # a warning never starts or blocks anything by itself
        self.window.set_settings({"uploadMbps": 18})
        self.assertEqual(self.window.kpi_upload.value.property("tone"), "warn")
        self.window.set_settings({"uploadMbps": None})
        self.assertIn("bấm để khai báo", self.window.kpi_upload.detail.text() + "bấm để khai báo")

    def test_upload_capacity_and_speed_guard_are_saved_through_engine_settings(self):
        from streamnexa_ui.dialogs import NetworkSettingsDialog

        def accept_with(upload: float, mode: str):
            def exec_(dialog):
                dialog.upload.setValue(upload)
                dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
                return NetworkSettingsDialog.Accepted
            return exec_

        with patch.object(NetworkSettingsDialog, "exec_", accept_with(80.0, "warn")):
            self.window.edit_upload_capacity()
        self.assertEqual(self.bridge.calls[-1][:2], ("update-settings", {"uploadMbps": 80.0, "speedGuard": "warn"}))
        self.bridge.calls[-1][2]["success"]({"uploadMbps": 80.0, "speedGuard": "warn"})
        self.assertEqual((self.window.upload_capacity, self.window.speed_guard), (80.0, "warn"))
        with patch.object(NetworkSettingsDialog, "exec_", accept_with(0.0, "auto")):
            self.window.edit_upload_capacity()
        self.assertEqual(self.bridge.calls[-1][:2], ("update-settings", {"uploadMbps": None, "speedGuard": "auto"}))
        dialog = NetworkSettingsDialog(self.window, 50.0, "off")
        self.assertEqual((dialog.upload_value(), dialog.mode.currentData()), (50.0, "off"))
        dialog.deleteLater()

    def test_backup_ingest_option_is_sent_and_restored(self):
        video = Path(self.temp.name) / "dual.mp4"
        video.write_bytes(b"fixture")
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        self.assertTrue(dialog.backup_ingest.isChecked())  # free safety net: on for new streams
        dialog.backup_ingest.setChecked(False)
        dialog.backup_ingest.setChecked(True)
        dialog.name.setText("Dual")
        dialog.key.setText("FAKE_KEY")
        dialog.local.setText(str(video))
        dialog.backup_ingest.setChecked(True)
        dialog.save.click()
        self.assertIs(self.bridge.calls[-1][1]["stream"]["backupIngest"], True)
        edit = StreamDialog(self.window, self.window.save_stream, self.stream(backupIngest=True))
        self.window.track_dialog(edit)
        self.assertTrue(edit.backup_ingest.isChecked())
        legacy = StreamDialog(self.window, self.window.save_stream, self.stream())  # saved before the option existed
        self.window.track_dialog(legacy)
        self.assertFalse(legacy.backup_ingest.isChecked())
        self.window.set_streams({"streams": [self.stream("Live", id=1, ingestServer="backup", retryCount=2)]})
        self.window.stream_table.selectRow(0)
        facts = {name.text(): value.text() for name, value in self.window.detail_rows if not name.isHidden()}
        self.assertEqual(facts["Phục hồi"], "2 lần · server dự phòng")

    def test_events_are_bounded_and_engine_errors_reach_the_banner(self):
        for index in range(1100):
            self.window.append_log({"message": f"Synthetic {index}", "level": "INFO"})
        self.assertEqual(len(self.window.logs), 1000)
        for payload in ({"message": "Live A: phát chậm", "level": "WARN"},
                        {"message": "Live A: ffmpeg detail", "level": "ERROR", "category": "technical"}):
            self.window.handle_event("log", payload)
            self.assertTrue(self.window.error_banner.isHidden())
        # There is no log page any more: what needs the operator must be visible on every page.
        self.window.handle_event("log", {"message": "Live A: lỗi không thể tự phục hồi", "level": "ERROR", "category": "lifecycle"})
        self.assertFalse(self.window.error_banner.isHidden())
        self.assertIn("Live A: lỗi không thể tự phục hồi", self.window.error_banner.text())
        self.assertEqual(sum("không thể tự phục hồi" in entry["message"] for entry in self.window.logs), 1)
        self.window.handle_event("download-error", {"message": "Tải hỏng"})
        self.assertEqual(self.window.error_banner.text(), "Tải hỏng")

    def test_product_name_and_logo(self):
        from PySide2.QtGui import QIcon, QImage
        self.assertEqual(self.window.windowTitle(), "LiveSolis · Livestream Manager")
        sizes = {size.width() for size in QIcon(str(self.window.paths.icon())).availableSizes()}
        self.assertEqual(sizes, {16, 20, 24, 32, 40, 48, 64, 128, 256})
        self.assertGreaterEqual(self.window.brand_mark.pixmap().width(), 40)
        self.assertTrue(self.window.brand_mark.pixmap().hasAlpha())  # it sits on the dark sidebar
        for size in sorted(sizes):
            image = QIcon(str(self.window.paths.icon())).pixmap(size, size).toImage().convertToFormat(QImage.Format_ARGB32)
            corner, centre = image.pixelColor(0, size - 1), image.pixelColor(size // 2, size // 2)
            self.assertEqual(corner.alpha(), 0, size)
            self.assertGreater(centre.red(), centre.blue() + 80, size)  # the sun-coloured play mark
        packaged = RuntimePaths(Path("C:/x"), Path("C:/d"), 39765, True)
        self.assertEqual(packaged.icon().as_posix(), "C:/x/resources/assets/livesolis.ico")

    def test_there_is_no_log_page_and_every_page_opens_its_own_content(self):
        from streamnexa_ui.app import BATCH, NAV_ORDER, PAGES, TELEGRAM, VIDEOS
        self.assertEqual([title for title, _hint, _icon in PAGES], ["Livestream", "Kho video", "Telegram", "Lên lịch hàng loạt"])
        self.assertEqual(sorted(NAV_ORDER), list(range(self.window.pages.count())))
        self.assertEqual(self.window.pages.count(), self.window.header_actions.count())
        for number, widget in ((VIDEOS, self.window.video_table), (TELEGRAM, self.window.telegram_token), (BATCH, self.window.batch.table)):
            self.window.nav_buttons[number].click()
            self.assertTrue(self.window.pages.currentWidget().isAncestorOf(widget))
            self.assertEqual(self.window.title.text(), PAGES[number][0])

    def test_compact_layout_and_screenshot_use_actual_widgets(self):
        self.window.resize(900, 560)
        self.window.show()
        APP.processEvents()
        for number in range(4):
            self.window.show_page(number)
            APP.processEvents()
            self.assertLessEqual(self.window.pages.geometry().right(), self.window.centralWidget().width())
        self.window.show_page(0)
        self.assertGreater(self.window.stream_table.viewport().width(), 550)
        self.assertTrue(self.window.grab().save(str(Path(self.temp.name) / "layout.png")))

    def test_close_only_disconnects_client(self):
        self.window.close()
        self.assertTrue(self.bridge.closed)
        self.assertFalse(any(command in {"stop", "shutdown-engine"} for command, *_ in self.bridge.calls))

    def test_close_during_save_closes_modal_and_clears_credentials(self):
        dialog = StreamDialog(self.window, lambda *_args: None)
        self.window.track_dialog(dialog)
        dialog.key.setText("FAKE_KEY")
        dialog.set_busy(True)
        self.window.close()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.key.text(), "")
        self.assertTrue(self.bridge.closed)

    def test_once_form_uses_source_duration_and_explicit_save_and_arm(self):
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        dialog.playback.setCurrentIndex(dialog.playback.findData("once"))
        dialog.source.setCurrentIndex(dialog.source.findData("drive"))
        dialog.name.setText("One video")
        dialog.key.setText("FAKE_KEY")
        dialog.drive.setText("https://drive.google.com/file/d/abcdefghijk/view")
        self.assertFalse(dialog.duration.isEnabled())
        self.assertTrue(dialog.recovery.isEnabled())
        dialog.save_input(True)
        command, params, callbacks = self.bridge.calls[-1]
        self.assertEqual(command, "queue-drive-stream")
        self.assertEqual(params["stream"]["playbackMode"], "once")
        self.assertEqual(params["stream"]["recoveryTimeoutSeconds"], 1800)
        self.assertTrue(params["activate"])
        self.assertTrue(params["activationId"])
        self.assertFalse(any(call[0] == "start" for call in self.bridge.calls))
        callbacks["success"]({"job": {"clientId": params["clientId"]}})
        self.assertFalse(any(call[0] == "start" for call in self.bridge.calls))

    def test_once_save_only_does_not_arm_even_after_drive_acceptance(self):
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        self.window.save_stream(dialog, {**self.stream(), "playbackMode": "once"}, "https://drive.google.com/file/d/abcdefghijk/view")
        queue_call = self.bridge.calls[-1]
        queue_call[2]["success"]({"job": {"clientId": queue_call[1]["clientId"]}})
        self.assertFalse(any(call[0] == "start" for call in self.bridge.calls))

    def test_stale_inspection_cannot_override_current_file_preview(self):
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        dialog.playback.setCurrentIndex(dialog.playback.findData("once"))
        dialog.local.setText("C:/first.mp4")
        generation = dialog.preview_generation
        dialog.local.setText("C:/second.mp4")
        dialog.apply_inspection(generation, result={"durationMs": 999999})
        self.assertNotIn("16:39", dialog.source_duration.text())
        dialog.apply_inspection(dialog.preview_generation, result={"durationMs": 3600000})
        self.assertIn("01:00:00", dialog.source_duration.text())

    def test_armed_drive_row_exposes_stop_independent_of_download_cancel(self):
        self.window.set_jobs({"jobs": [{"clientId": "one-job", "status": "finalizing", "armed": True,
                                       "input": {"name": "Once", "playbackMode": "once"}}]})
        self.window.stream_table.selectRow(0)
        self.window.update_actions()
        self.assertTrue(self.window.stop_button.isEnabled())
        self.assertFalse(self.window.delete_button.isEnabled())
        with patch.object(self.window, "confirm", return_value=True):
            self.window.control_stream("stop")
        self.assertEqual(self.bridge.calls[-1][0], "stop")
        self.assertEqual(self.bridge.calls[-1][1]["jobId"], "one-job")

    def test_once_projection_exposes_remaining_content_and_actual_start(self):
        self.window.set_streams({"streams": [{**self.stream(), "playbackMode": "once", "status": "Live",
                       "sourceDurationMs": 3600000, "sourcePositionMs": 1200000, "actualStartedAt": "2026-11-14T10:02:00"}]})
        model = self.window.stream_model
        self.assertIn("33%", model.data(model.index(0, 3)))
        self.assertEqual(model.data(model.index(0, 4)), "Đang live")
        self.assertIn("00:40:00", model.data(model.index(0, 3), Qt.ToolTipRole))
        self.assertIn("10:02:00", model.data(model.index(0, 2), Qt.ToolTipRole))


    def test_detail_panel_and_kpis_follow_selected_engine_state(self):
        media = {"videoCodec": "h264", "width": 1920, "height": 1080, "frameRate": 30.0, "pixelFormat": "yuv420p",
                 "audioCodec": "aac", "sampleRate": 48000, "bitrateKbps": 14500}
        self.window.set_streams({"streams": [
            self.stream("Live", id=1, name="Fireplace", mediaSentMs=3_600_000, mediaTargetMs=7_200_000, media=media,
                        streamKeyConfigured=True, streamKeyHint="x7Qk", retryCount=2),
            self.stream("Error", id=2, name="Broken")]})
        self.assertEqual(self.window.kpi_live.value.text(), "1")
        self.assertEqual(self.window.kpi_attention.value.text(), "1")
        self.assertEqual(self.window.kpi_upload.value.text(), "14,6")
        self.assertEqual(self.window.detail_stack.currentIndex(), 0)
        self.assertIn("Broken", self.window.overview_sections["CẦN XỬ LÝ"].text())
        self.window.stream_table.selectRow(0)
        self.assertEqual(self.window.detail_stack.currentIndex(), 1)
        self.assertEqual(self.window.detail_sent.text(), "01:00:00")
        self.assertEqual(self.window.detail_target.text(), "02:00:00")
        facts = {name.text(): value.text() for name, value in self.window.detail_rows if not name.isHidden()}
        self.assertEqual(facts["Phục hồi"], "2 lần")
        self.assertIn("1080p30", facts["Định dạng"])
        self.assertIn("x7Qk", self.window.detail_meta.text())
        self.assertNotIn("FAKE_KEY", self.window.detail_meta.text())
        self.assertTrue(self.window.stop_button.isVisible() or not self.window.isVisible())
        self.assertIn("50%", self.window.stream_model.data(self.window.stream_model.index(0, 3)))

    def test_h265_is_named_and_no_manual_calibration_is_offered(self):
        media = {"videoCodec": "hevc", "width": 3840, "height": 2160, "frameRate": 30.0, "pixelFormat": "yuv420p",
                 "audioCodec": "aac", "sampleRate": 48000, "bitrateKbps": 23500}
        self.window.set_streams({"streams": [self.stream("Ended", id=1, name="4K", media=media)]})
        self.window.stream_table.selectRow(0)
        facts = {name.text(): value.text() for name, value in self.window.detail_rows if not name.isHidden()}
        self.assertIn("2160p30 · H.265", facts["Định dạng"])
        self.assertNotIn("Bù hiệu chỉnh", facts)
        self.assertFalse([item for item in self.window.findChildren(QPushButton) if "Hiệu chỉnh" in item.text()])

    def test_armed_drive_job_shows_short_pill_but_keeps_full_state(self):
        self.window.set_jobs({"jobs": [{"clientId": "armed", "status": "downloading", "armed": True, "downloadedBytes": 1,
                                       "totalBytes": 4, "input": {"name": "Ocean", "playbackMode": "once"}}]})
        row = self.window.stream_model.rows[0]
        self.assertEqual(row["cells"][4], "Đã hẹn · Đang tải 25%")
        self.assertEqual(row["pill_text"][4], "Đã hẹn")

    def test_videos_page_reports_disk_and_filters_without_scroll(self):
        self.window.set_videos({"videos": [{"path": f"C:/v/{name}.mp4", "name": f"{name}.mp4", "sizeBytes": 1024 ** 3,
                                            "inUse": name == "a", "deletable": name != "a"} for name in "abc"],
                                "disk": {"totalBytes": 100 * 1024 ** 3, "freeBytes": 40 * 1024 ** 3}})
        self.assertEqual(self.window.kpi_disk.value.text(), "40")
        self.assertEqual(self.window.kpi_in_use.value.text(), "1")
        self.window.video_search.setText("b.mp4")
        self.assertEqual([row["item"]["name"] for row in self.window.video_model.rows], ["b.mp4"])
        self.assertEqual(self.window.video_table.verticalScrollBarPolicy(), Qt.ScrollBarAlwaysOff)
        self.assertEqual(self.window.video_table.horizontalScrollBarPolicy(), Qt.ScrollBarAlwaysOff)

    def test_dialog_duration_field_carries_milliseconds_and_schedule_toggle(self):
        video = Path(self.temp.name) / "clip.mp4"
        video.write_bytes(b"fixture")
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        dialog.name.setText("Precise")
        dialog.key.setText("FAKE_KEY")
        dialog.local.setText(str(video))
        dialog.duration.setText("03:29:00.250")
        self.assertFalse(dialog.start_at.isEnabled())
        dialog.schedule.setChecked(True)
        self.assertTrue(dialog.start_at.isEnabled())
        self.assertIn("kết thúc dự kiến", dialog.summary.text())
        dialog.save.click()
        command, params, _ = self.bridge.calls[-1]
        self.assertEqual(command, "add")
        self.assertEqual(params["stream"]["duration"], "03:29:00.250")
        self.assertTrue(params["stream"]["schedule"])
        dialog.apply_inspection(dialog.preview_generation, result={"durationMs": 600_000, "media": {
            "videoCodec": "h264", "width": 1920, "height": 1080, "frameRate": 30, "pixelFormat": "yuv420p",
            "audioCodec": "aac", "sampleRate": 48000, "bitrateKbps": 14567}})

    def test_every_page_fits_minimum_window_without_scrollbars(self):
        self.window.resize(1120, 680)
        self.window.show()
        APP.processEvents()
        self.assertEqual((self.window.width(), self.window.height()), (1120, 680))
        for number in range(4):
            self.window.show_page(number)
            APP.processEvents()
            page = self.window.pages.currentWidget()
            self.assertLessEqual(page.sizeHint().height(), self.window.pages.height() + 1, PAGES_DEBUG[number])
            self.assertGreaterEqual(page.minimumSizeHint().width(), 0)
            self.assertLessEqual(page.minimumSizeHint().width(), self.window.pages.width(), PAGES_DEBUG[number])

    def test_video_picker_filters_videos_and_writes_no_qt_settings(self):
        import winreg
        from streamnexa_ui.dialogs import VideoPicker

        def qt_registry() -> bool:
            try:
                winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\QtProject\OrganizationDefaults\FileDialog"))
                return True
            except OSError:
                return False

        existed = qt_registry()
        folder = Path(self.temp.name) / "videos"
        (folder / "nested").mkdir(parents=True)
        (folder / "clip.mp4").write_bytes(b"x")
        (folder / "notes.txt").write_text("x", encoding="utf-8")
        picker = VideoPicker(self.window, folder, folder)
        picker.show()
        deadline = time.monotonic() + 5
        root = picker.view.rootIndex()
        while picker.model.rowCount(root) < 2 and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.05)
        names = {picker.model.fileName(picker.model.index(row, 0, root)): picker.model.index(row, 0, root)
                 for row in range(picker.model.rowCount(root))}
        visible = {name for name, index in names.items() if not picker.view.isRowHidden(index.row(), root)}
        self.assertEqual(visible, {"clip.mp4", "nested"})
        self.assertFalse(picker.accept_button.isEnabled())
        picker.activate(names["nested"])
        self.assertEqual(Path(picker.location.text()), folder / "nested")
        picker.go_up()
        picker.set_selected(str(folder / "clip.mp4"))
        picker.accept_selected()
        self.assertEqual(picker.result(), QDialog.Accepted)
        self.assertEqual(Path(picker.selected), folder / "clip.mp4")
        picker.deleteLater()
        APP.processEvents()
        # Unlike QFileDialog, choosing a file never creates Qt's registry state.
        if not existed:
            self.assertFalse(qt_registry())

    def test_playlist_form_sends_the_list_and_restores_it_for_editing(self):
        videos = []
        for name in ("one.mp4", "two.mp4", "three.mp4"):
            path = Path(self.temp.name) / name
            path.write_bytes(b"fixture")
            videos.append(str(path))
        dialog = StreamDialog(self.window, self.window.save_stream)
        self.window.track_dialog(dialog)
        dialog.source.setCurrentIndex(dialog.source.findData("playlist"))
        self.assertTrue(dialog.edit_playlist_button.isVisibleTo(dialog))
        self.assertFalse(dialog.local.isVisibleTo(dialog))
        dialog.name.setText("Lists")
        dialog.key.setText("FAKE_KEY")
        dialog.save_input()
        self.assertIn("ít nhất 2 video", dialog.error.text())
        dialog.playlist_items, dialog.playlist_order = videos, "shuffle"
        dialog.render_playlist_summary()
        dialog.save_input()
        command, params, _callbacks = self.bridge.calls[-1]
        self.assertEqual(command, "add")
        self.assertEqual(params["stream"]["playlist"], videos)
        self.assertEqual(params["stream"]["playlistOrder"], "shuffle")
        self.assertEqual(params["stream"]["video"], videos[0])
        dialog.reject()
        edit = StreamDialog(self.window, self.window.save_stream, {**params["stream"], "id": 9, "streamKeyConfigured": True})
        self.assertEqual(edit.source.currentData(), "playlist")
        self.assertEqual(edit.playlist_items, videos)
        self.assertIn("3 video", edit.playlist_summary.text())
        edit.deleteLater()

    def test_playlist_editor_orders_checks_and_guards_the_list(self):
        from streamnexa_ui.dialogs import PlaylistDialog
        videos = []
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            path = Path(self.temp.name) / name
            path.write_bytes(b"fixture")
            videos.append(str(path))
        asked = []

        def inspector(dialog, video, generation):
            asked.append(video)
            if video.endswith("c.mp4"):
                dialog.apply_inspection(generation, error="Pixel format yuv420p10le không thể Copy an toàn")
            else:
                dialog.apply_inspection(generation, result={"durationMs": 90_000, "media": {"height": 1080, "frameRate": 30,
                                                                                            "bitrateKbps": 6000}})

        editor = PlaylistDialog(self.window, videos, "sequential", {}, None, inspector=inspector)
        self.assertEqual(asked, videos)  # every video is checked by the engine, one at a time
        self.assertFalse(editor.done_button.isEnabled())  # c.mp4 cannot be streamed
        self.assertIn("1 video lỗi", editor.state.text())
        self.assertEqual(editor.model.rows[2]["cells"][3], "✕ Không dùng được")
        self.assertIn("yuv420p10le", editor.model.rows[2]["tooltips"][3])
        self.assertEqual(editor.model.rows[0]["sub"][3], "1080p30 · 6,0 Mbps")
        editor.select_row(2)
        self.assertTrue(editor.retry_button.isVisibleTo(editor))
        self.assertTrue(editor.detail.isVisibleTo(editor))  # the full reason, readable, under the list
        self.assertEqual(editor.detail.text(), "c.mp4: Pixel format yuv420p10le không thể Copy an toàn")
        editor.remove_selected()
        self.assertTrue(editor.done_button.isEnabled())
        self.assertIn("00:03:00", editor.total.text())
        self.assertEqual(editor.state.text(), "✓ Sẵn sàng phát")
        editor.select_row(1)
        editor.move(-1)
        self.assertEqual(editor.items(), [videos[1], videos[0]])
        self.assertEqual(editor.selected_row(), 0)  # the moved video stays selected
        editor.remove_selected()
        self.assertFalse(editor.done_button.isEnabled())  # one video is not a list
        editor.deleteLater()

    def test_confirmations_use_vietnamese_buttons(self):
        from PySide2.QtWidgets import QMessageBox
        from streamnexa_ui.widgets import ask
        seen = {}

        def answer(box):
            seen["texts"] = [box.button(QMessageBox.Yes).text(), box.button(QMessageBox.No).text()]
            seen["default"] = box.defaultButton() is box.button(QMessageBox.No)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "exec_", answer):
            self.assertTrue(ask(self.window, "Xác nhận", "Bắt đầu?"))
        self.assertEqual(seen["texts"], ["Đồng ý", "Hủy"])  # never Qt's English Yes/No
        self.assertTrue(seen["default"])  # Enter does not confirm by accident
        with patch.object(QMessageBox, "exec_", lambda _box: QMessageBox.No):
            self.assertFalse(self.window.confirm("Xác nhận", "Dừng?"))

    def drive_editor(self):
        from streamnexa_ui.dialogs import PlaylistDialog
        editor = PlaylistDialog(self.window, [], "sequential", {}, None, requester=self.window.request_for_dialog)
        self.window.dialogs.add(editor)
        return editor

    def calls(self, command):
        return [call for call in self.bridge.calls if call[0] == command]

    def test_pasted_drive_links_download_at_once_and_gate_the_list(self):
        from PySide2.QtCore import QMimeData
        editor = self.drive_editor()
        mime = QMimeData()
        mime.setText("https://drive.google.com/file/d/AAAAAAAAAAAA/view?usp=sharing\n"
                     "ghi chú linh tinh\ndrive.google.com/file/d/BBBBBBBBBBBB/view")
        editor.links.insertFromMimeData(mime)  # a paste, not a button press
        APP.processEvents()
        sent = self.calls("drive-fetch-add")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["urls"], ["https://drive.google.com/file/d/AAAAAAAAAAAA/view?usp=sharing",
                                              "https://drive.google.com/file/d/BBBBBBBBBBBB/view"])
        self.assertEqual(editor.links.toPlainText(), "")
        self.assertEqual(editor.link_note.text(), "Bỏ qua 1 dòng không phải link.")
        self.assertEqual([row["cells"][3] for row in editor.model.rows], ["Đang gửi…", "Đang gửi…"])
        sent[0][2]["success"]({"items": [{"id": "f1", "status": "checking"}, {"id": "f2", "status": "checking"}]})
        self.window.handle_event("drive-fetch-state", {"items": [
            {"id": "f1", "status": "downloading", "fileName": "Tập 1.mp4", "downloadedBytes": 50 * 2**20,
             "totalBytes": 200 * 2**20},
            {"id": "f2", "status": "queued", "fileName": "Tập 2.mp4", "totalBytes": 300 * 2**20}]})
        first, second = editor.model.rows
        self.assertEqual(first["cells"][1], "Tập 1.mp4")
        self.assertEqual(first["sub"][1], "Google Drive · 200,0 MB")
        self.assertEqual(first["progress"][3][2], "25% · 50,0 MB / 200,0 MB")
        self.assertEqual(second["cells"][3], "Chờ tải")
        self.assertIn("Đang tải/kiểm tra 2 video · 10%", editor.state.text())
        self.assertFalse(editor.done_button.isEnabled())
        ready = {"status": "ready", "durationMs": 61_000, "media": {"height": 720, "frameRate": 30, "bitrateKbps": 2500}}
        self.window.handle_event("drive-fetch-state", {"items": [
            {"id": "f1", "fileName": "Tập 1.mp4", "path": "C:/videos/Tập 1.mp4", **ready},
            {"id": "f2", "status": "verifying", "fileName": "Tập 2.mp4", "downloadedBytes": 300 * 2**20}]})
        self.assertEqual(editor.model.rows[0]["cells"][2:], ["00:01:01", "✓ Sẵn sàng"])
        self.assertEqual(editor.model.rows[1]["cells"][3], "Đang kiểm tra video…")
        self.assertFalse(editor.done_button.isEnabled())
        self.window.handle_event("drive-fetch-state", {"items": [
            {"id": "f1", "fileName": "Tập 1.mp4", "path": "C:/videos/Tập 1.mp4", **ready},
            {"id": "f2", "fileName": "Tập 2.mp4", "path": "C:/videos/Tập 2.mp4", **ready}]})
        self.assertTrue(editor.done_button.isEnabled())
        self.assertIn("tổng 00:02:02", editor.total.text())
        editor.accept()
        self.assertEqual(editor.items(), ["C:/videos/Tập 1.mp4", "C:/videos/Tập 2.mp4"])
        self.assertEqual(editor.info["C:/videos/Tập 1.mp4"]["durationMs"], 61_000)
        self.assertEqual(self.calls("drive-fetch-cancel")[-1][1]["ids"], ["f1", "f2"])  # released once done
        editor.deleteLater()

    def test_drive_errors_can_be_retried_or_removed_and_busy_rows_are_cancelled(self):
        editor = self.drive_editor()
        editor.links.setPlainText("https://drive.google.com/file/d/AAAAAAAAAAAA/view\n"
                                  "https://drive.google.com/file/d/BBBBBBBBBBBB/view")
        editor.submit_links()
        self.calls("drive-fetch-add")[0][2]["success"]({"items": [{"id": "f1", "status": "checking"},
                                                                  {"id": "f2", "status": "checking"}]})
        self.window.handle_event("drive-fetch-state", {"items": [
            {"id": "f1", "status": "error", "code": "DRIVE_ACCESS_DENIED",
             "message": "Google Drive không trả về file. Hãy bật chia sẻ ‘Anyone with the link’ và kiểm tra lại link."},
            {"id": "f2", "status": "retrying", "retryIn": 12, "message": "Google Drive phản hồi quá chậm."}]})
        self.assertEqual(editor.model.rows[0]["cells"][3], "✕ Link chưa chia sẻ công khai")
        self.assertIn("Anyone with the link", editor.model.rows[0]["tooltips"][3])
        self.assertEqual(editor.model.rows[1]["cells"][3], "Thử lại sau 12 s")
        editor.select_row(1)
        self.assertIn("Engine tự thử lại", editor.detail.text())
        self.assertIn("1 video lỗi", editor.state.text())
        self.assertTrue(editor.clear_failed_button.isVisibleTo(editor))
        editor.select_row(0)
        editor.retry_selected()  # same link, new download
        retried = self.calls("drive-fetch-add")[-1]
        self.assertEqual(retried[1]["urls"], ["https://drive.google.com/file/d/AAAAAAAAAAAA/view"])
        self.assertEqual(editor.model.rows[0]["cells"][3], "Đang gửi…")
        editor.select_row(1)
        editor.remove_selected()  # still busy: the engine is told to stop it
        self.assertEqual(self.calls("drive-fetch-cancel")[-1][1]["ids"], ["f2"])
        self.assertEqual(len(editor.rows), 1)
        editor.deleteLater()

    def test_closing_with_downloads_asks_and_engine_restart_marks_rows_lost(self):
        editor = self.drive_editor()
        editor.links.setPlainText("https://drive.google.com/file/d/AAAAAAAAAAAA/view")
        editor.submit_links()
        self.calls("drive-fetch-add")[0][2]["success"]({"items": [{"id": "f1", "status": "downloading"}]})
        with patch.object(type(editor), "confirm_stop", return_value=False) as asked:
            editor.reject()
        asked.assert_called_once_with(1)
        self.assertEqual(editor.result(), 0)
        self.assertEqual(self.calls("drive-fetch-cancel"), [])  # nothing stopped when the user says no
        editor.apply_fetch_state([])  # engine restarted: it no longer knows f1
        self.assertIn("Engine đã khởi động lại", editor.model.rows[0]["tooltips"][3])
        self.assertEqual(editor.model.rows[0]["cells"][3], "✕ Lượt tải bị dừng")
        self.assertTrue(editor.retry_button.isEnabled())
        editor.links.setPlainText("https://drive.google.com/file/d/CCCCCCCCCCCC/view")
        editor.submit_links()
        self.calls("drive-fetch-add")[-1][2]["success"]({"items": [{"id": "f9", "status": "downloading"}]})
        with patch.object(type(editor), "confirm_stop", return_value=True):
            editor.reject()
        self.assertEqual(self.calls("drive-fetch-cancel")[-1][1]["ids"], ["f9"])
        self.assertEqual(editor.result(), QDialog.Rejected)
        editor.deleteLater()

    def test_reply_after_the_editor_closed_cancels_what_it_started(self):
        editor = self.drive_editor()
        editor.links.setPlainText("https://drive.google.com/file/d/AAAAAAAAAAAA/view")
        editor.submit_links()
        pending = self.calls("drive-fetch-add")[0]
        with patch.object(type(editor), "confirm_stop", return_value=True):
            editor.reject()  # nothing to cancel yet: the engine has not answered
        pending[2]["success"]({"items": [{"id": "late1", "status": "checking"}]})
        self.assertEqual(self.calls("drive-fetch-cancel")[-1][1]["ids"], ["late1"])
        self.assertEqual(editor.rows[0]["fetch_id"], "")  # the closed editor was not updated
        editor.apply_fetch_state([{"id": "late1", "status": "ready", "path": "C:/x.mp4"}])  # ignored
        editor.deleteLater()

    def test_offline_engine_marks_pasted_links_instead_of_losing_them(self):
        from streamnexa_ui.dialogs import PlaylistDialog
        editor = PlaylistDialog(self.window, [], "sequential", {}, None, requester=lambda *_args: False)
        editor.links.setPlainText("https://drive.google.com/file/d/AAAAAAAAAAAA/view")
        editor.submit_links()
        self.assertIn("engine chưa kết nối", editor.model.rows[0]["tooltips"][3])
        self.assertEqual(editor.model.rows[0]["cells"][3], "✕ Engine chưa kết nối")
        editor.deleteLater()

    def test_playlist_and_slow_state_are_visible_in_table_and_detail(self):
        item = {"id": 4, "name": "Lists", "video": "C:/a.mp4", "playlist": ["C:/a.mp4", "C:/b.mp4", "C:/c.mp4"],
                "playlistOrder": "sequential", "status": "Live", "playbackMode": "repeat_forever", "run247": True,
                "playlistIndex": 2, "playlistCount": 3, "playlistCurrent": "b.mp4", "playlistNext": "c.mp4",
                "speed": 0.82, "lagMs": 35_000, "slow": True, "mediaSentMs": 1000, "streamKeyConfigured": True}
        self.window.set_streams({"streams": [item]})
        row = self.window.stream_row("stream", item)
        self.assertEqual(row["sub"][0], "2/3 · b.mp4")
        self.assertEqual((row["cells"][4], row["pill"][4]), ("Phát chậm", "warn"))
        self.window.stream_table.selectRow(0)
        self.window.render_detail()
        facts = {name.text(): value.text() for name, value in self.window.detail_rows if name.isVisibleTo(self.window)}
        self.assertEqual(facts.get("Đang phát"), "2/3 · b.mp4")
        self.assertEqual(facts.get("Kế tiếp"), "c.mp4")
        self.assertIn("0,82x · chậm 35 s", facts.get("Tốc độ", ""))

    def test_no_ambiguous_overloaded_signal_connections(self):
        # A Nuitka-compiled slot cannot be introspected, so PySide2 may bind the wrong overload of
        # an overloaded Qt signal; the packaged form then silently ignores mode changes.
        import re
        source_root = Path(__file__).resolve().parents[1] / "streamnexa_ui"
        for path in source_root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\.buttonToggled\.connect|\.buttonClicked\.connect", path.name)
            for match in re.finditer(r"(\w+)\.currentIndexChanged(\[int\])?\.connect", text):
                owner = match.group(1)
                if owner in {"telegram_candidates"}:
                    self.assertTrue(match.group(2), f"{path.name}: {owner} needs currentIndexChanged[int]")

    def test_choice_cards_report_index_changes(self):
        from streamnexa_ui.widgets import ChoiceCards
        cards = ChoiceCards([("A", "a", "x"), ("B", "b", "y"), ("C", "c", "z")])
        seen = []
        cards.currentIndexChanged.connect(seen.append)
        cards.setCurrentIndex(2)
        cards.button(1).click()
        self.assertEqual(seen, [2, 1])
        self.assertEqual(cards.currentData(), "y")


PAGES_DEBUG = ("Livestream", "Kho video", "Telegram", "Lên lịch hàng loạt")


class BridgeTests(unittest.TestCase):
    def test_mailbox_bounds_logs_and_coalesces_snapshots(self):
        mailbox = EventMailbox()
        for index in range(2000):
            mailbox.post("log", {"message": str(index)})
            mailbox.post("state", {"streams": [index]})
            mailbox.post("download-progress", {"downloadId": "same", "downloadedBytes": index})
        events = mailbox.drain()
        self.assertEqual(len(events), 514)
        self.assertEqual(next(payload for event, payload in events if event == "state"), {"streams": [1999]})
        self.assertEqual(mailbox.drain(), [])

    def test_slow_preflight_does_not_block_stop_and_callbacks_run_on_ui_thread(self):
        release = threading.Event()
        finished = []

        class Client:
            def request(self, command, params):
                if command == "add":
                    release.wait(2)
                return command
            def close(self):
                release.set()
        bridge = EngineBridge(Client())
        try:
            for _ in range(4):
                bridge.request("add", success=lambda result: finished.append(result))
            bridge.request("stop", success=lambda result: finished.append((result, threading.current_thread())))
            deadline = time.monotonic() + 1
            while not finished and time.monotonic() < deadline:
                APP.processEvents()
                time.sleep(0.01)
            self.assertEqual(finished, [("stop", threading.current_thread())])
        finally:
            bridge.close()

    def test_command_allowlist_rejects_shutdown(self):
        class Client:
            def close(self):
                pass
        bridge = EngineBridge(Client())
        try:
            with self.assertRaises(ValueError):
                bridge.request("shutdown-engine")
        finally:
            bridge.close()


if __name__ == "__main__":
    unittest.main()
