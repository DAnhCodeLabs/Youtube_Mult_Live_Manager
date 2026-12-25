"""The black terminal window beside the app: live machine figures and the log being written."""
from __future__ import annotations

from html import escape
from typing import Callable

from PySide2.QtCore import QSize, Qt, QTimer, QUrl
from PySide2.QtGui import QDesktopServices
from PySide2.QtWidgets import QApplication, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from .machine import GB, MachineMonitor, Sample, number, warnings
from .runtime import RuntimePaths

WIDTH = 400
COLUMNS = 46
MAX_LIVES = 10
LOG_HEIGHT = 170
GREEN, YELLOW, RED, GREY, WHITE, CYAN = "#3DDC84", "#FFC857", "#FF6B6B", "#7A8594", "#E6EDF3", "#5CC8FF"
STYLE = """
QWidget#terminal { background: #0A0C0F; }
QWidget#terminal QLabel, QWidget#terminal QPlainTextEdit { font-family: Consolas, 'Courier New'; font-size: 13px;
    color: #E6EDF3; background: #0A0C0F; border: none; }
QWidget#terminal QPlainTextEdit { font-size: 12px; color: #9AA7B5; selection-background-color: #2A4D7A; }
QWidget#terminal QPushButton { font-family: Consolas, 'Courier New'; font-size: 12px; color: #7A8594; background: #0A0C0F;
    border: 1px solid #2A3038; padding: 5px 10px; min-height: 16px; border-radius: 3px; }
QWidget#terminal QPushButton:hover { color: #E6EDF3; border-color: #5CC8FF; }
QWidget#terminal QScrollBar:vertical { background: #0A0C0F; width: 8px; margin: 0; }
QWidget#terminal QScrollBar::handle:vertical { background: #2A3038; min-height: 30px; }
QWidget#terminal QScrollBar::add-line, QWidget#terminal QScrollBar::sub-line { height: 0; }
"""


def paint(text: str, color: str) -> str:
    return f"<span style='color:{color}'>{escape(text)}</span>"


def tone(value: float | None, warn: float, bad: float) -> str:
    return GREY if value is None else RED if value >= bad else YELLOW if value >= warn else GREEN


def bar(share: float, color: str, width: int = 18) -> str:
    filled = max(0, min(width, round(share * width)))
    return paint("█" * filled, color) + paint("░" * (width - filled), "#2A3038")


def title(text: str) -> str:
    return paint(f"── {text} ".ljust(COLUMNS, "─"), GREY)


def comma(value: float | None, digits: int = 0, unit: str = "") -> str:
    return number(value, digits, unit).replace(".", ",")


def live_state(live: dict) -> tuple[str, str]:
    """(words, color): is this live smooth right now?"""
    speed, lag = live.get("speed"), live.get("lag") or 0
    if live.get("status") == "Retrying":
        return "mất mạng, đang nối lại", RED
    if live.get("status") == "Finalizing":
        return "đang hoàn tất", CYAN
    if speed is None:
        return "đang đo…", GREY
    if speed < 0.1:
        return f"đang đứng, chậm {lag:.0f}s", RED
    # The gap between two playlist videos alone reads 0.97 for a few seconds: that is still smooth.
    if speed < (0.97 if lag >= 2 else 0.95):
        return f"chậm {lag:.0f}s" if lag >= 2 else "hơi chậm", RED if speed < 0.9 else YELLOW
    if lag >= 2:
        return f"đang đuổi kịp, còn {lag:.0f}s" if speed > 1.03 else f"trễ {lag:.0f}s", YELLOW
    return "mượt", GREEN


def lives_panel(lives: list[dict]) -> list[str]:
    """Always at the top of the window, redrawn with every report from the engine."""
    lines = [title(f"LIVE ({len(lives)})")]
    for live in lives[:MAX_LIVES]:
        name = live["name"] if len(live["name"]) <= 16 else live["name"][:15] + "…"
        words, color = live_state(live)
        lines.append(paint(f"{name:<17}", WHITE) + paint(f"{comma(live.get('speed'), 2, 'x') if live.get('speed') is not None else '—':>5}", color)
                     + paint(f"  {words}", color))
    if not lives:
        lines.append(paint("Không có live đang phát", GREY))
    elif len(lives) > MAX_LIVES:
        lines.append(paint(f"… và {len(lives) - MAX_LIVES} live khác", GREY))
    return lines


def dashboard(sample: Sample, lives: list[dict]) -> str:
    row = lambda name, value: paint(f"{name:<9}", GREY) + value
    lines = [paint(f"{sample.at:%H:%M:%S}  {sample.at:%d/%m/%Y}", CYAN), "", *lives_panel(lives), "", title("MÁY")]
    lines.append(row("CPU", bar((sample.cpu or 0) / 100, tone(sample.cpu, 60, 85)) + paint(f" {comma(sample.cpu, 0, '%'):>4}", tone(sample.cpu, 60, 85))))
    for start in range(0, min(len(sample.cores), 32), 8):
        cells = "".join(paint(f"{core:>4.0f}", tone(core, 70, 90)) for core in sample.cores[start:start + 8])
        lines.append(row("Nhân %" if not start else "", cells))
    if sample.memory_total and sample.memory_free is not None:
        used = sample.memory_total - sample.memory_free
        color = tone(100 * used / sample.memory_total, 75, 85)
        lines.append(row("RAM", bar(used / sample.memory_total, color) + paint(f" {comma(used / GB, 1)}/{comma(sample.memory_total / GB, 1)} GB", color)))
    lines.append(row("Gửi", paint(f"{comma(sample.send_mbps, 1, ' Mbps'):<13}", WHITE) + paint("Nhận ", GREY) + paint(comma(sample.receive_mbps, 1, " Mbps"), WHITE)))
    lost = sample.retransmit if (sample.segments or 0) >= 100 else 0.0 if sample.segments is not None else None
    lines.append(row("Mất gói", paint(f"{comma(lost, 2, '%'):<13}", tone(lost, 0.5, 2))
                     + paint("YouTube ", GREY) + (paint("mất kết nối", RED) if sample.ping_failed else
                                                  paint("đang đo" if sample.ping_ms is None else comma(sample.ping_ms, 0, " ms"), tone(sample.ping_ms, 100, 200)))))
    disk = None if sample.disk_free is None else sample.disk_free / GB
    lines.append(row("Ổ đĩa", paint(f"trống {comma(disk, 0, ' GB')}", GREY if disk is None else RED if disk < 10 else GREEN)))
    if sample.ffmpeg:
        lines += ["", title(f"FFMPEG ({len(sample.ffmpeg)}) · 100% = 1 nhân")]
        for item in sample.ffmpeg[:8]:
            lines.append(paint(f"PID {item.pid:<7}", GREY) + paint(f"CPU {comma(item.cpu, 0, '%'):<6}", WHITE)
                         + paint("luồng bận ", GREY) + paint(f"{comma(item.busiest_thread, 0, '%'):<5}", tone(item.busiest_thread, 60, 90)))
    lines += ["", title("NẶNG NHẤT")]
    lines += [paint(f"{name[:30]:<32}", WHITE) + paint(f"{load:>4.0f}%", tone(load, 40, 70)) for name, load in sample.top] or [paint("Máy đang rảnh", GREY)]
    found = warnings(sample, lives)
    lines += [""] + ([paint(f"▲ {text}", RED) for text in found] or [paint("● Máy đang ổn", GREEN)])
    return "<pre style='margin:0; font-family:Consolas'>" + "\n".join(lines) + "</pre>"


class MachineWindow(QWidget):
    """Opens with the app. Closing only hides it: measuring and logging go on until the app closes."""

    def __init__(self, paths: RuntimePaths, lives: Callable[[], list[dict]], *, network: bool = True,
                 monitor: MachineMonitor | None = None) -> None:
        super().__init__()
        self.paths, self.lives = paths, lives
        self.monitor = monitor or MachineMonitor(paths.data, network=network)
        self.shown = self.logged = 0
        self.drawn: list[dict] | None = None
        self.ending = False
        self.setObjectName("terminal")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setWindowTitle("LiveSolis · Thông số máy")
        self.setStyleSheet(STYLE)
        self.setMinimumWidth(340)
        self.resize(WIDTH, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.facts = QLabel("")
        self.facts.setWordWrap(True)
        self.facts.setTextFormat(Qt.PlainText)
        self.facts.setStyleSheet("color: #7A8594; font-size: 12px;")
        layout.addWidget(self.facts)
        self.screen = QLabel(paint("Đang đo…", GREY))
        self.screen.setTextFormat(Qt.RichText)
        self.screen.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.screen.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.screen)
        self.caption = QLabel("")
        self.caption.setTextFormat(Qt.RichText)
        layout.addWidget(self.caption)
        self.history = QPlainTextEdit()
        self.history.setReadOnly(True)
        self.history.setMaximumBlockCount(400)
        self.history.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.history.setMinimumHeight(60)
        self.history.hide()  # the file always has everything; the window stays small
        layout.addWidget(self.history, 1)
        layout.addStretch(0)
        buttons = QHBoxLayout()
        self.log_button = QPushButton("Hiện log")
        self.log_button.clicked.connect(lambda _checked=False: self.toggle_log())
        buttons.addWidget(self.log_button)
        self.copy_button = QPushButton("Chép log")
        self.copy_button.clicked.connect(lambda _checked=False: self.copy_log())
        self.folder_button = QPushButton("Mở thư mục log")
        self.folder_button.clicked.connect(lambda _checked=False: self.open_folder())
        buttons.addWidget(self.copy_button)
        buttons.addWidget(self.folder_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.tick = QTimer(self)
        self.tick.timeout.connect(self.refresh)

    def start(self) -> None:
        self.monitor.start()
        self.tick.start(500)
        self.show()

    def refresh(self) -> None:
        lives = self.lives()
        self.monitor.lives = lives
        if self.monitor.log.facts and not self.facts.text():
            self.facts.setText("\n".join(self.monitor.log.facts))
        logged = self.monitor.logged
        if logged and logged[0] != self.logged:
            self.logged = logged[0]
            self.history.appendPlainText(logged[1])
        problem = self.monitor.log.error or self.monitor.failure
        self.caption.setVisible(bool(problem) or not self.history.isHidden())
        self.caption.setText(title("LOG") if not problem else paint(
            f"▲ Không ghi được log: {problem}" if self.monitor.log.error else f"▲ Không đo được máy: {problem}", RED))
        latest = self.monitor.latest
        if latest and (latest[0] != self.shown or lives != self.drawn):
            self.shown = latest[0]
            if self.isVisible():
                resized = self.drawn is None or len(self.drawn) != len(lives)
                self.drawn = lives
                self.screen.setText(dashboard(latest[1], lives))
                self.fit(exact=resized)

    def fit(self, exact: bool = False) -> None:
        """Tall enough for what is shown; it shrinks again when a live ends or the log is hidden."""
        self.layout().invalidate()
        self.layout().activate()
        needed = self.layout().totalHeightForWidth(self.width()) if self.layout().hasHeightForWidth() else self.layout().sizeHint().height()
        screen = self.screen_area()
        needed = min(needed, screen) if screen else needed
        if self.height() < needed or exact:
            self.resize(self.width(), needed)

    def screen_area(self) -> int:
        screen = self.windowHandle().screen() if self.windowHandle() else QApplication.primaryScreen()
        return screen.availableGeometry().height() - 40 if screen else 0

    def toggle_log(self) -> None:
        showing = self.history.isHidden()
        self.history.setVisible(showing)
        self.history.setMinimumHeight(LOG_HEIGHT if showing else 60)
        self.log_button.setText("Ẩn log" if showing else "Hiện log")
        self.refresh()
        self.fit(exact=True)

    def copy_log(self) -> None:
        QApplication.clipboard().setText("\n".join([*self.monitor.log.facts, *self.monitor.records]))
        self.copy_button.setText("Đã chép")
        QTimer.singleShot(1500, lambda: self.copy_button.setText("Chép log"))

    def open_folder(self) -> None:
        folder = self.paths.data / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def reveal(self, activate: bool = True) -> None:
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        if activate:
            self.activateWindow()

    def shutdown(self) -> None:
        self.ending = True
        self.tick.stop()
        self.monitor.stop()
        self.close()


def beside(main: QSize, area_width: int, width: int = WIDTH, minimum: int = 1120, gap: int = 8) -> tuple[int, int, int]:
    """(main width, main x, monitor x) inside a work area; overlaps only when both cannot fit."""
    main_width = max(minimum, min(main.width(), area_width - width - gap))
    left = max(0, (area_width - main_width - gap - width) // 2)
    return main_width, left, max(0, min(left + main_width + gap, area_width - width))


def place_beside(window: QWidget, monitor: QWidget) -> None:
    area = (window.screen() or QApplication.primaryScreen()).availableGeometry()
    frame, inner = window.frameGeometry(), window.geometry()
    border, caption = frame.width() - inner.width(), frame.height() - inner.height()
    height = min(max(window.height(), window.minimumHeight()), area.height() - caption)
    width, main_x, monitor_x = beside(QSize(window.width() + border, height), area.width(), WIDTH + border,
                                      window.minimumWidth() + border)
    top = area.y() + max(0, (area.height() - height - caption) // 2)
    window.resize(width - border, height)
    window.move(area.x() + main_x, top)
    monitor.resize(WIDTH, min(height, monitor.height()))
    monitor.move(area.x() + monitor_x, top)
