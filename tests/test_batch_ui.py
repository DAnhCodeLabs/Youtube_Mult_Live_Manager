"""The batch table in the desktop: text rules, editing like a spreadsheet, and the engine conversation."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PySide2.QtCore import QItemSelectionModel, QPoint, Qt
from PySide2.QtGui import QContextMenuEvent, QFontMetrics
from PySide2.QtTest import QTest
from PySide2.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit, QPushButton

from streamnexa_ui import batch as batch_module
from streamnexa_ui import sheet
from streamnexa_ui.app import BATCH, MainWindow, NAV_ORDER, PAGES
from streamnexa_ui.batch import DURATION, KEY, MODE, NAME, START, STATE, VIDEO, FillTimesDialog, StartDialog, has_key, new_row
from streamnexa_ui.dialogs import PlaylistDialog
from streamnexa_ui.runtime import RuntimePaths
from tests.test_qt_ui import APP, ROOT, FakeBridge

NOW = datetime(2026, 12, 25, 10, 0, 0)
LINK = "https://drive.google.com/file/d/ABCDEFGHIJKL/view"


class SheetTextTests(unittest.TestCase):
    def test_durations(self) -> None:
        for text, value in (("3:00:00", "03:00:00.000"), ("01:25:00.5", "01:25:00.500"), ("120:00:00", "120:00:00.000"), (" 0:0:5 ", "00:00:05.000"),
                            ("0:00:00", None), ("90", None), ("1:75:00", None), ("abc", None), ("", None)):
            self.assertEqual(sheet.parse_duration(text), value, text)
        self.assertEqual((sheet.show_duration("03:00:00.000"), sheet.show_duration("03:00:00.250")), ("03:00:00", "03:00:00.250"))

    def test_start_times(self) -> None:
        for text, value in (("20:00", "25-12-2026 20:00:00"), ("9:30", "26-12-2026 09:30:00"), ("20h15", "25-12-2026 20:15:00"),
                            ("26/12 20:00", "26-12-2026 20:00:00"), ("1/1 0:05", "01-01-2027 00:05:00"), ("24/12 20:00", "24-12-2026 20:00:00"),
                            ("25-12-2026 20:00:30", "25-12-2026 20:00:30"), ("05/01/27 08:00", "05-01-2027 08:00:00"), ("", ""),
                            ("31/02 20:00", None), ("25:00", None), ("mai", None)):
            self.assertEqual(sheet.parse_start(text, NOW), value, text)
        self.assertEqual(sheet.show_start("25-12-2026 20:00:00", NOW), "25/12 20:00")
        self.assertEqual(sheet.show_start("01-01-2027 00:05:00", NOW), "01/01/27 00:05")

    def test_modes_videos_and_tables(self) -> None:
        for text, value in (("Lặp đủ giờ", "repeat_duration"), ("lặp theo thời lượng", "repeat_duration"), ("Liên tục 24/7", "repeat_forever"),
                            ("24/7", "repeat_forever"), ("PHÁT MỘT LƯỢT", "once"), ("phat 1 luot", "once"), ("gì đó", None), ("", None)):
            self.assertEqual(sheet.parse_mode(text), value, text)
        self.assertEqual(sheet.parse_videos('"C:/a b.mp4"\nC:/c.mp4; drive.google.com/file/d/x'), ["C:/a b.mp4", "C:/c.mp4", "https://drive.google.com/file/d/x"])
        table = sheet.parse_table('Tên live\tKhóa luồng\r\nMột\t"C:/a.mp4\nC:/b.mp4"\r\nHai\t\r\n\r\n')
        self.assertEqual(table, [["Một", "C:/a.mp4\nC:/b.mp4"], ["Hai", ""]])
        cells = [["a\tb", 'x "y"'], ["nhiều\ndòng", ""]]
        self.assertEqual(sheet.parse_table(sheet.format_table(cells)), cells)


class BatchPageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-batch-ui-")
        self.bridge = FakeBridge()
        self.window = MainWindow(self.bridge, RuntimePaths(ROOT, Path(self.temporary.name), 39876, False))
        self.window.online = True
        self.page = self.window.batch
        self.window.resize(1120, 680)
        self.window.show()
        self.window.show_page(BATCH)
        APP.processEvents()
        self.page.load({"rows": [], "defaults": {}, "state": {"revision": 0, "phase": "idle"}})

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()
        self.temporary.cleanup()

    def sent(self, command: str) -> tuple[dict, dict]:
        return next((params, callbacks) for name, params, callbacks in reversed(self.bridge.calls) if name == command)

    def flush(self, keys: bool = True) -> dict:
        """Send the draft and answer like the engine."""
        self.page.save()
        params, callbacks = self.sent("batch-save")
        callbacks["success"]({"revision": params["revision"], "keys": {
            row["uid"]: {"keySaved": bool(row["key"]) or keys, "keyHint": row["key"][-4:]} for row in params["rows"]}})
        return params

    def judge(self, *levels: str, phase: str = "idle", **state) -> None:
        texts = {"ok": "Sẵn sàng", "warn": "Cảnh báo", "error": "Có lỗi", "busy": "Đang tải 10%", "todo": "Chưa đủ"}
        self.page.apply_state({"revision": self.page.revision, "phase": phase, "summary": {"ready": 1, "warnings": []}, "rows": {
            row["uid"]: {"level": level, "text": texts[level], "messages": [] if level == "ok" else [f"lý do {level}"], "videoMs": 60_000}
            for row, level in zip(self.page.rows, levels)}, **state})

    def text(self, row: int, column: int) -> str:
        return self.page.model.index(row, column).data()

    def choose(self, *cells: tuple[int, int]) -> None:
        model = self.page.table.selectionModel()
        model.setCurrentIndex(self.page.model.index(*cells[0]), QItemSelectionModel.ClearAndSelect)
        for cell in cells[1:]:
            model.select(self.page.model.index(*cell), QItemSelectionModel.Select)

    def fill(self, count: int, **values) -> None:
        self.page.add_rows([new_row(name=f"L{number}", keySaved=True, keyHint="abcd", videos=["C:/a.mp4"], **values) for number in range(count)])

    def test_few_buttons_and_the_rest_on_a_right_click(self) -> None:
        shown = lambda: [item.text() for item in self.window.findChildren(QPushButton) if item.isVisible()]  # noqa: E731
        self.fill(2, startAt="01-01-2099 20:00:00")
        self.flush()
        self.judge("ok", "ok")
        for text in ("Nhân đôi", "Điền xuống", "Điền giờ…", "Hoàn tác", "Cài đặt…", "Kiểm tra lại"):
            self.assertNotIn(text, shown())
        for text in ("Excel", "Thêm từ video…", "Xóa dòng"):
            self.assertIn(text, shown())
        self.judge("ok", "error", summary={"ready": 1, "failed": 1})
        self.assertIn("Kiểm tra lại", shown())  # only when a line failed, e.g. its file has been copied since
        self.page.check_button.click()
        self.assertTrue(self.flush()["retry"])
        with patch.object(self.page.menu, "popup") as opened:
            QApplication.sendEvent(self.page.table.viewport(), QContextMenuEvent(QContextMenuEvent.Mouse, QPoint(40, 20), self.page.table.viewport().mapToGlobal(QPoint(40, 20))))
        opened.assert_called_once()
        self.page.select([0])
        self.page.copy_action.trigger()
        self.assertEqual([row["name"] for row in self.page.rows], ["L0", "L1", "L0"])
        self.assertTrue(self.page.undo_action.isEnabled())
        self.page.undo_action.trigger()
        self.assertEqual(len(self.page.rows), 2)
        self.page.redo_action.trigger()
        self.assertEqual(len(self.page.rows), 3)
        for action, dialog in ((self.page.times_action, "FillTimesDialog"), (self.page.defaults_action, "DefaultsDialog")):
            with patch.object(batch_module, dialog) as created, patch.object(self.page, "run_dialog", return_value=False):
                action.trigger()
            created.assert_called_once()

    def test_a_change_made_right_after_a_reconnect_wins_over_the_old_draft(self) -> None:
        self.fill(3)
        self.flush()
        old = [{**row, "key": ""} for row in self.page.rows]
        self.page.offline()
        self.page.ready()  # asks for the draft; before it arrives the operator edits one row and drops another
        self.page.type_into(0, NAME, "Đã sửa")
        self.choose((2, NAME))
        self.page.delete_rows()
        self.page.load({"rows": old, "defaults": {}, "state": {"revision": 0, "phase": "idle", "rows": {}}})
        self.assertEqual([row["name"] for row in self.page.rows], ["Đã sửa", "L1"])
        self.assertEqual([row["name"] for row in self.flush()["rows"]], ["Đã sửa", "L1"])

    # ---------------------------------------------------------------- layout
    def test_the_table_always_fits_without_scrolling(self) -> None:
        self.fill(30)
        for size in ((1120, 680), (1280, 760), (1920, 1040)):
            self.window.resize(*size)
            APP.processEvents()
            table = self.page.table
            self.assertEqual(sum(table.columnWidth(column) for column in range(8)), table.viewport().width(), size)
            self.assertEqual(sum(table.rowHeight(row) for row in range(self.page.capacity)), table.viewport().height(), size)
            self.assertEqual((table.verticalScrollBar().maximum(), table.horizontalScrollBar().maximum()), (0, 0), size)
            self.assertGreaterEqual(self.page.capacity, 10)
            font = table.horizontalHeader().font()
            font.setPixelSize(12)
            font.setBold(True)
            for column, caption in enumerate(batch_module.HEADERS):
                self.assertLessEqual(QFontMetrics(font).horizontalAdvance(caption) + 9, table.columnWidth(column), (size, caption))
            edge = self.page.mapToGlobal(self.page.rect().bottomRight())
            for widget in (self.page.message, self.page.table, self.page.delete_button, self.page.schedule_button, self.page.following):
                corner = widget.mapToGlobal(widget.rect().bottomRight())
                self.assertLessEqual(corner.x(), edge.x(), widget)
                self.assertLessEqual(corner.y(), edge.y(), widget)
            for tool in (self.page.excel_button, self.page.from_videos_button, self.page.delete_button):
                self.assertGreaterEqual(tool.width(), tool.sizeHint().width(), tool.text())
        for caption in ("Lên lịch 100 live", "Lên lịch 88 · Lưu 12", "Đang lên lịch 100/100"):
            self.page.schedule_button.setText(caption)
            APP.processEvents()
            self.assertGreaterEqual(self.page.schedule_button.width(), self.page.schedule_button.sizeHint().width(), caption)
        self.assertEqual([PAGES[number][0] for number in NAV_ORDER][:2], ["Livestream", "Lên lịch hàng loạt"])

    def test_paging_reaches_every_row_and_keeps_one_empty_line(self) -> None:
        self.fill(self.page.capacity)
        self.page.change_page(-9)
        self.assertEqual(self.page.pages(), 2)
        self.page.change_page(1)
        self.assertEqual((self.text(0, 0), self.text(0, NAME)), (str(self.page.capacity + 1), ""))
        self.page.change_page(1)
        self.assertEqual(self.page.offset, self.page.capacity)
        QTest.keyClick(self.page.table, Qt.Key_Up)
        self.assertEqual((self.page.offset, self.page.table.currentIndex().row()), (0, self.page.capacity - 1))
        self.fill(200)
        self.assertEqual(len(self.page.rows), 100)
        self.assertIn("tối đa 100", self.page.notice)
        self.page.change_page(self.page.pages() - 1 - self.page.offset // self.page.capacity)
        last = 100 - self.page.offset
        if last < self.page.capacity:
            self.assertFalse(self.page.type_into(last, NAME, "101"))

    # ---------------------------------------------------------------- typing
    def test_typing_in_an_empty_line_creates_a_row_like_a_spreadsheet(self) -> None:
        self.choose((0, NAME))
        self.page.table.setFocus()
        QTest.keyClicks(self.page.table, "N")
        editor = self.page.table.findChild(QLineEdit, "sheetEditor")
        QTest.keyClicks(editor, "oel")
        QTest.keyClick(editor, Qt.Key_Return)
        APP.processEvents()
        self.assertEqual(self.page.rows[0]["name"], "Noel")
        self.assertEqual((self.text(0, MODE), self.text(0, DURATION), self.text(0, START), self.text(0, VIDEO)),
                         ("Lặp đủ giờ", "01:00:00", "Thủ công", "Chọn video"))
        self.assertTrue(self.page.dirty)

    def test_mode_is_a_list_and_decides_about_the_duration(self) -> None:
        self.page.type_into(0, NAME, "A")
        QTest.mouseClick(self.page.table.viewport(), Qt.LeftButton, pos=self.page.table.visualRect(self.page.model.index(0, MODE)).center())
        box = self.page.table.findChild(QComboBox, "sheetEditor")
        self.assertEqual([box.itemText(number) for number in range(box.count())], ["Lặp đủ giờ", "Liên tục 24/7", "Phát một lượt"])
        box.setCurrentIndex(2)
        box.activated.emit(2)
        APP.processEvents()
        self.assertEqual(self.page.rows[0]["mode"], "once")
        self.assertFalse(self.page.model.index(0, DURATION).flags() & Qt.ItemIsEditable)
        self.assertEqual(self.text(0, DURATION), "Hết video")
        self.flush()
        self.judge("ok")
        self.assertEqual(self.text(0, DURATION), "00:01:00")

    def test_duration_edits_in_the_same_format_as_the_form(self) -> None:
        self.page.type_into(0, NAME, "A")
        QTest.mouseClick(self.page.table.viewport(), Qt.LeftButton, pos=self.page.table.visualRect(self.page.model.index(0, DURATION)).center())
        editor = self.page.table.findChild(QLineEdit, "sheetEditor")
        self.assertEqual((editor.text(), editor.placeholderText()), ("01:00:00.000", "HH:MM:SS.mmm"))
        self.assertTrue(self.page.type_into(0, DURATION, "1:25:00"))
        self.assertEqual(self.page.rows[0]["duration"], "01:25:00.000")
        self.assertFalse(self.page.type_into(0, DURATION, "85 phút"))
        self.assertEqual(self.page.rows[0]["duration"], "01:25:00.000")
        self.assertIn("HH:MM:SS", self.page.message.text())

    # ---------------------------------------------------------------- keys
    def test_a_key_is_masked_sent_once_and_never_copied(self) -> None:
        self.page.type_into(0, NAME, "A")
        self.page.type_into(0, KEY, "abcd-efgh-ijkl-mnop")
        self.assertEqual(self.text(0, KEY), "•••• mnop")
        self.assertNotIn("efgh", self.page.model.index(0, KEY).data(Qt.ToolTipRole))
        self.choose((0, KEY), (0, NAME))
        self.page.copy()
        self.assertEqual(APP.clipboard().text().strip(), "A")
        self.assertEqual(self.flush()["rows"][0]["key"], "abcd-efgh-ijkl-mnop")
        self.assertEqual((self.page.rows[0]["key"], self.text(0, KEY)), ("", "•••• mnop"))
        self.page.type_into(0, NAME, "B")
        self.assertEqual((self.flush()["rows"][0]["key"], has_key(self.page.rows[0])), ("", True))
        self.choose((0, KEY))
        self.page.clear_cells()
        self.assertEqual((self.text(0, KEY), self.flush(keys=False)["rows"][0]["keyCleared"]), ("", True))

    def test_undo_restores_the_table_but_never_an_old_key(self) -> None:
        self.page.type_into(0, NAME, "A")
        self.page.type_into(0, KEY, "first-key-0001")
        self.flush()
        self.page.type_into(0, NAME, "B")
        self.page.type_into(0, KEY, "second-key-0002")
        self.flush()
        self.page.undo()
        self.page.undo()
        self.assertEqual((self.page.rows[0]["name"], self.page.rows[0]["keyHint"]), ("A", "0002"))
        self.page.redo()
        self.assertEqual(self.page.rows[0]["name"], "B")
        self.choose((0, NAME))
        self.page.delete_rows()
        self.assertEqual(self.page.rows, [])
        self.page.undo()
        self.assertEqual((self.page.rows[0]["name"], has_key(self.page.rows[0])), ("B", True))

    # ---------------------------------------------------------------- bulk tools
    def test_paste_from_a_spreadsheet(self) -> None:
        APP.clipboard().setText(f"Tên live\tKhóa\tVideo\tCách phát\tThời lượng\tBắt đầu\nMột\tkey-one-00001\tC:/a.mp4\tLặp\t2:00:00\t01/01/2099 20:00\n"
                                f"Hai\tkey-two-00002\t\"C:/a.mp4\n{LINK}\"\tphát một lượt\t\t\nBa\tkey-three-003\tghi chú\t24/7\t\tmai")
        self.choose((0, NAME))
        self.page.paste()
        one, two, three = self.page.rows
        self.assertEqual((one["name"], one["key"], one["videos"], one["mode"], one["duration"], one["startAt"]),
                         ("Một", "key-one-00001", ["C:/a.mp4"], "repeat_duration", "02:00:00.000", "01-01-2099 20:00:00"))
        self.assertEqual((two["videos"], two["mode"], two["startAt"]), (["C:/a.mp4", LINK], "once", ""))
        self.assertEqual((three["videos"], three["mode"], three["startAt"]), ([], "repeat_forever", ""))
        self.assertIn("2 ô không đúng dạng", self.page.notice)
        self.page.undo()
        self.assertEqual(self.page.rows, [])
        self.choose((0, NAME))
        APP.clipboard().setText("\n".join(f"L{number}" for number in range(130)))
        self.page.paste()
        self.assertEqual(len(self.page.rows), 100)
        self.assertIn("bỏ 30 dòng", self.page.notice)

    def test_one_value_pastes_into_every_selected_cell(self) -> None:
        self.fill(3)
        self.choose((0, DURATION), (1, DURATION), (2, DURATION))
        APP.clipboard().setText("0:30:00")
        self.page.paste()
        self.assertEqual({row["duration"] for row in self.page.rows}, {"00:30:00.000"})

    def test_fill_down_duplicate_and_fill_times(self) -> None:
        self.page.type_into(0, NAME, "Gốc")
        self.page.type_into(0, KEY, "shared-key-0001")
        self.page.rows[0].update(videos=["C:/a.mp4", "C:/b.mp4"], order="shuffle")
        self.flush()
        self.choose((0, VIDEO), (1, VIDEO), (0, KEY), (1, KEY))
        QTest.keyClick(self.page.table, Qt.Key_D, Qt.ControlModifier)
        self.assertEqual((self.page.rows[1]["videos"], self.page.rows[1]["order"], self.page.rows[1]["keyFrom"]),
                         (["C:/a.mp4", "C:/b.mp4"], "shuffle", self.page.rows[0]["uid"]))
        self.choose((0, NAME))
        self.page.duplicate()
        self.assertEqual((self.page.rows[2]["name"], has_key(self.page.rows[2]), len({row["uid"] for row in self.page.rows})), ("Gốc", False, 3))
        with patch.object(FillTimesDialog, "exec_", lambda dialog: (dialog.at.setDateTime(datetime(2099, 1, 1, 23, 50)), dialog.step.setValue(10),
                                                                   QDialog.Accepted)[-1]):
            self.choose((0, NAME))
            self.page.fill_times()
        self.assertEqual([row["startAt"] for row in self.page.rows], ["01-01-2099 23:50:00", "02-01-2099 00:00:00", "02-01-2099 00:10:00"])
        self.page.type_into(1, NAME, "Dòng hai")
        with patch.object(StartDialog, "exec_", lambda dialog: (dialog.schedule.setChecked(False), QDialog.Accepted)[-1]):
            self.choose((0, START), (1, START))
            self.page.choose_start()
        self.assertEqual([row["startAt"] for row in self.page.rows[:2]], ["", ""])

    def test_one_row_per_chosen_video(self) -> None:
        class Picker(QDialog):
            def __init__(self, *_args, **_options):
                super().__init__()
                self.selected_paths = ["C:/v/Lò sưởi.mp4", "C:/v/Praha.mp4"]
            exec_ = lambda self: QDialog.Accepted
        with patch.object(batch_module, "VideoPicker", Picker):
            self.page.from_videos_button.click()
        self.assertEqual([(row["name"], row["videos"]) for row in self.page.rows], [("Lò sưởi", ["C:/v/Lò sưởi.mp4"]), ("Praha", ["C:/v/Praha.mp4"])])

    # ---------------------------------------------------------------- video window
    def test_video_button_opens_one_window_for_files_and_links(self) -> None:
        seen = {}

        def accept(dialog):
            seen["title"], seen["empty"] = dialog.windowTitle(), dialog.done_button.isEnabled()
            dialog.links.setPlainText(LINK)
            dialog.submit_links()
            self.sent("drive-fetch-add")[1]["success"]({"items": [{"id": "d1", "status": "downloading", "downloadedBytes": 1, "totalBytes": 9}]})
            seen["busy"] = dialog.done_button.isEnabled()
            dialog.accept()
            return QDialog.Accepted
        self.page.type_into(0, NAME, "Có tên")
        with patch.object(PlaylistDialog, "exec_", accept):
            QTest.mouseClick(self.page.table.viewport(), Qt.LeftButton, pos=self.page.table.visualRect(self.page.model.index(0, VIDEO)).center())
        self.assertEqual(seen, {"title": "Chọn video cho live", "empty": False, "busy": True})
        self.assertEqual((self.page.rows[0]["videos"], self.text(0, VIDEO)), ([LINK], "Link Google Drive"))
        self.assertFalse(any(name == "drive-fetch-cancel" for name, *_rest in self.bridge.calls), "the engine keeps downloading")
        # Reopening while it downloads follows the same download instead of starting another.
        self.page.state["fetches"] = {LINK: "d1"}
        self.bridge.calls.clear()

        def reopen(dialog):
            self.sent("drive-fetch-list")[1]["success"]({"items": [{"id": "d1", "status": "downloading", "downloadedBytes": 5, "totalBytes": 9}]})
            seen["state"] = dialog.row_state(dialog.rows[0])[0]
            dialog.reject()
            return QDialog.Rejected
        with patch.object(PlaylistDialog, "exec_", reopen):
            self.page.choose_videos(0)
        self.assertEqual(seen["state"], "busy")
        self.assertFalse({"drive-fetch-add", "drive-fetch-cancel"} & {name for name, *_rest in self.bridge.calls})

    def click(self, row: int, column: int, double: bool = False) -> None:
        (QTest.mouseDClick if double else QTest.mouseClick)(
            self.page.table.viewport(), Qt.LeftButton, pos=self.page.table.visualRect(self.page.model.index(row, column)).center())

    def test_nothing_opens_on_a_line_without_a_name(self) -> None:
        self.page.type_into(0, NAME, "Dòng một")
        self.page.type_into(3, KEY, "key-without-name")  # used, but still nameless
        opened = []
        with patch.object(PlaylistDialog, "exec_", lambda _dialog: opened.append("video") or QDialog.Rejected), \
                patch.object(StartDialog, "exec_", lambda _dialog: opened.append("start") or QDialog.Rejected):
            for row in (1, 3, 6):
                for column in (VIDEO, START, MODE, DURATION):
                    for double in (False, True):
                        self.click(row, column, double)
                        self.assertIsNone(self.page.table.findChild(QLineEdit, "sheetEditor"), (row, column, double))
                        self.assertIsNone(self.page.table.findChild(QComboBox, "sheetEditor"), (row, column, double))
                    self.assertIn("Nhập tên live ở dòng này trước", self.page.message.text())
            self.assertEqual((opened, len(self.page.rows)), ([], 4))
            self.click(0, NAME)
            self.assertNotIn("Nhập tên live ở dòng này trước", self.page.message.text())
            self.click(0, VIDEO)
            self.click(0, START)
            self.assertEqual(opened, ["video", "start"])
            # Leaving the name being typed for the same line's button: the name counts at once.
            self.click(4, NAME, double=True)
            editor = self.page.table.findChild(QLineEdit, "sheetEditor")
            QTest.keyClicks(editor, "Moi go")  # QTest cannot type accented letters
            self.click(4, VIDEO)
            self.assertEqual(opened, ["video", "start", "video"])

    def test_cells_that_open_a_window_look_like_buttons(self) -> None:
        self.page.type_into(0, NAME, "A")
        states = lambda row: (self.page.button_state(row, VIDEO), self.page.button_state(row, START))
        self.assertEqual((states(0), states(1), states(2)), (("choose", "set"), ("off", "off"), ("none", "none")))
        self.assertEqual((self.text(1, VIDEO), self.text(1, START), self.text(2, VIDEO)), ("Chọn video", "Chọn giờ", ""))
        self.page.rows[0]["videos"] = ["C:/a.mp4"]
        self.assertEqual(states(0), ("set", "set"))
        self.page.locked = True
        self.assertEqual(states(0), ("off", "off"))
        self.page.locked = False

    # ---------------------------------------------------------------- engine
    def test_verdicts_belong_to_the_table_that_was_sent(self) -> None:
        self.fill(2)
        self.assertEqual(self.text(0, STATE), "Đang kiểm tra")
        self.assertFalse(self.page.schedule_button.isEnabled())
        self.flush()
        self.judge("ok", "error")
        self.assertEqual((self.text(0, STATE), self.text(1, STATE), self.page.schedule_button.text()), ("Sẵn sàng", "Có lỗi", "Lưu 1 live"))
        self.choose((1, NAME))
        self.assertIn("Dòng 2: lý do error", self.page.message.text())
        self.page.type_into(1, NAME, "đổi")
        self.assertEqual(self.text(0, STATE), "Đang kiểm tra")
        self.assertFalse(self.page.schedule_button.isEnabled(), "an unsaved change is never scheduled")

    def test_schedule_asks_locks_and_reports(self) -> None:
        self.fill(3, startAt="01-01-2099 20:00:00")
        self.flush()
        self.judge("ok", "warn", "error")
        self.assertEqual(self.page.schedule_button.text(), "Lên lịch 2 live")
        with patch.object(batch_module, "ask", return_value=False):
            self.page.schedule_button.click()
        self.assertFalse(any(name == "batch-schedule" for name, *_rest in self.bridge.calls))
        with patch.object(batch_module, "ask", return_value=True) as question:
            self.page.schedule_button.click()
        self.assertIn("1 dòng chưa đạt ở lại", question.call_args[0][2])
        uids = [row["uid"] for row in self.page.rows]
        self.assertEqual(self.sent("batch-schedule")[0], {"uids": uids[:2]})
        self.sent("batch-schedule")[1]["success"]({"accepted": 2})
        self.assertFalse(self.page.type_into(0, NAME, "khóa"))
        self.judge("ok", "warn", "error", phase="scheduling", done=1, total=2, finished=uids[:1])
        self.assertEqual((self.page.schedule_button.text(), len(self.page.rows)), ("Đang lên lịch 1/2", 2))
        report = {"id": "r1", "scheduled": 1, "saved": 0, "failed": [{"uid": uids[1], "name": "L1", "message": "Trùng khóa"}]}
        self.judge("error", "error", finished=uids[:1], report=report)
        self.assertEqual(self.page.message.text(), "Đã lên lịch 1 live. 1 dòng còn lại trong bảng: L1 — Trùng khóa")
        self.assertTrue(self.page.type_into(0, NAME, "sửa được"))

    def test_downloaded_files_replace_links(self) -> None:
        self.page.add_rows([new_row(name="A", videos=[LINK])])
        self.flush()
        self.judge("ok", replaced={self.page.rows[0]["uid"]: {LINK: "C:/v/tai ve.mp4"}})
        self.assertEqual((self.page.rows[0]["videos"], self.text(0, VIDEO)), (["C:/v/tai ve.mp4"], "tai ve.mp4"))

    def test_offline_edits_wait_and_a_failed_save_is_shown(self) -> None:
        self.window.handle_event("backend-exit", {"message": "mất kết nối"})
        self.fill(1)
        self.page.save()
        self.assertFalse(any(name == "batch-save" for name, *_rest in self.bridge.calls))
        self.assertEqual((self.text(0, STATE), self.page.saved.text()), ("Chờ engine", "Chưa lưu"))
        self.window.handle_event("ready", {})
        self.sent("batch-save")[1]["failure"]("ổ đĩa đầy")
        self.assertIn("ổ đĩa đầy", self.page.message.text())
        self.assertTrue(self.page.dirty)
        self.flush()
        self.assertEqual(self.page.saved.text(), "Đã lưu nháp")

    def test_first_connection_keeps_what_was_typed_before_it(self) -> None:
        self.page.loaded = False
        self.fill(1)
        self.page.ready()
        stored = {name: value for name, value in new_row(name="Từ engine", keySaved=True).items() if name not in {"key", "keyFrom", "keyCleared"}}
        self.sent("batch-load")[1]["success"]({"rows": [stored], "defaults": {}, "state": {"revision": 4, "phase": "idle"}})
        self.assertEqual([row["name"] for row in self.page.rows], ["Từ engine", "L0"])
        self.assertTrue(self.page.dirty)

    def test_closing_the_app_sends_the_last_edit_and_forgets_keys(self) -> None:
        self.page.type_into(0, NAME, "Cuối cùng")
        self.page.type_into(0, KEY, "last-key-00001")
        self.window.close()
        params = self.sent("batch-save")[0]
        self.assertEqual((params["rows"][0]["name"], params["rows"][0]["key"]), ("Cuối cùng", "last-key-00001"))
        self.assertEqual((self.page.rows[0]["key"], self.page.undo_stack), ("", []))


if __name__ == "__main__":
    unittest.main()
