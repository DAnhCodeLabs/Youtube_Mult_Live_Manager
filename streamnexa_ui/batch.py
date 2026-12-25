"""The batch page: a spreadsheet-like table with one live per row.

It only edits and shows. The engine keeps the draft (keys sealed), judges every row and does the
scheduling; this page sends the whole table shortly after each change and renders what comes back.
The table never scrolls: rows that do not fit go to the next page.
"""
from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from PySide2.QtCore import QAbstractTableModel, QDateTime, QEvent, QItemSelection, QItemSelectionModel, QModelIndex, QRect, Qt, QTimer, Signal
from PySide2.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPen
from PySide2.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFrame, QHBoxLayout,
                               QHeaderView, QLineEdit, QMenu, QSpinBox, QStyle, QStyledItemDelegate, QTableView, QVBoxLayout, QWidget)

from .dialogs import PlaylistDialog, VideoPicker, format_clock
from .import_dialog import ExcelPicker, ImportDialog, Reader, is_schedule_file
from .schedule_book import write_schedule
from .schedule_file import Plan, Schedule, build_plan
from .sheet import (MODE_NAMES, MODES, START_FORMAT, format_table, is_link, looks_like_video, parse_duration, parse_mode,
                    parse_start, parse_table, parse_videos, show_duration, show_start)
from .theme import ACCENT, ACCENT_SOFT, BORDER, BORDER_STRONG, GROUND, MUTED, SURFACE, SURFACE_ALT, TEXT, TONES
from .widgets import ElidedLabel, ScheduleToggle, ask, button, card, icon, label

HEADERS = ("#", "Tên live", "Khóa luồng", "Video", "Cách phát", "Thời lượng", "Bắt đầu", "Kiểm tra")
WIDTHS = (30, 158, 94, 164, 112, 90, 128, 96)
NUMBER, NAME, KEY, VIDEO, MODE, DURATION, START, STATE = range(8)
BUTTONS = {VIDEO: "video", START: "clock"}  # cells that open a window, drawn as buttons
FIELDS = {NAME: "name", KEY: "key", VIDEO: "videos", MODE: "mode", DURATION: "duration", START: "startAt"}
MAX_ROWS = 100
ROW_HEIGHT = 34
UNDO_LIMIT = 60
SAVE_DELAY_MS = 500
LEVEL_TONES = {"ok": "live", "warn": "warn", "error": "error", "busy": "info", "todo": "neutral"}
DEFAULT_DURATION = "01:00:00.000"
NAME_FIRST = "Nhập tên live ở dòng này trước, rồi mới chọn được video, giờ và cách phát."


def new_row(**values: Any) -> dict[str, Any]:
    return {"uid": uuid.uuid4().hex, "name": "", "key": "", "keySaved": False, "keyHint": "", "keyFrom": "", "keyCleared": False,
            "videos": [], "order": "sequential", "mode": "repeat_duration", "duration": DEFAULT_DURATION, "startAt": "", **values}


def is_blank(row: dict[str, Any]) -> bool:
    return not (row["name"] or row["key"] or row["keySaved"] or row["keyFrom"] or row["videos"] or row["startAt"])


def number_is_next(page: "BatchPage", view_row: int) -> bool:
    """The first unused line: it shows, greyed, which cells will become buttons."""
    number = page.offset + view_row
    first = next((index for index, row in enumerate(page.rows) if is_blank(row)), len(page.rows))
    return number == first and number < MAX_ROWS


def has_key(row: dict[str, Any]) -> bool:
    return bool(row["key"] or row["keyFrom"] or (row["keySaved"] and not row["keyCleared"]))


class SheetModel(QAbstractTableModel):
    """One page of the document; rows past its end are the empty lines people type into."""
    def __init__(self, page: "BatchPage") -> None:
        super().__init__(page)
        self.page = page

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802,B008 - Qt naming
        return 0 if parent.isValid() else self.page.capacity

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802,B008
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal and 0 <= section < len(HEADERS):
            if role == Qt.DisplayRole:
                return HEADERS[section]
            if role == Qt.TextAlignmentRole:
                return int((Qt.AlignCenter if section == NUMBER else Qt.AlignLeft) | Qt.AlignVCenter)
        return None

    def flags(self, index):
        if not index.isValid() or self.page.offset + index.row() >= MAX_ROWS:
            return Qt.NoItemFlags
        result = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if index.column() in FIELDS and not self.page.locked and self.page.editable(index.row(), index.column()):
            result |= Qt.ItemIsEditable
        return result

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.page.row_at(index.row())
        if role == Qt.DisplayRole:
            return self.page.cell_text(index.row(), index.column())
        if role == Qt.ToolTipRole:
            return self.page.cell_hint(index.row(), index.column())
        if role == Qt.EditRole and row is not None and index.column() in FIELDS:
            return self.page.edit_text(row, index.column())
        return None

    def setData(self, index, value, role=Qt.EditRole) -> bool:  # noqa: N802
        if role != Qt.EditRole or not index.isValid() or index.column() not in FIELDS:
            return False
        return self.page.type_into(index.row(), index.column(), str(value))

    def reload(self) -> None:
        self.beginResetModel()
        self.endResetModel()
        self.page.table.fit_rows()

    def refresh(self) -> None:
        self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount() - 1, len(HEADERS) - 1))


class SheetDelegate(QStyledItemDelegate):
    def __init__(self, page: "BatchPage") -> None:
        super().__init__(page)
        self.page = page

    def paint(self, painter: QPainter, option, index) -> None:
        page, column = self.page, index.column()
        row, document_row = page.row_at(index.row()), page.offset + index.row()
        rect = QRect(option.rect)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        enabled = page.editable(index.row(), column) or column in (NUMBER, STATE)
        ground = SURFACE_ALT if column == NUMBER or document_row >= MAX_ROWS else ACCENT_SOFT if selected else SURFACE
        if row is not None and not selected and page.cell_missing(row, column):
            ground = "#FFF9EC"
        painter.fillRect(rect, QColor(ground))
        painter.setPen(QPen(QColor(BORDER), 1))
        painter.drawLine(rect.topRight(), rect.bottomRight())
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        if index == page.table.currentIndex() and page.table.hasFocus() and column in FIELDS:
            painter.setPen(QPen(QColor(ACCENT), 2))
            painter.drawRect(rect.adjusted(1, 1, -2, -2))
        text = str(index.data(Qt.DisplayRole) or "")
        font = QFont(option.font)
        inner = rect.adjusted(9, 0, -7, 0)
        if column == STATE and row is not None and text:
            tone = page.row_tone(row)
            background, color = TONES[tone]
            font.setPixelSize(11)
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)
            metrics = QFontMetrics(font)
            pill = QRect(rect.x() + 6, rect.center().y() - 10, min(metrics.horizontalAdvance(text) + 14, rect.width() - 12), 21)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(background))
            painter.drawRoundedRect(pill, 10, 10)
            painter.setPen(QColor(color))
            painter.drawText(pill, Qt.AlignCenter, metrics.elidedText(text, Qt.ElideRight, pill.width() - 8))
        else:
            font.setPixelSize(12)
            faint = row is None or not enabled or column == NUMBER or False
            painter.setFont(font)
            if column in BUTTONS:
                self._button(painter, rect, column, text, page.button_state(index.row(), column))
                painter.restore()
                return
            if column == MODE and row is not None and enabled:
                self._chevron(painter, rect)
                inner.setRight(rect.right() - 20)
            painter.setPen(QColor(MUTED if faint else TEXT))
            align = Qt.AlignCenter if column == NUMBER else Qt.AlignVCenter | Qt.AlignLeft
            painter.drawText(rect if column == NUMBER else inner, int(align), QFontMetrics(font).elidedText(text, Qt.ElideRight, inner.width() if column != NUMBER else rect.width()))
        painter.restore()

    @staticmethod
    def _chevron(painter: QPainter, rect: QRect) -> None:
        x, y = rect.right() - 12, rect.center().y() + 1
        painter.setPen(QPen(QColor(MUTED), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)

    @staticmethod
    def _button(painter: QPainter, rect: QRect, column: int, text: str, state: str) -> None:
        """A cell that opens a window looks like the button it is: blue asks for a choice, white shows it."""
        if state == "none":
            return
        fill, edge, color = {"choose": (ACCENT_SOFT, "#A9C5F5", ACCENT), "set": (SURFACE, BORDER_STRONG, TEXT),
                             "off": (SURFACE_ALT, BORDER, "#9AA8B9")}[state]
        box = QRect(rect.x() + 4, rect.center().y() - 12, rect.width() - 9, 25)
        painter.setPen(QPen(QColor(edge), 1))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(box, 6, 6)
        icon(BUTTONS[column], color if state != "set" else MUTED, 14).paint(painter, QRect(box.x() + 7, box.center().y() - 6, 14, 14))
        painter.setPen(QColor(color))
        words = QRect(box.x() + 26, box.y(), box.width() - 31, box.height())
        painter.drawText(words, int(Qt.AlignVCenter | Qt.AlignLeft),
                         painter.fontMetrics().elidedText(text, Qt.ElideMiddle if column == VIDEO else Qt.ElideRight, words.width()))

    def createEditor(self, parent, option, index):  # noqa: N802
        column = index.column()
        if column == MODE:
            editor = QComboBox(parent)
            for name, value in MODES:
                editor.addItem(name, value)
            editor.setObjectName("sheetEditor")
            editor.activated.connect(lambda _index, widget=editor: self._finish(widget))
            QTimer.singleShot(0, editor.showPopup)
            return editor
        editor = QLineEdit(parent)
        editor.setObjectName("sheetEditor")
        editor.setMaxLength({NAME: 200, KEY: 256, DURATION: 14, START: 20}.get(column, 2048))
        if column == KEY:
            editor.setEchoMode(QLineEdit.Password)
        hints = {KEY: "Dán khóa luồng", DURATION: "HH:MM:SS.mmm", START: "20:00 hoặc 25/12 20:00", NAME: "Tên livestream"}
        editor.setPlaceholderText(hints.get(column, ""))
        return editor

    def _finish(self, editor: QWidget) -> None:
        self.commitData.emit(editor)
        self.closeEditor.emit(editor, QStyledItemDelegate.NoHint)

    def setEditorData(self, editor, index) -> None:  # noqa: N802
        text = str(index.data(Qt.EditRole) or "")
        if isinstance(editor, QComboBox):
            editor.setCurrentIndex(max(0, editor.findData(text or "repeat_duration")))
        else:
            editor.setText(text)
            editor.selectAll()

    def setModelData(self, editor, model, index) -> None:  # noqa: N802
        if isinstance(editor, QComboBox):
            model.setData(index, editor.currentData())
        elif editor.isModified():
            model.setData(index, editor.text())
        elif index.column() == DURATION:
            model.setData(index, editor.text())

    def updateEditorGeometry(self, editor, option, index) -> None:  # noqa: N802
        editor.setGeometry(option.rect.adjusted(0, 0, -1, -1))


class SheetTable(QTableView):
    capacityChanged = Signal(int)
    COMMANDS = ((QKeySequence.Copy, "copy"), (QKeySequence.Paste, "paste"), (QKeySequence.Cut, "cut"), (QKeySequence.Undo, "undo"),
                (QKeySequence.Redo, "redo"))

    def __init__(self, page: "BatchPage") -> None:
        super().__init__(page)
        self.page = page
        self.setObjectName("sheet")
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setTabKeyNavigation(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)  # clicks and keys decide below
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setAutoScroll(False)
        self.setMouseTracking(True)
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.verticalHeader().setMinimumSectionSize(20)
        header = self.horizontalHeader()
        header.setFixedHeight(34)
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setMinimumSectionSize(24)
        header.setSectionResizeMode(QHeaderView.Fixed)

    def scrollTo(self, *_args) -> None:  # noqa: N802 - one page always fits
        return

    def wheelEvent(self, event) -> None:  # noqa: N802
        self.page.change_page(-1 if event.angleDelta().y() > 0 else 1)
        event.accept()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.fit()

    def fit(self) -> None:
        available, used, total = self.viewport().width(), 0, sum(WIDTHS)
        for column, weight in enumerate(WIDTHS):
            size = available - used if column == len(WIDTHS) - 1 else available * weight // total
            self.setColumnWidth(column, size)
            used += size
        height = self.viewport().height()
        rows = max(1, height // ROW_HEIGHT)
        if rows != self.page.capacity:
            self.capacityChanged.emit(rows)
        self.fit_rows()

    def fit_rows(self) -> None:
        """Share the leftover pixels so the last line ends exactly at the frame."""
        height, rows = self.viewport().height(), max(1, self.model().rowCount())
        for row in range(rows):
            self.setRowHeight(row, max(20, height // rows + (row < height % rows)))

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        super().mouseMoveEvent(event)
        index = self.indexAt(event.pos())
        opens = index.isValid() and (index.column() in BUTTONS or index.column() == MODE) and self.page.can_open(index.row())
        self.viewport().setCursor(Qt.PointingHandCursor if opens else Qt.ArrowCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        super().mouseReleaseEvent(event)
        index = self.indexAt(event.pos())
        if (event.button() == Qt.LeftButton and event.modifiers() == Qt.NoModifier and index.isValid()
                and len(self.selectedIndexes()) == 1 and index == self.currentIndex()):
            self.page.activate_cell(index)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self.page.menu.popup(event.globalPos())
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.pos())
        if event.button() == Qt.LeftButton and index.isValid() and index.column() in (NAME, KEY) and index.flags() & Qt.ItemIsEditable:
            self.edit(index)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        for sequence, command in self.COMMANDS:
            if event.matches(sequence):
                getattr(self.page, command)()
                return
        index = self.currentIndex()
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.page.clear_cells()
        elif event.key() == Qt.Key_D and event.modifiers() == Qt.ControlModifier:
            self.page.fill_down()
        elif event.key() == Qt.Key_PageDown:
            self.page.change_page(1)
        elif event.key() == Qt.Key_PageUp:
            self.page.change_page(-1)
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_F2) and index.isValid():
            self.page.activate_cell(index, keyboard=True)
        elif (event.text() and event.text().isprintable() and not event.modifiers() & (Qt.ControlModifier | Qt.AltModifier)
              and index.isValid() and index.column() in (NAME, KEY, DURATION, START) and index.flags() & Qt.ItemIsEditable):
            # Typing replaces the cell, as in any spreadsheet.
            self.edit(index)
            editor = self.indexWidget(index) or QApplication.focusWidget()
            if isinstance(editor, QLineEdit):
                editor.selectAll()
                editor.insert(event.text())
        elif event.key() == Qt.Key_Down and index.isValid() and index.row() == self.model().rowCount() - 1:
            self.page.change_page(1, column=index.column())
        elif event.key() == Qt.Key_Up and index.isValid() and index.row() == 0 and self.page.offset:
            self.page.change_page(-1, column=index.column(), bottom=True)
        else:
            super().keyPressEvent(event)


class _SmallDialog(QDialog):
    def __init__(self, parent: QWidget, title: str, hint: str, accept_text: str) -> None:
        super().__init__(parent)
        self.setObjectName("streamDialog")
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModal)
        self.setFixedWidth(430)
        self.outer = QVBoxLayout(self)
        self.outer.setContentsMargins(22, 18, 22, 16)
        self.outer.setSpacing(12)
        self.outer.addWidget(label(title, "cardTitle"))
        self.outer.addWidget(label(hint, "muted", wrap=True))
        self.body = QVBoxLayout()
        self.body.setSpacing(10)
        self.outer.addLayout(self.body)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)
        footer.addWidget(button("Hủy", self.reject))
        self.ok = button(accept_text, self.accept, "primary")
        self.ok.setDefault(True)
        footer.addWidget(self.ok)
        self.outer.addLayout(footer)

    def line(self, caption: str, *widgets: QWidget) -> None:
        row = QHBoxLayout()
        row.setSpacing(8)
        name = label(caption, "fieldLabel")
        name.setFixedWidth(120)
        row.addWidget(name)
        for widget in widgets:
            row.addWidget(widget, 0 if isinstance(widget, ScheduleToggle) else 1)
        if isinstance(widgets[-1], ScheduleToggle):
            row.addStretch(1)
        self.body.addLayout(row)


def date_time_edit(value: str) -> QDateTimeEdit:
    editor = QDateTimeEdit()
    editor.setDisplayFormat("dd-MM-yyyy HH:mm:ss")
    editor.setCalendarPopup(True)
    moment = QDateTime.fromString(value, "dd-MM-yyyy HH:mm:ss")
    if not moment.isValid():
        now = datetime.now() + timedelta(minutes=10)
        now = (now - timedelta(minutes=now.minute % 5)).replace(second=0)
        moment = QDateTime.fromString(now.strftime(START_FORMAT), "dd-MM-yyyy HH:mm:ss")
    editor.setDateTime(moment)
    return editor


class StartDialog(_SmallDialog):
    """The same two choices as the single-live form: by hand or on schedule."""
    def __init__(self, parent: QWidget, value: str, count: int) -> None:
        super().__init__(parent, "Giờ bắt đầu", f"Áp dụng cho {count} live đang chọn." if count > 1 else "Chọn cách bắt đầu live này.", "Xong")
        self.schedule = ScheduleToggle()
        self.at = date_time_edit(value)
        self.schedule.setChecked(True)
        self.schedule.toggled.connect(self.at.setEnabled)
        self.line("Bắt đầu", self.schedule)
        self.line("Ngày giờ", self.at)
        self.body.addWidget(label("“Thủ công”: chỉ lưu, bạn tự bấm Bắt đầu ở trang Livestream.", "muted", wrap=True))

    def value(self) -> str:
        return self.at.dateTime().toString("dd-MM-yyyy HH:mm:ss") if self.schedule.isChecked() else ""


class FillTimesDialog(_SmallDialog):
    def __init__(self, parent: QWidget, value: str, count: int) -> None:
        super().__init__(parent, "Điền giờ bắt đầu", f"Điền lần lượt cho {count} live, từ trên xuống.", "Điền giờ")
        self.at = date_time_edit(value)
        self.step = QSpinBox()
        self.step.setRange(0, 7 * 24 * 60)
        self.step.setValue(10)
        self.step.setSuffix(" phút")
        self.count = count
        self.line("Live đầu tiên", self.at)
        self.line("Mỗi live cách nhau", self.step)
        self.preview = label("", "notice")
        self.body.addWidget(self.preview)
        self.at.dateTimeChanged.connect(self.render)
        self.step.valueChanged.connect(self.render)
        self.render()

    def values(self) -> list[str]:
        first = self.at.dateTime().toPython()
        return [(first + timedelta(minutes=self.step.value() * number)).strftime(START_FORMAT) for number in range(self.count)]

    def render(self, *_args) -> None:
        values = self.values()
        self.preview.setText(f"Từ {show_start(values[0])} đến {show_start(values[-1])}")


class DefaultsDialog(_SmallDialog):
    def __init__(self, parent: QWidget, defaults: dict[str, Any]) -> None:
        super().__init__(parent, "Cài đặt chung", "Áp dụng cho mọi live trong bảng.", "Lưu")
        self.recovery = QSpinBox()
        self.recovery.setRange(1, 1440)
        self.recovery.setSuffix(" phút")
        self.recovery.setValue(int(defaults["recoveryTimeoutSeconds"]) // 60)
        self.line("Phục hồi tối đa", self.recovery)
        self.backup = QCheckBox("Tự chuyển sang server dự phòng của YouTube")
        self.backup.setStyleSheet("font-weight: 400;")
        self.backup.setChecked(bool(defaults["backupIngest"]))
        self.body.addWidget(self.backup)

    def value(self) -> dict[str, Any]:
        return {"recoveryTimeoutSeconds": self.recovery.value() * 60, "backupIngest": self.backup.isChecked()}


class BatchPage(QWidget):
    """`host` is the main window: request(), dialogs, inspect_for_dialog(), request_for_dialog(), paths, online."""
    def __init__(self, host: Any) -> None:
        super().__init__(host)
        self.host = host
        self.rows: list[dict[str, Any]] = []
        self.defaults: dict[str, Any] = {"backupIngest": True, "recoveryTimeoutSeconds": 1800}
        self.offset = 0
        self.capacity = 8
        self.loaded = False
        self.dirty = False
        self.saving = False
        self.problem = ""
        self.revision = 0          # of the table on screen
        self.state: dict[str, Any] = {}
        self.locked = False        # while the engine schedules
        self.undo_stack: list[tuple[list[dict], int]] = []
        self.redo_stack: list[tuple[list[dict], int]] = []
        self.seen_report = ""
        self.notice = ""
        self.retry = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.importing = False
        self.excel_button = button("Excel", lambda: None, glyph="grid")
        self.excel_button.setToolTip("Nhập lịch từ file Excel, lấy file mẫu hoặc xuất bảng này")
        self.excel_menu = QMenu(self.excel_button)
        self.import_action = self.excel_menu.addAction("Nhập từ file Excel…")
        self.import_action.triggered.connect(lambda _checked=False: self.import_excel())
        self.excel_menu.addSeparator()
        self.template_action = self.excel_menu.addAction("Lấy file mẫu để điền")
        self.template_action.triggered.connect(lambda _checked=False: self.save_template())
        self.export_action = self.excel_menu.addAction("Xuất bảng này ra Excel")
        self.export_action.triggered.connect(lambda _checked=False: self.export_excel())
        self.excel_menu.addSeparator()
        self.excel_menu.addAction("Mở thư mục file Excel").triggered.connect(lambda _checked=False: self.host.open_folder(self.excel_folder()))
        self.excel_button.setMenu(self.excel_menu)
        self.setAcceptDrops(True)
        self.from_videos_button = button("Thêm từ video…", self.add_from_videos, glyph="plus")
        self.from_videos_button.setToolTip("Chọn nhiều video: mỗi video thành một dòng")
        self.delete_button = button("Xóa dòng", self.delete_rows)
        for widget in (self.excel_button, self.from_videos_button, self.delete_button):
            tools.addWidget(widget)
        tools.addStretch(1)
        # Everything used now and then: a right click on the table, or its key.
        self.menu = QMenu(self)
        self.copy_action, self.down_action, self.times_action, self.undo_action, self.redo_action, self.defaults_action = (
            self._menu_action(text, run) for text, run in (
                ("Nhân đôi dòng", self.duplicate), ("Điền xuống\tCtrl+D", self.fill_down), ("Điền giờ cách đều…", self.fill_times),
                ("Hoàn tác\tCtrl+Z", self.undo), ("Làm lại\tCtrl+Y", self.redo), ("Cài đặt chung…", self.edit_defaults)))
        self.menu.insertSeparator(self.undo_action)
        self.menu.insertSeparator(self.defaults_action)
        for number in range(tools.count()):
            widget = tools.itemAt(number).widget()
            if widget is not None:
                widget.setProperty("size", "small")
        self.excel_button.setMinimumWidth(98)  # Qt leaves the menu arrow out of the size hint
        layout.addLayout(tools)

        frame = card()
        inside = QVBoxLayout(frame)
        inside.setContentsMargins(1, 1, 1, 1)
        inside.setSpacing(0)
        self.table = SheetTable(self)
        self.model = SheetModel(self)
        self.table.setModel(self.model)
        self.table.setItemDelegate(SheetDelegate(self))
        self.table.capacityChanged.connect(self.set_capacity)
        self.table.selectionModel().selectionChanged.connect(lambda *_args: self.render_side())
        self.table.selectionModel().currentChanged.connect(lambda *_args: self.moved())
        inside.addWidget(self.table, 1)
        footer = QFrame()
        footer.setObjectName("tableFooter")
        footer.setFixedHeight(42)
        bar = QHBoxLayout(footer)
        bar.setContentsMargins(14, 0, 12, 0)
        bar.setSpacing(8)
        self.summary = ElidedLabel("", "muted")
        bar.addWidget(self.summary, 1)
        self.saved = label("", "muted")
        self.saved.setFixedWidth(82)
        self.saved.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addWidget(self.saved)
        self.previous = button("", lambda: self.change_page(-1), glyph="prev")
        self.following = button("", lambda: self.change_page(1), glyph="next")
        self.position = label("1 / 1")
        self.position.setStyleSheet("font-size: 12px; font-weight: 600; padding: 0 4px;")
        self.position.setAlignment(Qt.AlignCenter)
        self.position.setFixedWidth(52)
        for widget, tip in ((self.previous, "Trang trước"), (self.following, "Trang sau")):
            widget.setProperty("size", "small")
            widget.setFixedWidth(32)
            widget.setToolTip(tip)
        for widget in (self.previous, self.position, self.following):
            bar.addWidget(widget)
        inside.addWidget(footer)
        layout.addWidget(frame, 1)
        self.message = label("", "notice", wrap=True)
        self.message.setFixedHeight(48)
        self.message.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.message.setTextFormat(Qt.PlainText)
        layout.addWidget(self.message)

        self.check_button = button("Kiểm tra lại", self.check_again)
        self.schedule_button = button("Lên lịch", self.schedule, "primary")
        # Wide enough for its longest text: the caption changes with the table and must never be cut.
        font = QFont(self.schedule_button.font())
        font.setPixelSize(13)
        font.setWeight(QFont.DemiBold)
        self.schedule_button.setFixedWidth(QFontMetrics(font).horizontalAdvance("Lên lịch 100 · Lưu 100") + 44)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self.save)
        self.render_side()

    def _menu_action(self, text: str, run: Callable[[], None]):
        action = self.menu.addAction(text)
        action.triggered.connect(lambda _checked=False: run())
        return action

    # ------------------------------------------------------------------ cells
    def row_at(self, view_row: int) -> dict[str, Any] | None:
        number = self.offset + view_row
        return self.rows[number] if 0 <= number < len(self.rows) else None

    def editable(self, view_row: int, column: int) -> bool:
        if column not in FIELDS or self.offset + view_row >= MAX_ROWS:
            return False
        row = self.row_at(view_row)
        return column != DURATION or row is None or row["mode"] == "repeat_duration"

    def entry(self, row: dict[str, Any]) -> dict[str, Any]:
        """The engine's verdict, if it is about the table on screen."""
        if self.dirty or self.state.get("revision") != self.revision:
            return {}
        return (self.state.get("rows") or {}).get(row["uid"]) or {}

    def cell_missing(self, row: dict[str, Any], column: int) -> bool:
        if is_blank(row):
            return False
        return ((column == NAME and not row["name"]) or (column == KEY and not has_key(row)) or (column == VIDEO and not row["videos"])
                or (column == DURATION and row["mode"] == "repeat_duration" and parse_duration(row["duration"]) is None)
                or (column == START and bool(row["startAt"]) and parse_start(row["startAt"]) is None))

    def cell_text(self, view_row: int, column: int) -> str:
        row = self.row_at(view_row)
        if column == NUMBER:
            number = self.offset + view_row + 1
            return str(number) if number <= MAX_ROWS else ""
        if row is None:
            return {VIDEO: "Chọn video", START: "Chọn giờ"}.get(column, "") if number_is_next(self, view_row) else ""
        if column == NAME:
            return row["name"]
        if column == KEY:
            hint = row["key"][-4:] if len(row["key"]) >= 12 else "" if row["key"] else row["keyHint"]
            return ("•••• " + hint).strip() if has_key(row) else ""
        if column == VIDEO:
            return self.video_text(row)
        if column == MODE:
            return MODE_NAMES.get(row["mode"], "")
        if column == DURATION:
            if row["mode"] == "repeat_forever":
                return "Tới khi dừng"
            if row["mode"] == "once":
                length = self.entry(row).get("videoMs")
                return format_clock(length) if length else "Hết video"
            return show_duration(row["duration"])
        if column == START:
            return show_start(row["startAt"]) if row["startAt"] else "Thủ công"
        if is_blank(row):
            return ""
        return str(self.entry(row).get("text") or ("Đang kiểm tra" if self.host.online else "Chờ engine"))

    @staticmethod
    def video_text(row: dict[str, Any]) -> str:
        videos = row["videos"]
        if not videos:
            return "Chọn video"
        if len(videos) > 1:
            return f"{len(videos)} video" + (" · ngẫu nhiên" if row["order"] == "shuffle" else "")
        return "Link Google Drive" if is_link(videos[0]) else Path(videos[0]).name

    def can_open(self, view_row: int) -> bool:
        """Lists and windows open only on a line that has a name, so a click made just to look opens nothing."""
        row = self.row_at(view_row)
        return bool(row and row["name"]) and not self.locked

    def button_state(self, view_row: int, column: int) -> str:
        """'choose' (nothing chosen yet), 'set', 'off' (no name yet) or 'none' (an unused line)."""
        row = self.row_at(view_row)
        if row is None or is_blank(row):
            return "off" if number_is_next(self, view_row) else "none"
        if not self.can_open(view_row):
            return "off"
        return "choose" if column == VIDEO and not row["videos"] else "set"

    def cell_hint(self, view_row: int, column: int) -> str:
        row = self.row_at(view_row)
        if (column in BUTTONS or column == MODE) and not (row and row["name"]):
            return NAME_FIRST if self.button_state(view_row, VIDEO) == "off" else ""
        if column == START and not row["startAt"]:
            return "Chưa đặt giờ: bạn tự bấm Bắt đầu ở trang Livestream. Bấm để đặt giờ."
        if row is None:
            return ""
        if column == VIDEO and row["videos"]:
            names = [video if is_link(video) else Path(video).name for video in row["videos"]]
            return "\n".join(names[:12]) + (f"\n… và {len(names) - 12} video khác" if len(names) > 12 else "")
        if column == KEY:
            return "Khóa được mã hóa và không hiện lại" if has_key(row) else "Dán khóa luồng từ YouTube Studio"
        if column == STATE:
            return "\n".join(self.entry(row).get("messages") or [])
        if column == START and row["startAt"]:
            return row["startAt"]
        if column == DURATION and row["mode"] == "once":
            return "Tự tính theo độ dài video"
        return self.cell_text(view_row, column)

    def row_tone(self, row: dict[str, Any]) -> str:
        return LEVEL_TONES.get(str(self.entry(row).get("level")), "neutral")

    @staticmethod
    def edit_text(row: dict[str, Any], column: int) -> str:
        if column == KEY:
            return row["key"]
        if column == VIDEO:
            return "\n".join(row["videos"])
        if column == START:
            return show_start(row["startAt"]) if row["startAt"] else ""
        return str(row[FIELDS[column]])

    # ------------------------------------------------------------------ changes
    def snapshot(self) -> None:
        """Remember the table before a change; stored keys are never rolled back."""
        self.undo_stack.append((copy.deepcopy(self.rows), self.offset))
        del self.undo_stack[:-UNDO_LIMIT]
        self.redo_stack.clear()

    def touch(self, notice: str = "") -> None:
        """After any change: show it now, send it shortly after."""
        while self.rows and is_blank(self.rows[-1]) and len(self.rows) > self.offset + self.capacity:
            self.rows.pop()
        self.revision += 1
        self.dirty, self.notice, self.problem = True, notice, ""
        self.save_timer.start(SAVE_DELAY_MS)
        self.model.refresh()
        self.render_side()

    def ensure_row(self, view_row: int) -> dict[str, Any] | None:
        number = self.offset + view_row
        if not 0 <= number < MAX_ROWS:
            return None
        while len(self.rows) <= number:
            self.rows.append(new_row())
        return self.rows[number]

    def assign(self, row: dict[str, Any], column: int, text: str) -> bool:
        """One cell from text; False when the text does not fit the column (the cell keeps its value)."""
        text = text.strip()
        if column == NAME:
            row["name"] = " ".join(text.split())[:200]
        elif column == KEY:
            if text.startswith("••"):
                return True  # a copied mask is not a key
            row.update(key=text, keyFrom="", keyCleared=not text)
        elif column == VIDEO:
            videos = parse_videos(text)
            if not all(looks_like_video(video) for video in videos):
                return False
            row["videos"] = videos[:200]
        elif column == MODE:
            mode = parse_mode(text)
            if mode is None:
                return False
            row["mode"] = mode
        elif column == DURATION:
            if row["mode"] != "repeat_duration" or not text:
                return True
            value = parse_duration(text)
            if value is None:
                return False
            row["duration"] = value
        elif column == START:
            value = parse_start(text)
            if value is None:
                return False
            row["startAt"] = value
        return True

    def type_into(self, view_row: int, column: int, text: str) -> bool:
        if self.locked:
            return False
        existing = self.row_at(view_row)
        if existing is None and not text.strip():
            return False
        before = copy.deepcopy(self.rows)
        row = self.ensure_row(view_row)
        if row is None:
            return False
        ok = self.assign(row, column, text)
        if not ok:
            self.rows = before
            self.notice = {DURATION: "Thời lượng chưa đúng. Nhập theo HH:MM:SS, ví dụ 03:00:00.",
                           START: "Giờ bắt đầu chưa đúng. Nhập 20:00 hoặc 25/12 20:00."}.get(column, "Giá trị chưa đúng.")
            self.render_side()
            return False
        if self.rows == before:
            return True
        self.undo_stack.append((before, self.offset))
        del self.undo_stack[:-UNDO_LIMIT]
        self.redo_stack.clear()
        self.touch()
        return True

    def activate_cell(self, index: QModelIndex, keyboard: bool = False) -> None:
        """A click (or Enter): lists, times and videos open their picker; text cells wait for typing or Enter."""
        if self.locked or not self.editable(index.row(), index.column()):
            return
        column = index.column()
        if column in (VIDEO, START, MODE, DURATION) and not self.can_open(index.row()):
            self.notice = NAME_FIRST
            self.render_side()
            return
        if column == VIDEO:
            self.choose_videos(index.row())
        elif column == START:
            self.choose_start()
        elif column in (MODE, DURATION) or keyboard:
            self.table.edit(index)

    def moved(self) -> None:
        if self.notice == NAME_FIRST:
            self.notice = ""  # it was about the cell just left
        self.render_side()

    # ------------------------------------------------------------------ selection
    def selected_numbers(self) -> list[int]:
        """Document rows touched by the selection, existing ones only."""
        found = {self.offset + index.row() for index in self.table.selectionModel().selectedIndexes()}
        return sorted(number for number in found if number < len(self.rows))

    def select(self, numbers: list[int], column: int = NAME) -> None:
        if not numbers:
            return
        first = max(0, min(numbers))
        self.offset = first // self.capacity * self.capacity
        self.model.reload()
        selection = QItemSelection()
        for number in numbers:
            view = number - self.offset
            if 0 <= view < self.capacity:
                selection.select(self.model.index(view, NAME), self.model.index(view, START))
        model = self.table.selectionModel()
        model.setCurrentIndex(self.model.index(first - self.offset, column), QItemSelectionModel.NoUpdate)
        model.select(selection, QItemSelectionModel.ClearAndSelect)
        self.render_side()

    # ------------------------------------------------------------------ commands
    def add_rows(self, rows: list[dict[str, Any]], notice: str = "") -> None:
        while self.rows and is_blank(self.rows[-1]):
            self.rows.pop()
        room = MAX_ROWS - len(self.rows)
        if len(rows) > room:
            notice = f"Bảng tối đa {MAX_ROWS} live; đã bỏ {len(rows) - room} dòng cuối."
        first = len(self.rows)
        self.rows.extend(rows[:room])
        self.touch(notice)
        self.select(list(range(first, len(self.rows))))

    def library(self) -> Path:
        return self.host.paths.data / "videos"

    def add_from_videos(self) -> None:
        picker = VideoPicker(self.host, self.library(), self.library(), multi=True)
        if self.run_dialog(picker) and picker.selected_paths:
            self.snapshot()
            self.add_rows([new_row(name=Path(path).stem[:200], videos=[path]) for path in picker.selected_paths])

    # ------------------------------------------------------------------ Excel
    def excel_folder(self) -> Path:
        return self.host.paths.data / "excel"

    def pick_excel(self) -> str:
        picker = ExcelPicker(self.host, self.excel_folder(), self.excel_folder())
        return picker.selected if self.run_dialog(picker) else ""

    def import_excel(self, path: str = "") -> None:
        """The file becomes the table. A clean file goes straight in; one with mistakes shows them first."""
        if self.locked or not self.loaded or self.importing:
            return
        path = path or self.pick_excel()
        if not path:
            return
        self.importing = True
        self.notice, self.problem = f"Đang đọc {Path(path).name}…", ""
        self.render_side()
        self.reader = Reader()  # a new one each time: a late answer of an older file goes nowhere
        self.reader.done.connect(lambda _generation, result, file=Path(path): self.file_read(file, result))
        self.reader.start(0, Path(path), [Path(path).parent, self.library()], "")

    def file_read(self, path: Path, result: object) -> None:
        self.importing, self.notice = False, ""
        if self.host.closing:
            return
        if isinstance(result, tuple) and len(result[0]) == 1:
            plan = self.plan_import(result[1])
            if plan.clean:
                self.apply_import(plan)
                return
        dialog = ImportDialog(self.host, path, self.library(), lambda: sum(not is_blank(row) for row in self.rows), self.plan_import, self.pick_excel, result)
        if self.run_dialog(dialog) and dialog.schedule is not None:
            self.apply_import(self.plan_import(dialog.schedule))
        else:
            self.render_side()

    def plan_import(self, schedule: Schedule) -> Plan:
        return build_plan(schedule, self.rows, new_row)

    def apply_import(self, plan: Plan) -> None:
        good = plan.good
        if self.locked:
            self.notice = "Engine đang lên lịch nên chưa nhập được. Hãy nhập lại sau khi xong."
            self.render_side()
            return
        if not good:
            return
        before = sum(not is_blank(row) for row in self.rows)
        self.snapshot()
        self.rows, self.offset = plan.rows, 0
        text = f"Đã nhập {len(good)} live từ Excel" + (f", thay cho {before} live trong bảng cũ" if before else "") + "."
        kept = sum(line.kept_key for line in good)
        if kept:
            text += f" Giữ khóa đã lưu của {kept} live cùng tên."
        skipped = [str(line.number) for line in plan.lines if line.errors]
        if skipped:
            text += f" Bỏ dòng lỗi: {', '.join(skipped[:8])}{'…' if len(skipped) > 8 else ''}."
        self.touch(text + " Ctrl+Z để hoàn tác.")
        self.select([0])

    def _write_excel(self, stem: str, rows: list[dict[str, Any]], done: str) -> None:
        try:
            path = write_schedule(self.excel_folder(), stem, rows, self.host.paths.icon())
        except OSError as exc:
            self.problem = f"Chưa lưu được file Excel: {exc}"
            self.render_side()
            return
        self.notice, self.problem = f"{done}: {path}", ""
        self.render_side()
        self.host.open_folder(path.parent)

    def save_template(self) -> None:
        self._write_excel("LiveSolis - Mau len lich", [], "Đã lưu file mẫu")

    def export_excel(self) -> None:
        rows = []
        for row in self.rows:
            if not is_blank(row):
                hint = row["key"][-4:] if len(row["key"]) >= 12 else row["keyHint"]
                # The key itself never leaves the application; the mask is understood as "the one stored under this name".
                rows.append({**row, "key": f"•••• {hint}".strip() if has_key(row) else "", "startAt": parse_start(row["startAt"]) or ""})
        if rows:
            self._write_excel(f"LiveSolis - Lich phat {datetime.now():%Y-%m-%d %Hh%M}", rows, f"Đã xuất {len(rows)} live, không kèm khóa luồng")

    @staticmethod
    def dropped_file(event) -> str:
        urls = event.mimeData().urls()
        path = urls[0].toLocalFile() if len(urls) == 1 else ""
        return path if is_schedule_file(path) else ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self.dropped_file(event) and self.loaded and not self.locked:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        path = self.dropped_file(event)
        if path:
            event.acceptProposedAction()
            QTimer.singleShot(0, lambda: self.import_excel(path))  # let the drag end before a window opens

    def duplicate(self) -> None:
        numbers = [number for number in self.selected_numbers() if not is_blank(self.rows[number])]
        if self.locked or not numbers:
            return
        self.snapshot()
        fields = ("name", "videos", "order", "mode", "duration", "startAt")
        self.add_rows([new_row(**copy.deepcopy({name: self.rows[number][name] for name in fields})) for number in numbers],
                      "Đã nhân đôi. Mỗi live cần khóa luồng riêng nên khóa được để trống.")

    def delete_rows(self) -> None:
        numbers = self.selected_numbers()
        if self.locked or not numbers:
            return
        self.snapshot()
        self.rows = [row for number, row in enumerate(self.rows) if number not in set(numbers)]
        self.offset = min(self.offset, max(0, len(self.rows) - 1) // self.capacity * self.capacity)
        self.touch(f"Đã xóa {len(numbers)} dòng. Ctrl+Z để lấy lại.")

    def clear_cells(self) -> None:
        cells = [(index.row(), index.column()) for index in self.table.selectedIndexes() if index.column() in FIELDS and self.row_at(index.row())]
        if self.locked or not cells:
            return
        self.snapshot()
        for view_row, column in cells:
            row = self.row_at(view_row)
            if column == MODE:
                row["mode"] = "repeat_duration"
            elif column == DURATION:
                row["duration"] = DEFAULT_DURATION
            elif column == KEY:
                row.update(key="", keyFrom="", keyCleared=True)
            else:
                row[FIELDS[column]] = [] if column == VIDEO else ""
        self.touch()

    def fill_down(self) -> None:
        """Copy the top selected cell of each column into the selected cells below it."""
        cells = sorted((index.column(), index.row()) for index in self.table.selectedIndexes() if index.column() in FIELDS)
        columns: dict[int, list[int]] = {}
        for column, view_row in cells:
            columns.setdefault(column, []).append(view_row)
        columns = {column: rows for column, rows in columns.items() if len(rows) > 1 and self.row_at(rows[0])}
        if self.locked or not columns:
            self.notice = "Chọn từ hai ô trở lên trong một cột rồi bấm Ctrl+D."
            self.render_side()
            return
        self.snapshot()
        for column, view_rows in columns.items():
            source = self.row_at(view_rows[0])
            for view_row in view_rows[1:]:
                target = self.ensure_row(view_row)
                if target is None:
                    continue
                if column == KEY:
                    if has_key(source):
                        target.update(key=source["key"], keyFrom="" if source["key"] else source["keyFrom"] or source["uid"],
                                      keyHint=source["keyHint"], keySaved=False, keyCleared=False)
                elif column == VIDEO:
                    target.update(videos=list(source["videos"]), order=source["order"])
                else:
                    target[FIELDS[column]] = source[FIELDS[column]]
        self.touch()

    def fill_times(self) -> None:
        numbers = [number for number in self.selected_numbers() if not is_blank(self.rows[number])]
        if len(numbers) < 2:
            numbers = [number for number, row in enumerate(self.rows) if not is_blank(row)]
        if self.locked or not numbers:
            return
        dialog = FillTimesDialog(self.host, self.rows[numbers[0]]["startAt"], len(numbers))
        if self.run_dialog(dialog):
            self.snapshot()
            for number, value in zip(numbers, dialog.values()):
                self.rows[number]["startAt"] = value
            self.touch()

    def choose_start(self) -> None:
        views = [view for view in sorted({index.row() for index in self.table.selectedIndexes()} or {self.table.currentIndex().row()})
                 if self.can_open(view)]
        if not views:
            return
        row = self.row_at(views[0])
        dialog = StartDialog(self.host, row["startAt"] if row else "", len(views))
        if self.run_dialog(dialog):
            self.snapshot()
            for view_row in views:
                if (target := self.ensure_row(view_row)) is not None:
                    target["startAt"] = dialog.value()
            self.touch()

    def choose_videos(self, view_row: int) -> None:
        """One window for both sources: files on this machine and pasted Google Drive links."""
        row = self.row_at(view_row)
        uid = row["uid"] if row else ""
        dialog = PlaylistDialog(self.host, list(row["videos"]) if row else [], row["order"] if row else "sequential", {}, self.library(),
                                inspector=self.host.inspect_for_dialog, requester=self.host.request_for_dialog,
                                minimum=1, fetches=self.state.get("fetches") or {})
        if not self.run_dialog(dialog):
            return
        self.snapshot()
        # Downloads finish on their own time; the row may have moved while the window was open.
        target = next((item for item in self.rows if item["uid"] == uid), None) or self.ensure_row(view_row)
        if target is None:
            return
        target.update(videos=dialog.items(), order=dialog.order.currentData())
        if not target["name"] and len(target["videos"]) == 1 and not is_link(target["videos"][0]):
            target["name"] = Path(target["videos"][0]).stem[:200]
        self.touch()

    def edit_defaults(self) -> None:
        dialog = DefaultsDialog(self.host, self.defaults)
        if self.run_dialog(dialog):
            self.defaults = dialog.value()
            self.touch("Đã lưu cài đặt chung.")

    def run_dialog(self, dialog: QDialog) -> bool:
        self.host.dialogs.add(dialog)
        try:
            return dialog.exec_() == QDialog.Accepted and not self.host.closing
        finally:
            self.host.dialogs.discard(dialog)
            dialog.deleteLater()

    # ------------------------------------------------------------------ clipboard and undo
    def copy(self) -> None:
        indexes = [index for index in self.table.selectedIndexes() if index.column() in FIELDS]
        if not indexes:
            return
        rows, columns = sorted({index.row() for index in indexes}), sorted({index.column() for index in indexes})
        cells = []
        for view_row in rows:
            row = self.row_at(view_row)
            # Keys never reach the clipboard.
            cells.append(["" if row is None or column == KEY else MODE_NAMES[row["mode"]] if column == MODE
                          else row["startAt"].replace("-", "/") if column == START else self.edit_text(row, column) for column in columns])
        QApplication.clipboard().setText(format_table(cells))

    def cut(self) -> None:
        self.copy()
        self.clear_cells()

    def paste(self) -> None:
        table = parse_table(QApplication.clipboard().text())
        index = self.table.currentIndex()
        if self.locked or not table:
            return
        first_row, first_column = (index.row(), max(NAME, index.column())) if index.isValid() else (0, NAME)
        selected = [item for item in self.table.selectedIndexes() if item.column() in FIELDS]
        self.snapshot()
        wrong = dropped = 0
        if len(table) == 1 and len(table[0]) == 1 and len(selected) > 1:
            targets = [(self.offset + item.row(), item.column(), table[0][0]) for item in selected]  # one value into every selected cell
        else:
            targets = [(self.offset + first_row + line, first_column + place, text) for line, cells in enumerate(table)
                       for place, text in enumerate(cells) if first_column + place in FIELDS]
        # The way of playing decides whether a duration applies, so it goes first.
        for number, column, text in sorted(targets, key=lambda item: (item[0], item[1] != MODE)):
            if number >= MAX_ROWS:
                dropped += column == first_column
                continue
            while len(self.rows) <= number:
                self.rows.append(new_row())
            if not text and column in (MODE, DURATION, KEY):
                continue
            if not self.assign(self.rows[number], column, text):
                wrong += 1
        notes = ([f"{wrong} ô không đúng dạng nên giữ nguyên"] if wrong else []) + (
            [f"bỏ {dropped} dòng vì bảng tối đa {MAX_ROWS} live"] if dropped else [])
        self.touch(f"Đã dán {len(table)} dòng" + (": " + ", ".join(notes) if notes else "") + ".")

    def _restore(self, source: list, target: list) -> None:
        if self.locked or not source:
            return
        target.append((copy.deepcopy(self.rows), self.offset))
        rows, self.offset = source.pop()
        current = {row["uid"]: row for row in self.rows}
        for row in rows:
            if row["uid"] in current:
                row.update({name: current[row["uid"]][name] for name in ("key", "keySaved", "keyHint", "keyFrom", "keyCleared")})
        gone = set(self.state.get("finished") or [])
        self.rows = [row for row in rows if row["uid"] not in gone]
        self.touch()

    def undo(self) -> None:
        self._restore(self.undo_stack, self.redo_stack)

    def redo(self) -> None:
        self._restore(self.redo_stack, self.undo_stack)

    # ------------------------------------------------------------------ paging
    def pages(self) -> int:
        """Always one empty line to type into, unless the table is full."""
        return max(1, -(-min(MAX_ROWS, len(self.rows) + 1) // self.capacity))

    def set_capacity(self, rows: int) -> None:
        index = self.table.currentIndex()
        number, column = self.offset + max(0, index.row()), max(NAME, index.column())
        self.capacity = max(1, rows)
        self.offset = min(number, (self.pages() - 1) * self.capacity) // self.capacity * self.capacity
        self.model.reload()
        if index.isValid():
            self.table.setCurrentIndex(self.model.index(min(number - self.offset, self.capacity - 1), column))
        self.render_side()

    def change_page(self, step: int, *, column: int = NAME, bottom: bool = False) -> None:
        page = self.offset // self.capacity + step
        if not 0 <= page < self.pages():
            return
        self.offset = page * self.capacity
        self.model.reload()
        self.table.setCurrentIndex(self.model.index(self.capacity - 1 if bottom else 0, column))
        self.render_side()

    # ------------------------------------------------------------------ engine
    def ready(self) -> None:
        """The engine is (again) connected."""
        if self.dirty and self.loaded:
            self.save()
        elif not self.host.request("batch-load", {}, success=self.load, failure=self.failed, key="batch-load"):
            return

    def offline(self) -> None:
        self.saving = False
        self.model.refresh()
        self.render_side()

    def load(self, result: dict[str, Any]) -> None:
        if self.dirty and self.loaded:
            # Changed between a reconnect and this answer: the table on screen is the newer one, whole as it is.
            self.save_timer.start(SAVE_DELAY_MS)
            self.apply_state(result.get("state") or {})
            return
        if self.dirty:  # typed before the first draft arrived: keep both
            mine = [row for row in self.rows if not is_blank(row)]
        else:
            mine = []
        self.rows = [new_row(**{name: value for name, value in item.items() if name in new_row()}) for item in result.get("rows") or []]
        known = {row["uid"] for row in self.rows}
        self.rows += [row for row in mine if row["uid"] not in known]
        self.defaults = {**self.defaults, **(result.get("defaults") or {})}
        self.loaded = True
        state = result.get("state") or {}
        if mine:
            self.revision = int(state.get("revision") or 0)
            self.touch()
        else:
            self.revision = int(state.get("revision") or 0)
        self.offset = min(self.offset, (self.pages() - 1) * self.capacity)
        self.model.reload()
        self.apply_state(state)

    def payload(self) -> dict[str, Any]:
        names = ("uid", "name", "key", "videos", "order", "mode", "duration", "startAt", "keyFrom", "keyCleared")
        return {"rows": [{name: row[name] for name in names} for row in self.rows if not is_blank(row)],
                "defaults": self.defaults, "revision": self.revision, "retry": self.retry}

    def save(self) -> None:
        if not self.loaded or not self.dirty or self.saving or self.locked or not self.host.online:
            return
        revision, sent = self.revision, {row["uid"]: row["key"] for row in self.rows}

        def done(result: dict[str, Any]) -> None:
            self.saving = False
            self.retry = False
            for row in self.rows:
                view = (result.get("keys") or {}).get(row["uid"])
                if view is not None and row["key"] == sent.get(row["uid"]) and not (row["keyCleared"] and view["keySaved"]):
                    # The engine holds it now; do not keep the key in the desktop.
                    row.update(key="", keyFrom="", keyCleared=False, **view)
            if self.revision == revision:
                self.dirty = False
            else:
                self.save_timer.start(SAVE_DELAY_MS)
            self.model.refresh()
            self.render_side()

        def failed(reason: object) -> None:
            self.saving = False
            self.problem = f"Chưa lưu được bảng nháp: {reason}"
            self.save_timer.start(5_000)
            self.render_side()

        self.saving = self.host.request("batch-save", self.payload(), success=done, failure=failed, key="batch-save")
        if not self.saving:
            self.save_timer.start(1_000)

    def apply_state(self, state: dict[str, Any]) -> None:
        """What the engine reports: verdicts, downloaded files, rows that became lives, progress."""
        if not self.loaded:
            return
        self.state = state
        self.locked = state.get("phase") == "scheduling"
        finished = set(state.get("finished") or [])
        if finished and any(row["uid"] in finished for row in self.rows):
            self.rows = [row for row in self.rows if row["uid"] not in finished]
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.offset = min(self.offset, (self.pages() - 1) * self.capacity)
        for row in self.rows:
            swaps = (state.get("replaced") or {}).get(row["uid"])
            if swaps:
                row["videos"] = [swaps.get(video, video) for video in row["videos"]]
        report = state.get("report")
        if report and report.get("id") != self.seen_report:
            self.seen_report = report["id"]
            self.notice = self.describe_report(report)
        if not self.locked and self.dirty:
            self.save_timer.start(SAVE_DELAY_MS)
        self.model.refresh()
        self.render_side()

    @staticmethod
    def describe_report(report: dict[str, Any]) -> str:
        parts = ([f"đã lên lịch {report['scheduled']} live"] if report.get("scheduled") else []) + (
            [f"đã lưu {report['saved']} live để bắt đầu thủ công"] if report.get("saved") else [])
        text = (", ".join(parts) or "chưa lên lịch được live nào").capitalize() + "."
        failed = report.get("failed") or []
        if failed:
            text += f" {len(failed)} dòng còn lại trong bảng: {failed[0]['name'] or 'chưa có tên'} — {failed[0]['message']}"
        return text

    def failed(self, reason: object) -> None:
        self.problem = str(reason)
        self.render_side()

    def check_again(self) -> None:
        self.retry = True
        self.touch("Đang kiểm tra lại mọi dòng…")

    def schedulable(self) -> tuple[list[dict[str, Any]], int]:
        """(rows that can go now, how many of them have a time)."""
        rows = [row for row in self.rows if self.entry(row).get("level") in {"ok", "warn"}]
        return rows, sum(1 for row in rows if row["startAt"])

    def schedule(self) -> None:
        rows, timed = self.schedulable()
        if not rows or self.locked or self.dirty or not self.host.online:
            return
        summary = self.state.get("summary") or {}
        lines = ([f"• {timed} live sẽ tự phát đúng giờ đã đặt."] if timed else []) + (
            [f"• {len(rows) - timed} live chỉ được lưu, bạn tự bấm Bắt đầu."] if len(rows) > timed else [])
        left = sum(1 for row in self.rows if not is_blank(row)) - len(rows)
        if left:
            lines.append(f"• {left} dòng chưa đạt ở lại bảng để sửa.")
        lines += [f"\n⚠ {text}" for text in summary.get("warnings") or []]
        if summary.get("warned"):
            lines.append(f"\n⚠ {summary['warned']} dòng có cảnh báo; vẫn lên lịch được.")
        if not ask(self.host, "Lên lịch hàng loạt", "\n".join(lines), yes=self.schedule_button.text(), no="Xem lại"):
            return
        self.locked = True
        self.render_side()

        def failed(reason: object) -> None:
            self.locked = False
            self.failed(reason)

        if not self.host.request("batch-schedule", {"uids": [row["uid"] for row in rows]}, failure=failed, key="batch-schedule"):
            failed("Yêu cầu trước đang được xử lý.")

    # ------------------------------------------------------------------ rendering
    def render_side(self) -> None:
        """Everything around the table."""
        if not hasattr(self, "schedule_button"):
            return
        rows, timed = self.schedulable()
        used = sum(1 for row in self.rows if not is_blank(row))
        online = self.host.online
        fresh = online and not self.dirty and self.state.get("revision") == self.revision and self.state.get("phase") == "idle"
        text = "Lên lịch" if not rows else f"Lên lịch {timed} live" if timed == len(rows) else (
            f"Lưu {len(rows)} live" if not timed else f"Lên lịch {timed} · Lưu {len(rows) - timed}")
        if self.locked:
            text = f"Đang lên lịch {self.state.get('done', 0)}/{self.state.get('total') or len(rows)}"
        self.schedule_button.setText(text)
        self.schedule_button.setEnabled(bool(rows) and fresh and not self.locked)
        # Lines are judged by themselves after every change; asking again matters only when something failed.
        self.check_button.setHidden(not (fresh and (self.state.get("summary") or {}).get("failed")) or self.locked)
        chosen = any(not is_blank(self.rows[number]) for number in self.selected_numbers())
        for widget, active in ((self.excel_button, self.loaded and not self.importing), (self.from_videos_button, len(self.rows) < MAX_ROWS),
                               (self.delete_button, bool(self.selected_numbers())), (self.copy_action, chosen),
                               (self.down_action, len(self.table.selectedIndexes()) > 1), (self.times_action, bool(used)),
                               (self.undo_action, bool(self.undo_stack)), (self.redo_action, bool(self.redo_stack)), (self.defaults_action, True)):
            widget.setEnabled(active and not self.locked)
        self.export_action.setEnabled(bool(used))
        summary = self.state.get("summary") or {}
        parts = [f"{used}/{MAX_ROWS} live"]
        if fresh:
            for name, caption in (("ready", "sẵn sàng"), ("failed", "lỗi"), ("unfinished", "chưa đủ"), ("downloading", "đang tải")):
                if summary.get(name):
                    parts.append(f"{summary[name]} {caption}")
            if summary.get("peakAt"):
                at = datetime.fromisoformat(summary["peakAt"])
                parts.append(f"cao điểm {at:%H:%M %d/%m}: {summary['peakLives']} live, ≈{summary['peakMbps']:.0f} Mbps")
        self.summary.setText(" · ".join(parts))
        self.saved.setText("" if not used else "Đang lưu…" if self.dirty and online else "Chưa lưu" if self.dirty else "Đã lưu nháp")
        self.position.setText(f"{self.offset // self.capacity + 1} / {self.pages()}")
        self.previous.setEnabled(self.offset > 0)
        self.following.setEnabled(self.offset // self.capacity + 1 < self.pages())
        self.render_message(summary if fresh else {})

    def render_message(self, summary: dict[str, Any]) -> None:
        """One line of guidance: a problem, else the current row's findings, else what to do next."""
        index = self.table.currentIndex()
        row = self.row_at(index.row()) if index.isValid() else None
        entry = self.entry(row) if row else {}
        tone, text = "neutral", ""
        if self.problem:
            tone, text = "error", self.problem
        elif not self.host.online:
            tone, text = "warn", "Chưa kết nối engine. Bạn vẫn nhập được; bảng sẽ tự lưu khi có kết nối."
        elif self.notice:
            text = self.notice
        elif entry.get("messages"):
            tone = LEVEL_TONES.get(entry["level"], "neutral")
            text = f"Dòng {self.offset + index.row() + 1}: " + " ".join(entry["messages"])
        elif summary.get("warnings"):
            tone, text = "warn", " ".join(summary["warnings"])
        elif not any(not is_blank(item) for item in self.rows):
            text = "Nhập vào dòng trống, dán (Ctrl+V), bấm “Excel” để nhập cả file (có file mẫu), hoặc kéo thả file Excel vào đây."
        else:
            text = "Bấm vào ô để sửa. Chuột phải để nhân đôi, điền giờ, cài đặt chung. Dòng nào báo lỗi, chọn dòng đó để xem lý do."
        background, color = TONES[tone] if tone != "neutral" else (GROUND, MUTED)
        self.message.setStyleSheet(f"background: {background}; color: {color}; padding: 6px 12px; border-radius: 8px; font-size: 12px;")
        metrics = QFontMetrics(self.message.font())
        self.message.setToolTip(text)
        room = max(200, self.message.width() - 40) * 2
        self.message.setText(metrics.elidedText(text, Qt.ElideRight, int(room * 0.93)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.render_side()

    def shutdown(self) -> None:
        """The app is closing: send the last change, then forget any key still in memory."""
        self.save_timer.stop()
        if self.dirty and self.loaded and self.host.online and not self.locked:
            self.host.bridge.flush("batch-save", self.payload())
        for row in self.rows:
            row["key"] = ""
        self.undo_stack.clear()
        self.redo_stack.clear()
