"""Shared native widgets for the StreamNexa design system (Qt 5 Widgets only).

Icons are painted with QPainter so no SVG/image plugin is needed in the
packaged build. Choice controls deliberately expose the QComboBox/QCheckBox
API subset the rest of the UI (and its tests/smoke) relies on.
"""
from __future__ import annotations

from typing import Callable, Iterable

from PySide2.QtCore import QAbstractTableModel, QModelIndex, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide2.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide2.QtWidgets import (QAbstractItemView, QButtonGroup, QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMessageBox, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
                               QTableView, QVBoxLayout, QWidget)

from .theme import ACCENT, ACCENT_SOFT, BORDER, BORDER_STRONG, DIVIDER, GROUND, MUTED, SURFACE, SURFACE_ALT, TEXT, TONES, TRACK

ROW_HEIGHT = 52
HEADER_HEIGHT = 40
CHECK_WIDTH = 38  # tick box area at the start of a checkable table
CHECK_CENTER = 22


# ---------------------------------------------------------------- icons
def _stroke(painter: QPainter, color: str, width: float) -> None:
    pen = QPen(QColor(color), width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)


def _draw(name: str, painter: QPainter, color: str) -> None:
    """Glyphs on a 24x24 grid, matching the approved design's stroke icons."""
    _stroke(painter, color, 2.0)
    if name == "live":
        painter.drawEllipse(QPointF(12, 12), 3, 3)
        painter.drawArc(QRectF(3, 3, 18, 18), 135 * 16, 90 * 16)
        painter.drawArc(QRectF(3, 3, 18, 18), -45 * 16, 90 * 16)
    elif name == "video":
        painter.drawRoundedRect(QRectF(3, 5, 18, 14), 2, 2)
        path = QPainterPath(QPointF(10, 9))
        path.lineTo(15, 12)
        path.lineTo(10, 15)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "list":
        for y in (6, 12, 18):
            painter.drawLine(QPointF(8, y), QPointF(21, y))
            painter.drawPoint(QPointF(3.5, y))
    elif name == "grid":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(QPointF(3, 10), QPointF(21, 10))
        painter.drawLine(QPointF(3, 15), QPointF(21, 15))
        painter.drawLine(QPointF(10, 10), QPointF(10, 20))
    elif name == "clock":
        painter.drawEllipse(QPointF(12, 12), 9, 9)
        painter.drawPolyline([QPointF(12, 7), QPointF(12, 12), QPointF(15.5, 14)])
    elif name == "send":
        path = QPainterPath(QPointF(22, 3))
        for x, y in ((2, 11), (9, 14), (12, 21)):
            path.lineTo(x, y)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "search":
        painter.drawEllipse(QPointF(11, 11), 7, 7)
        painter.drawLine(QPointF(21, 21), QPointF(16.7, 16.7))
    elif name == "plus":
        _stroke(painter, color, 2.4)
        painter.drawLine(QPointF(12, 5), QPointF(12, 19))
        painter.drawLine(QPointF(5, 12), QPointF(19, 12))
    elif name == "play":
        painter.setBrush(QColor(color))
        path = QPainterPath(QPointF(8, 5))
        path.lineTo(19, 12)
        path.lineTo(8, 19)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "prev":
        painter.drawPolyline([QPointF(15, 6), QPointF(9, 12), QPointF(15, 18)])
    elif name == "next":
        painter.drawPolyline([QPointF(9, 6), QPointF(15, 12), QPointF(9, 18)])
    elif name == "check":
        _stroke(painter, color, 2.4)
        painter.drawPolyline([QPointF(5, 12.5), QPointF(10, 17), QPointF(19, 7)])


def icon(name: str, color: str = MUTED, size: int = 18) -> QIcon:
    result = QIcon()
    for mode, tint in ((QIcon.Normal, color), (QIcon.Active, color), (QIcon.Selected, "#FFFFFF")):
        for scale in (1, 2):
            pixmap = QPixmap(size * scale, size * scale)
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.scale(size / 24, size / 24)
            _draw(name, painter, tint)
            painter.end()
            result.addPixmap(pixmap, mode)
    return result


def nav_icon(name: str) -> QIcon:
    """Muted when idle, white when the nav button is checked."""
    result = QIcon()
    for state, tint in ((QIcon.Off, "#B4C0D3"), (QIcon.On, "#FFFFFF")):
        for scale in (1, 2):
            pixmap = QPixmap(18 * scale, 18 * scale)
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.scale(18 / 24, 18 / 24)
            _draw(name, painter, tint)
            painter.end()
            result.addPixmap(pixmap, QIcon.Normal, state)
            result.addPixmap(pixmap, QIcon.Active, state)
    return result


# ---------------------------------------------------------------- basics
def button(text: str, action: Callable, role: str = "", *, name: str = "", glyph: str = "") -> QPushButton:
    result = QPushButton(text)
    result.setCursor(Qt.PointingHandCursor)
    if role:
        result.setProperty("role", role)
    if name:
        result.setObjectName(name)
    if glyph:
        result.setIcon(icon(glyph, "#FFFFFF" if role == "primary" else TEXT, 16))
        result.setIconSize(QSize(16, 16))
    # PySide2 cannot reliably inspect compiled Nuitka callable signatures.
    # Consume Qt's checked argument explicitly; actions have a zero-argument contract.
    result.clicked.connect(lambda _checked=False: action())
    result.setAutoDefault(False)
    return result


def ask(parent: QWidget, title: str, text: str, yes: str = "Đồng ý", no: str = "Hủy") -> bool:
    """Yes/no question with Vietnamese buttons (Qt's standard buttons would read Yes/No)."""
    box = QMessageBox(QMessageBox.Question, title, text, QMessageBox.Yes | QMessageBox.No, parent)
    box.button(QMessageBox.Yes).setText(yes)
    box.button(QMessageBox.No).setText(no)
    box.setDefaultButton(QMessageBox.No)
    return box.exec_() == QMessageBox.Yes


def label(text: str = "", name: str = "", *, wrap: bool = False) -> QLabel:
    result = QLabel(text)
    if name:
        result.setObjectName(name)
    result.setWordWrap(wrap)
    return result


class ElidedLabel(QLabel):
    """Single-line label that shortens with an ellipsis instead of clipping; full text in the tooltip."""
    def __init__(self, text: str = "", name: str = "", mode=Qt.ElideRight) -> None:
        super().__init__()
        if name:
            self.setObjectName(name)
        self.mode = mode
        self.full = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt naming
        self.full = str(text or "")
        super().setText(self.full)
        self.setToolTip(self.full)

    def text(self) -> str:  # noqa: N802 - Qt naming
        return self.full

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(16, hint.height())

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        elided = QFontMetrics(self.font()).elidedText(self.full, self.mode, rect.width())
        painter.drawText(rect, int(self.alignment()), elided)


def card(name: str = "card") -> QFrame:
    frame = QFrame()
    frame.setObjectName(name)
    return frame


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("divider")
    return line


def restyle(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class Pill(QLabel):
    def __init__(self, text: str = "", tone: str = "neutral") -> None:
        super().__init__(text)
        self.setObjectName("pill")
        self.setAlignment(Qt.AlignCenter)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.set(text, tone)

    def set(self, text: str, tone: str = "neutral") -> None:
        background, foreground = TONES.get(tone, TONES["neutral"])
        self.setText(text)
        self.setStyleSheet(f"background: {background}; color: {foreground};")


class SearchField(QLineEdit):
    def __init__(self, placeholder: str, width: int = 280) -> None:
        super().__init__()
        self.setObjectName("searchField")
        self.setPlaceholderText(placeholder)
        self.setClearButtonEnabled(True)
        self.setFixedWidth(width)
        self._glyph = icon("search", MUTED, 16)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        self._glyph.paint(painter, QRect(12, (self.height() - 16) // 2, 16, 16))


class KpiCard(QFrame):
    clicked = Signal()

    def __init__(self, caption: str) -> None:
        super().__init__()
        self.setObjectName("card")
        self.setFixedHeight(84)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 12)
        layout.setSpacing(2)
        layout.addWidget(ElidedLabel(caption.upper(), "kpiCaption"))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.value = label("0", "kpiValue")
        self.detail = ElidedLabel("", "muted")
        row.addWidget(self.value, 0, Qt.AlignBaseline)
        row.addWidget(self.detail, 1, Qt.AlignBaseline)
        self.extra = QHBoxLayout()
        row.addLayout(self.extra)
        layout.addLayout(row)

    def make_clickable(self, tooltip: str) -> None:
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(tooltip)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)

    def set(self, value: str, detail: str = "", tone: str = "") -> None:
        self.value.setText(value)
        self.detail.setText(detail)
        if self.value.property("tone") != tone:
            self.value.setProperty("tone", tone)
            restyle(self.value)


class Meter(QWidget):
    """Thin rounded progress track (no QProgressBar chrome)."""
    def __init__(self, height: int = 6, tone: str = "info") -> None:
        super().__init__()
        self.fraction = 0.0
        self.tone = tone
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set(self, fraction: float, tone: str | None = None) -> None:
        self.fraction = max(0.0, min(1.0, float(fraction or 0)))
        self.tone = tone or self.tone
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        radius = self.height() / 2
        painter.setBrush(QColor(TRACK))
        painter.drawRoundedRect(self.rect(), radius, radius)
        if self.fraction > 0:
            filled = QRectF(0, 0, max(self.height(), self.width() * self.fraction), self.height())
            painter.setBrush(QColor(TONES.get(self.tone, TONES["info"])[1]))
            painter.drawRoundedRect(filled, radius, radius)


# ---------------------------------------------------------------- choice controls
class _Choices(QWidget):
    """Exclusive buttons with the QComboBox API subset used across the UI."""
    currentIndexChanged = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.items: list[tuple[QPushButton, object]] = []

    def _register(self, item: QPushButton, data: object) -> None:
        item.setCheckable(True)
        item.setCursor(Qt.PointingHandCursor)
        item.setAutoDefault(False)
        index = len(self.items)
        self.group.addButton(item, index)
        # Per-button toggled(bool) instead of QButtonGroup.buttonToggled: that signal is overloaded
        # (button, bool)/(int, bool) and a Nuitka-compiled slot cannot be introspected to pick one.
        item.toggled.connect(lambda checked=False, position=index: self._toggled(position, checked))
        self.items.append((item, data))
        if len(self.items) == 1:
            item.setChecked(True)

    def _toggled(self, index: int, checked: bool) -> None:
        if checked:
            self.currentIndexChanged.emit(index)

    def currentIndex(self) -> int:
        return self.group.checkedId()

    def setCurrentIndex(self, index: int) -> None:
        if 0 <= index < len(self.items):
            self.items[index][0].setChecked(True)

    def currentData(self):
        index = self.currentIndex()
        return self.items[index][1] if 0 <= index < len(self.items) else None

    def findData(self, data: object) -> int:
        return next((index for index, (_item, value) in enumerate(self.items) if value == data), -1)

    def count(self) -> int:
        return len(self.items)

    def button(self, index: int) -> QPushButton:
        return self.items[index][0]


class Segmented(_Choices):
    def __init__(self, options: Iterable[str | tuple[str, object]], *, segment_width: int = 0) -> None:
        super().__init__()
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        track = QFrame()
        track.setObjectName("segmentTrack")
        layout = QHBoxLayout(track)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        for option in options:
            text, data = option if isinstance(option, tuple) else (option, option)
            item = QPushButton(text)
            item.setObjectName("segment")
            if segment_width:
                item.setFixedWidth(segment_width)
            layout.addWidget(item, 0 if segment_width else 1)
            self._register(item, data)
        outer.addWidget(track)


class ScheduleToggle(Segmented):
    """Manual / scheduled start with the QCheckBox API (isChecked/setChecked/toggled)."""
    toggled = Signal(bool)

    def __init__(self) -> None:
        super().__init__([("Thủ công", False), ("Theo lịch", True)], segment_width=82)
        for item, _data in self.items:
            item.setStyleSheet("padding: 0 6px;")
        self.currentIndexChanged.connect(lambda index: self.toggled.emit(index == 1))

    def isChecked(self) -> bool:
        return self.currentIndex() == 1

    def setChecked(self, checked: bool) -> None:
        self.setCurrentIndex(1 if checked else 0)


class ChoiceCards(_Choices):
    def __init__(self, options: Iterable[tuple[str, str, object]]) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        for title, detail, data in options:
            item = QPushButton()
            item.setObjectName("choiceCard")
            item.setAccessibleName(title)
            inner = QVBoxLayout(item)
            inner.setContentsMargins(14, 8, 14, 8)
            inner.setSpacing(1)
            for text, name in ((title, "body"), (detail, "muted")):
                part = label(text, name)
                if name == "body":
                    part.setStyleSheet("font-weight: 600; background: transparent;")
                else:
                    part.setStyleSheet("background: transparent;")
                part.setAttribute(Qt.WA_TransparentForMouseEvents)
                inner.addWidget(part)
            layout.addWidget(item, 1)
            self._register(item, data)


class Chips(_Choices):
    """Filter chips (log levels/categories) with optional counts."""
    def __init__(self, options: Iterable[str]) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.titles = list(options)
        for title in self.titles:
            item = QPushButton(title)
            item.setObjectName("chip")
            layout.addWidget(item)
            self._register(item, title)

    def set_counts(self, counts: list[int]) -> None:
        for (item, _data), title, count in zip(self.items, self.titles, counts):
            item.setText(f"{title}  {count}")
            # A chip never shrinks below its text: counts change while the page is hidden,
            # and a squeezed row must not clip the label.
            item.setMinimumWidth(item.sizeHint().width())


# ---------------------------------------------------------------- tables
class RowsModel(QAbstractTableModel):
    """Rows: {"key", "cells", optional "tooltips", "sub", "pill", "progress", "tone", "mono", "right"}."""
    def __init__(self, headers: list[str], parent=None) -> None:
        super().__init__(parent)
        self.headers = headers
        self.rows: list[dict] = []

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return self.headers[section]
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignVCenter | (Qt.AlignRight if section in getattr(self, "right_columns", ()) else Qt.AlignLeft))
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == Qt.ToolTipRole and row.get("tooltips"):
            return row["tooltips"][index.column()]
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            return str(row["cells"][index.column()])
        return None

    def replace(self, rows: list[dict]) -> None:
        if [row["key"] for row in rows] == [row["key"] for row in self.rows]:
            self.rows = rows
            if rows:
                self.dataChanged.emit(self.index(0, 0), self.index(len(rows) - 1, len(self.headers) - 1))
        else:
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()


def draw_check(painter: QPainter, center: QPoint, state: str, enabled: bool = True) -> None:
    """A 16 px check box: 'off', 'on' or 'some' (part of the rows)."""
    box = QRectF(center.x() - 8, center.y() - 8, 16, 16)
    filled = state != "off"
    painter.setPen(QPen(QColor(ACCENT if filled else BORDER_STRONG if not enabled else "#9AA8B9"), 1.4))
    painter.setBrush(QColor(ACCENT if filled else SURFACE if enabled else GROUND))
    painter.drawRoundedRect(box, 4, 4)
    if filled:
        painter.setPen(QPen(QColor("#FFFFFF"), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = box.x(), box.y()
        if state == "on":
            painter.drawPolyline([QPointF(x + 4, y + 8.3), QPointF(x + 7, y + 11.2), QPointF(x + 12, y + 5.2)])
        else:
            painter.drawLine(QPointF(x + 4.5, y + 8), QPointF(x + 11.5, y + 8))


class RowDelegate(QStyledItemDelegate):
    """Paints the design's table cells: two-line titles, pills, meters, tones."""
    PAD = 14

    def paint(self, painter: QPainter, option, index) -> None:
        model: RowsModel = index.model()
        row = model.rows[index.row()]
        column = index.column()
        rect = option.rect
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        painter.fillRect(rect, QColor(ACCENT_SOFT if selected else SURFACE))
        if selected and column == 0:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(ACCENT))
        painter.setPen(QPen(QColor(DIVIDER), 1))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        inner = rect.adjusted(self.PAD, 0, -self.PAD if column == model.columnCount() - 1 else -8, 0)
        table = self.parent()
        if column == 0 and getattr(table, "checkable", False):
            draw_check(painter, QPoint(rect.left() + CHECK_CENTER, rect.center().y()), "on" if row["key"] in table.checked else "off",
                       bool(row.get("checkable")))
            inner.setLeft(rect.left() + CHECK_WIDTH)
        text = str(row["cells"][column])
        base = QFont(option.font)
        base.setPixelSize(13)
        small = QFont(option.font)
        small.setPixelSize(12)
        if column in row.get("pill", {}):
            self._pill(painter, inner, row.get("pill_text", {}).get(column, text), row["pill"][column], small)
        elif column in row.get("progress", {}):
            fraction, tone, caption = row["progress"][column]
            bar = QRectF(inner.left(), inner.center().y() - 9, min(inner.width(), 140), 6)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(TRACK))
            painter.drawRoundedRect(bar, 3, 3)
            if fraction > 0:
                painter.setBrush(QColor(TONES.get(tone, TONES["info"])[1]))
                painter.drawRoundedRect(QRectF(bar.left(), bar.top(), max(6.0, bar.width() * min(1.0, fraction)), 6), 3, 3)
            painter.setFont(small)
            painter.setPen(QColor(MUTED))
            caption_rect = QRect(inner.left(), int(bar.bottom()) + 4, inner.width(), 16)
            painter.drawText(caption_rect, Qt.AlignLeft | Qt.AlignTop, QFontMetrics(small).elidedText(caption, Qt.ElideRight, inner.width()))
        else:
            sub = row.get("sub", {}).get(column)
            font = QFont(base)
            if column == 0 and row.get("strong", True):
                font.setWeight(QFont.DemiBold)
            if column in row.get("mono", ()):
                font.setFamily("Consolas")
            tone = row.get("tone", {}).get(column)
            color = QColor(TONES[tone][1]) if tone in TONES else QColor(MUTED if tone == "muted" else TEXT)
            align = Qt.AlignRight if column in row.get("right", ()) else Qt.AlignLeft
            painter.setFont(font)
            painter.setPen(color)
            if sub:
                top = QRect(inner.left(), rect.top() + 8, inner.width(), 19)
                painter.drawText(top, align | Qt.AlignVCenter, QFontMetrics(font).elidedText(text, Qt.ElideRight, inner.width()))
                painter.setFont(small)
                painter.setPen(QColor(MUTED))
                bottom = QRect(inner.left(), rect.top() + 27, inner.width(), 17)
                painter.drawText(bottom, align | Qt.AlignVCenter, QFontMetrics(small).elidedText(sub, Qt.ElideMiddle, inner.width()))
            else:
                painter.drawText(inner, align | Qt.AlignVCenter, QFontMetrics(font).elidedText(text, Qt.ElideRight, inner.width()))
        painter.restore()

    @staticmethod
    def _pill(painter: QPainter, inner: QRect, text: str, tone: str, font: QFont) -> None:
        background, foreground = TONES.get(tone, TONES["neutral"])
        bold = QFont(font)
        bold.setWeight(QFont.DemiBold)
        metrics = QFontMetrics(bold)
        dot = tone == "live"
        width = min(inner.width(), metrics.horizontalAdvance(text) + 20 + (12 if dot else 0))
        pill = QRectF(inner.left(), inner.center().y() - 12, width, 24)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(pill, 12, 12)
        painter.setFont(bold)
        painter.setPen(QColor(foreground))
        left = pill.left() + 10
        if dot:
            painter.setBrush(QColor(foreground))
            painter.drawEllipse(QPointF(left + 3, pill.center().y()), 3, 3)
            left += 12
        text_rect = QRectF(left, pill.top(), pill.right() - left - 8, 24)
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, metrics.elidedText(text, Qt.ElideRight, int(text_rect.width())))

    def sizeHint(self, option, index) -> QSize:
        return QSize(80, ROW_HEIGHT)


class CheckHeader(QHeaderView):
    """The first title carries the box that ticks every row of the page."""
    def __init__(self, table: "DataTable") -> None:
        super().__init__(Qt.Horizontal, table)
        self.table = table

    def paintSection(self, painter: QPainter, rect: QRect, section: int) -> None:  # noqa: N802
        if section != 0:
            super().paintSection(painter, rect, section)
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(rect, QColor(SURFACE_ALT))
        painter.setPen(QPen(QColor(BORDER), 1))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        draw_check(painter, QPoint(rect.left() + CHECK_CENTER, rect.center().y()), self.table.page_state(),
                   any(row.get("checkable") for row in self.table.rows_model.rows))
        font = QFont(self.font())
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(MUTED))
        painter.drawText(rect.adjusted(CHECK_WIDTH, 0, -4, 0), int(Qt.AlignVCenter | Qt.AlignLeft), self.table.rows_model.headers[0])
        painter.restore()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and event.pos().x() < CHECK_WIDTH:
            self.table.toggle_page()
        else:
            super().mousePressEvent(event)


class DataTable(QTableView):
    """Fixed-height rows, proportional columns, never a scrollbar: pages fit the viewport.

    With `checkable`, rows carry a box at the start of the first column. Ticks are row keys, so they
    survive paging and refreshes; a row that may not be removed (`row["checkable"]` false) cannot be ticked.
    """
    capacityChanged = Signal(int)
    checksChanged = Signal()

    def __init__(self, headers: list[str], widths: list[int], *, row_height: int = ROW_HEIGHT,
                 right: Iterable[int] = (), parent: QWidget | None = None, checkable: bool = False) -> None:
        super().__init__(parent)
        self.checkable = checkable
        self.checked: set[str] = set()
        self.anchor = ""  # last box clicked, for Shift
        if checkable:
            self.setHorizontalHeader(CheckHeader(self))
        self.row_height = row_height
        self.widths = widths
        self.rows_model = RowsModel(headers, self)
        self.rows_model.right_columns = tuple(right)
        self.setModel(self.rows_model)
        self.setItemDelegate(RowDelegate(self))
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.verticalHeader().setDefaultSectionSize(row_height)
        header = self.horizontalHeader()
        header.setFixedHeight(HEADER_HEIGHT)
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setSectionResizeMode(QHeaderView.Fixed)
        header.setMinimumSectionSize(40)
        self.capacity = 0
        self.overlay: QWidget | None = None

    # ------------------------------------------------------------------ ticks
    def set_checks(self, keys: Iterable[str]) -> None:
        keys = set(keys)
        if keys != self.checked:
            self.checked = keys
            self.checksChanged.emit()
        self.viewport().update()
        self.horizontalHeader().viewport().update()

    def page_state(self) -> str:
        keys = {row["key"] for row in self.rows_model.rows if row.get("checkable")}
        return "off" if not keys & self.checked else "on" if keys <= self.checked else "some"

    def toggle_page(self) -> None:
        keys = {row["key"] for row in self.rows_model.rows if row.get("checkable")}
        self.set_checks(self.checked - keys if self.page_state() == "on" else self.checked | keys)

    def toggle_row(self, number: int, extend: bool = False) -> None:
        rows = self.rows_model.rows
        if not 0 <= number < len(rows) or not rows[number].get("checkable"):
            return
        key = rows[number]["key"]
        start = next((index for index, row in enumerate(rows) if row["key"] == self.anchor), None)
        if extend and start is not None:
            low, high = sorted((start, number))
            self.set_checks(self.checked | {row["key"] for row in rows[low:high + 1] if row.get("checkable")})
        else:
            self.set_checks(self.checked ^ {key})
        self.anchor = key

    def _box_at(self, event) -> int:
        """Row whose box is under the pointer, else -1."""
        index = self.indexAt(event.pos())
        return index.row() if self.checkable and index.isValid() and index.column() == 0 and event.pos().x() < CHECK_WIDTH else -1

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and (number := self._box_at(event)) >= 0:
            self.toggle_row(number, bool(event.modifiers() & Qt.ShiftModifier))
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if (number := self._box_at(event)) >= 0:
            self.toggle_row(number)  # two quick clicks are two clicks, never "open"
        else:
            super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self.checkable and event.key() == Qt.Key_Space and self.currentIndex().isValid():
            self.toggle_row(self.currentIndex().row())
        else:
            super().keyPressEvent(event)

    def set_overlay(self, widget: QWidget) -> None:
        widget.setParent(self.viewport())
        widget.setGeometry(self.viewport().rect())
        self.overlay = widget

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        total = max(1, sum(self.widths))
        available = self.viewport().width()
        used = 0
        for column, weight in enumerate(self.widths):
            size = available - used if column == len(self.widths) - 1 else available * weight // total
            self.setColumnWidth(column, size)
            used += size
        if self.overlay is not None:
            self.overlay.setGeometry(self.viewport().rect())
        capacity = max(1, self.viewport().height() // self.row_height)
        if capacity != self.capacity and self.isVisible():
            self.capacity = capacity
            self.capacityChanged.emit(capacity)
