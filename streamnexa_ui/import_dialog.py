"""What is wrong with an Excel file, line by line. A clean file never gets here: it goes straight into the table."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from PySide2.QtCore import QObject, Qt, QUrl, Signal
from PySide2.QtGui import QDesktopServices
from PySide2.QtWidgets import QCheckBox, QComboBox, QDialog, QHBoxLayout, QVBoxLayout, QWidget

from . import schedule_file, workbook
from .contract import paginate
from .dialogs import VideoPicker
from .schedule_file import Plan, Schedule
from .sheet import MODE_NAMES, is_link, show_duration, show_start
from .theme import TONES
from .widgets import DataTable, ElidedLabel, Pill, button, label

FILE_PATTERNS = ["*.xlsx", "*.xlsm", "*.csv"]


def is_schedule_file(path: str) -> bool:
    return path.lower().endswith((".xlsx", ".xlsm", ".xls", ".csv"))


class ExcelPicker(VideoPicker):
    TITLE, PATTERNS, ACCEPT, LIBRARY = "Chọn file Excel", FILE_PATTERNS, "Mở file", "Excel của app"
    HINT = ".xlsx · .xlsm · .csv"


class Reader(QObject):
    """Reads on its own thread: a file or a video folder may be on a slow network drive."""
    done = Signal(int, object)

    def start(self, generation: int, path: Path, folders: list[Path], sheet: str) -> None:
        threading.Thread(target=self._run, args=(generation, path, folders, sheet), name="excel-reader", daemon=True).start()

    def _run(self, generation: int, path: Path, folders: list[Path], sheet: str) -> None:
        try:
            sheets = schedule_file.candidates(workbook.read(path))
            chosen = next((item for item in sheets if item.name == sheet), sheets[0])
            result: object = ([item.name for item in sheets], schedule_file.understand(chosen, folders))
        except workbook.WorkbookError as exc:
            result = str(exc)
        except Exception as exc:  # a strange file must end in a message, never in a dead window
            result = f"Không hiểu được file này ({type(exc).__name__}). Hãy dùng file mẫu của LiveSolis."
        try:
            self.done.emit(generation, result)
        except RuntimeError:
            pass  # the window closed while a slow drive was still answering


class ImportDialog(QDialog):
    def __init__(self, parent: QWidget, path: Path, library: Path, count: Callable[[], int],
                 plan: Callable[[Schedule], Plan], choose: Callable[[], str], result: object = None) -> None:
        """`count` lives are in the table now, `plan` turns a file into rows, `choose` gives another file ('' = none);
        `result` is what a first reading already gave."""
        super().__init__(parent)
        self.path, self.library, self.count, self.make_plan, self.choose_file = path, library, count, plan, choose
        self.schedule: Schedule | None = None
        self.plan: Plan | None = None
        self.generation = self.page = 0
        self.setObjectName("streamDialog")
        self.setWindowTitle("Nhập lịch từ Excel")
        self.setWindowModality(Qt.WindowModal)
        self.setFixedSize(1060, 640)
        self.reader = Reader()
        self.reader.done.connect(self.received)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 16)
        outer.setSpacing(12)
        outer.addWidget(label("Nhập lịch từ Excel", "pageTitle"))
        head = QHBoxLayout()
        head.setSpacing(8)
        self.file_name = ElidedLabel("", "muted", Qt.ElideMiddle)
        head.addWidget(self.file_name, 1)
        self.sheets = QComboBox()
        self.sheets.setFixedWidth(190)
        self.sheets.activated.connect(lambda _index: self.read())
        self.sheets.hide()
        head.addWidget(self.sheets)
        self.open_button = button("Mở file", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.path))))
        self.open_button.setToolTip("Mở bằng Excel để sửa; lưu xong bấm “Đọc lại file”")
        self.again_button = button("Đọc lại file", self.read)
        self.other_button = button("Chọn file khác…", self.other_file)
        for widget in (self.open_button, self.again_button, self.other_button):
            head.addWidget(widget)
        outer.addLayout(head)
        self.effect = ElidedLabel("", "muted")
        outer.addWidget(self.effect)
        counts = QHBoxLayout()
        counts.setSpacing(8)
        self.good, self.warned, self.wrong = Pill("", "live"), Pill("", "warn"), Pill("", "error")
        for widget in (self.good, self.warned, self.wrong):
            counts.addWidget(widget)
        counts.addStretch(1)
        self.only_problems = QCheckBox("Chỉ hiện dòng cần xem")
        self.only_problems.toggled.connect(self.first_page)
        counts.addWidget(self.only_problems)
        outer.addLayout(counts)
        self.table = DataTable(["Dòng", "Tên live", "Video", "Cách phát", "Thời lượng", "Bắt đầu", "Kết quả", "Cần xem"],
                               [7, 19, 15, 12, 11, 12, 12, 26], row_height=36)
        self.table.capacityChanged.connect(lambda _rows: self.render())
        self.table.selectionModel().selectionChanged.connect(lambda *_args: self.explain())
        outer.addWidget(self.table, 1)
        self.message = label("", "notice", wrap=True)
        self.message.setFixedHeight(48)
        self.message.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.message.setTextFormat(Qt.PlainText)
        outer.addWidget(self.message)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.previous = button("", lambda: self.turn(-1), glyph="prev")
        self.position = label("1 / 1")
        self.position.setAlignment(Qt.AlignCenter)
        self.position.setFixedWidth(56)
        self.following = button("", lambda: self.turn(1), glyph="next")
        for widget in (self.previous, self.following):
            widget.setProperty("size", "small")
            widget.setFixedWidth(32)
        for widget in (self.previous, self.position, self.following):
            footer.addWidget(widget)
        footer.addStretch(1)
        footer.addWidget(button("Hủy", self.reject))
        self.accept_button = button("Nhập", self.accept, "primary")
        footer.addWidget(self.accept_button)
        outer.addLayout(footer)
        if result is None:
            self.read()
        else:
            self.file_name.setText(str(path))
            self.render()
            self.received(self.generation, result)

    # ------------------------------------------------------------------ reading
    def read(self) -> None:
        self.generation += 1
        self.schedule = self.plan = None
        self.file_name.setText(str(self.path))
        self.render()
        self.show_message("Đang đọc file…")
        self.reader.start(self.generation, self.path, [self.path.parent, self.library], self.sheets.currentText())

    def other_file(self) -> None:
        path = self.choose_file()
        if path:
            self.path = Path(path)
            self.sheets.clear()
            self.read()

    def received(self, generation: int, result: object) -> None:
        if generation != self.generation:
            return
        if isinstance(result, str):
            self.show_message(result, "error")
            return
        names, self.schedule = result
        self.sheets.clear()
        self.sheets.addItems(names)
        self.sheets.setCurrentText(self.schedule.sheet)
        self.sheets.setVisible(len(names) > 1)
        self.evaluate()
        if self.isVisible() and len(names) == 1 and self.plan.clean:
            self.accept()  # everything has been corrected: as if it had been so from the start

    # ------------------------------------------------------------------ showing
    def evaluate(self) -> None:
        self.plan = self.make_plan(self.schedule)
        self.first_page()

    def first_page(self, *_args) -> None:
        self.page = 0
        self.table.clearSelection()
        self.render()
        self.explain()

    def turn(self, step: int) -> None:
        self.page += step
        self.table.clearSelection()
        self.render()

    def render(self) -> None:
        plan = self.plan
        lines = plan.lines if plan else []
        good = plan.good if plan else []
        warned, wrong = sum(bool(line.warnings) for line in good), len(lines) - len(good)
        for pill, amount, tone, text in ((self.good, len(good), "live", "nhập được"), (self.warned, warned, "warn", "cần xem lại"),
                                         (self.wrong, wrong, "error", "lỗi, sẽ bỏ qua")):
            pill.set(f"{amount} dòng {text}", tone if amount else "neutral")
        shown = [line for line in lines if line.errors or line.warnings] if self.only_problems.isChecked() else lines
        visible, self.page, pages = paginate(shown, self.page, max(1, self.table.capacity or 8))
        self.table.rows_model.replace([self.table_row(line) for line in visible])
        self.position.setText(f"{self.page + 1} / {pages}")
        self.previous.setEnabled(self.page > 0)
        self.following.setEnabled(self.page + 1 < pages)
        self.accept_button.setText(f"Nhập {len(good)} live, bỏ {wrong} dòng lỗi" if wrong and good else f"Nhập {len(good)} live")
        self.accept_button.setEnabled(bool(good))
        have = self.count()
        self.effect.setText((f"File này sẽ thay toàn bộ {have} live đang có trong bảng. " if have else "")
                            + "Sửa dòng lỗi trong Excel, lưu lại rồi bấm “Đọc lại file”; hết lỗi là tự nhập.")

    def table_row(self, line: schedule_file.PlannedLine) -> dict[str, Any]:
        row = line.row
        videos = row["videos"]
        video = "" if not videos else f"{len(videos)} video" if len(videos) > 1 else "Link Google Drive" if is_link(videos[0]) else Path(videos[0]).name
        reasons = [*line.errors, *line.warnings]
        text, tone = ("Lỗi", "error") if line.errors else ("Đạt", "live")
        if not line.errors and line.warnings:
            tone = "warn"
        length = show_duration(row["duration"]) or "—" if row["mode"] == "repeat_duration" else "—"
        cells = [str(line.number), row["name"] or "(chưa có tên)", video or "—", MODE_NAMES.get(row["mode"], ""), length,
                 show_start(row["startAt"]) if row["startAt"] else "Thủ công", text, " · ".join(reasons)]
        full = "\n".join(reasons)
        return {"key": f"line:{line.number}", "cells": cells, "pill": {6: tone}, "strong": False, "line": line,
                "tone": {0: "muted", 7: "error" if line.errors else "muted"},
                "tooltips": [f"Dòng {line.number} trong file", cells[1], "\n".join(videos[:12]), cells[3], cells[4], row["startAt"], full or text, full]}

    def explain(self) -> None:
        """The chosen line in full, else what stands out in the file."""
        index = self.table.currentIndex()
        if self.plan is None:
            return
        if index.isValid() and self.table.selectionModel().hasSelection():
            line = self.table.rows_model.rows[index.row()]["line"]
            reasons = [*line.errors, *line.warnings]
            self.show_message(f"Dòng {line.number}: " + ("; ".join(reasons) + "." if reasons else "đủ thông tin."),
                              "error" if line.errors else "warn" if reasons else "neutral")
            return
        notes = []
        if not self.plan.lines:
            self.show_message("File chưa có live nào. Điền mỗi live một dòng dưới dòng tiêu đề, lưu lại rồi bấm “Đọc lại file”.", "warn")
            return
        if self.schedule.unknown:
            notes.append("Cột không dùng: " + ", ".join(self.schedule.unknown[:6]) + ("…" if len(self.schedule.unknown) > 6 else ""))
        if self.schedule.truncated:
            notes.append(f"File quá dài; chỉ đọc {workbook.MAX_ROWS} dòng đầu")
        self.show_message(". ".join([*notes, "Bấm vào một dòng để xem đủ lý do"]) + ".")

    def show_message(self, text: str, tone: str = "neutral") -> None:
        background, color = TONES[tone]
        self.message.setStyleSheet(f"background: {background}; color: {color}; padding: 6px 12px; border-radius: 8px; font-size: 12px;")
        self.message.setText(text if len(text) <= 330 else text[:329] + "…")
        self.message.setToolTip(text)

    def done(self, result: int) -> None:
        self.generation += 1  # whatever still arrives belongs to a closed window
        super().done(result)
