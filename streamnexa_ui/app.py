from __future__ import annotations

import re
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PySide2.QtCore import QSize, QTimer, Qt, QUrl
from PySide2.QtGui import QDesktopServices, QKeySequence
from PySide2.QtWidgets import (QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QPushButton, QShortcut, QSizePolicy, QStackedWidget,
                               QVBoxLayout, QWidget)

from .batch import BatchPage
from .bridge import EngineBridge
from .contract import paginate
from .dialogs import NetworkSettingsDialog, PlaylistDialog, StreamDialog
from .runtime import RuntimePaths
from html import escape

from PySide2.QtGui import QFontMetrics

from .widgets import (Chips, ask, DataTable, ElidedLabel, KpiCard, Meter, Pill, SearchField, button, card, divider, icon,
                      label, nav_icon, restyle)


STATUS_LABELS = {"Ready": "Sẵn sàng", "Waiting": "Chờ lịch", "Live": "Đang live", "Retrying": "Thử lại",
                 "Stopping": "Đang dừng", "Stopped": "Đã dừng", "Ended": "Hoàn thành", "Error": "Lỗi"}
STATUS_LABELS["Finalizing"] = "Đang hoàn tất"
STATUS_TONES = {"Live": "live", "Waiting": "info", "Retrying": "warn", "Stopping": "warn", "Finalizing": "info",
                "Ready": "neutral", "Stopped": "neutral", "Ended": "live", "Error": "error"}
EDITABLE = {"Ready", "Stopped", "Ended", "Error"}
JOB_LOCKED = {"finalizing", "handoff", "activated"}
STARTABLE = {"Ready", "Stopped"}
STOPPABLE = {"Live", "Waiting", "Retrying", "Finalizing"}
STREAMING = {"Live", "Retrying", "Finalizing"}
PAGE_SIZE = 8
LOG_FILTERS = ["Tất cả", "Cảnh báo && lỗi", "Vận hành", "Tải video", "Kỹ thuật"]
LOG_LEVELS = {"ERROR": ("LỖI", "error"), "WARN": ("CẢNH BÁO", "warn"), "INFO": ("THÔNG TIN", "neutral")}
LOG_CATEGORIES = {"operations": "Vận hành", "downloads": "Tải video", "technical": "Kỹ thuật", "lifecycle": "Vận hành",
                  "speed": "Vận hành"}
TELEGRAM_EVENTS = (
    ("Đã xếp lịch", "Khi lưu và kích hoạt lịch", "info"), ("Đang phát trực tiếp", "Live đã lên YouTube", "live"),
    ("Mất kết nối", "Lần thử 1, 3, 5, rồi mỗi 10 lần", "warn"), ("Đã phục hồi", "Phát tiếp phần còn thiếu", "live"),
    ("Hoàn thành", "Phát đủ thời lượng hoặc hết video", "live"), ("Dừng / hủy lịch", "Người vận hành dừng hoặc hủy", "neutral"),
    ("Phát chậm", "Chẩn đoán, tự nối lại khi cần", "warn"), ("Cần xử lý", "Lỗi không tự phục hồi được", "error"),
)
TELEGRAM_TOKEN = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,100}$")
TELEGRAM_POLL_SECONDS = 120
PAGES = (("Livestream", "Lịch phát, trạng thái và điều khiển trên một màn hình", "live"),
         ("Kho video", "Video trên máy và tải từ Google Drive", "video"),
         ("Nhật ký", "Sự kiện vận hành; khóa luồng luôn được che", "list"),
         ("Telegram", "Cảnh báo vận hành qua bot Telegram do engine gửi", "send"),
         ("Lên lịch hàng loạt", "Mỗi dòng là một live; tự kiểm tra và tự lưu nháp", "grid"))
NAV_ORDER = (0, 4, 1, 2, 3)


def format_bytes(value: int | float) -> str:
    size = float(value or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}".replace(".", ",") if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "0 B"


def clock(milliseconds: int | float | None) -> str:
    seconds = max(0, int(milliseconds or 0) // 1000)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def short_duration(value: str) -> str:
    text = str(value or "")
    return text[:-4] if text.endswith(".000") else text


def parse_start(value: str) -> datetime | None:
    try:
        return datetime.strptime(str(value or ""), "%d-%m-%Y %H:%M:%S")
    except ValueError:
        return None


def parse_iso(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


class MainWindow(QMainWindow):
    def __init__(self, bridge: EngineBridge, paths: RuntimePaths) -> None:
        super().__init__()
        self.bridge = bridge
        self.paths = paths
        self.online = False
        self.closing = False
        self.machine = None  # the MachineWindow opened beside this one (see __main__)
        self.streams: list[dict] = []
        self.jobs: list[dict] = []
        self.videos: list[dict] = []
        self.disk: dict = {}
        self.logs: deque[dict] = deque(maxlen=1000)
        self.stream_page = self.video_page = self.log_page = 0
        self.page_sizes = {"stream": PAGE_SIZE, "video": PAGE_SIZE, "log": 12}
        self.revisions = {"state": 0, "drive-job-state": 0}
        self.pending: set[str] = set()
        self.dialogs: set[QWidget] = set()
        self.bulk: dict[str, dict] = {}
        self.logs_dirty = False
        self.telegram: dict = {}
        self.upload_capacity: float | None = None
        self.speed_guard = "auto"
        self.lookup_generation = 0
        self.lookup_deadline = 0.0
        self.setWindowTitle("StreamNexa · Livestream Manager")
        self.setMinimumSize(1120, 680)
        self.resize(1280, 760)
        self._shell()
        self.bridge.events.connect(self.handle_event)
        self.tick = QTimer(self)
        self.tick.timeout.connect(self.render_clock)
        self.tick.start(1000)
        self.log_tick = QTimer(self)
        self.log_tick.timeout.connect(self.render_logs)
        self.log_tick.start(200)
        # Paste a bot token and the chat is found and filled in by itself.
        self.lookup_debounce = QTimer(self)
        self.lookup_debounce.setSingleShot(True)
        self.lookup_debounce.timeout.connect(self.auto_connect_telegram)
        self.lookup_poll = QTimer(self)
        self.lookup_poll.setSingleShot(True)
        self.lookup_poll.timeout.connect(self.lookup_chats)
        self.telegram_token.textChanged.connect(self.token_changed)
        QShortcut(QKeySequence("Ctrl+N"), self, activated=self.add_stream)
        QShortcut(QKeySequence("F5"), self, activated=self.refresh_all)
        self.update_actions()

    # ------------------------------------------------------------------ shell
    def _shell(self) -> None:
        shell = QWidget()
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._sidebar())
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(24, 22, 24, 20)
        body.setSpacing(18)
        heading = QHBoxLayout()
        heading.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = label(PAGES[0][0], "pageTitle")
        self.hint = label(PAGES[0][1], "muted")
        self.hint.setStyleSheet("font-size: 13px;")
        titles.addWidget(self.title)
        titles.addWidget(self.hint)
        heading.addLayout(titles, 1)
        self.header_actions = QStackedWidget()
        self.header_actions.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        heading.addWidget(self.header_actions)
        body.addLayout(heading)
        self.error_banner = label("", "error", wrap=True)
        self.error_banner.hide()
        body.addWidget(self.error_banner)
        self.pages = QStackedWidget()
        for page, actions in (self._dashboard(), self._videos(), self._logs(), self._telegram(), self._batch()):
            self.pages.addWidget(page)
            self.header_actions.addWidget(actions)
        body.addWidget(self.pages, 1)
        outer.addWidget(content, 1)
        self.setCentralWidget(shell)
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().showMessage("Ctrl+N thêm live · F5 làm mới · Engine chạy độc lập với giao diện")
        self.clock = QLabel()
        self.statusBar().addPermanentWidget(self.clock)
        self.render_clock()

    def _sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(224)
        nav = QVBoxLayout(sidebar)
        nav.setContentsMargins(14, 20, 14, 16)
        nav.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(10)
        mark = QLabel()
        mark.setFixedSize(32, 32)
        mark.setAlignment(Qt.AlignCenter)
        mark.setStyleSheet("background: #1F5FD1; border-radius: 8px;")
        mark.setPixmap(icon("play", "#FFFFFF", 16).pixmap(16, 16))
        brand.addWidget(mark)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(label("StreamNexa", "brand"))
        names.addWidget(label("LIVE CONTROL", "brandHint"))
        brand.addLayout(names, 1)
        nav.addLayout(brand)
        nav.addSpacing(20)
        self.nav_buttons: list[QPushButton] = []
        for index, (title, _hint, glyph) in enumerate(PAGES):
            item = QPushButton(title)
            item.setObjectName("nav")
            item.setCheckable(True)
            item.setCursor(Qt.PointingHandCursor)
            item.setIcon(nav_icon(glyph))
            item.setIconSize(QSize(18, 18))
            item.clicked.connect(lambda _checked=False, number=index: self.show_page(number))
            if index == 0:
                row = QHBoxLayout(item)
                row.setContentsMargins(0, 0, 10, 0)
                row.addStretch(1)
                self.nav_badge = label("0", "navBadge")
                self.nav_badge.setAlignment(Qt.AlignCenter)
                self.nav_badge.setAttribute(Qt.WA_TransparentForMouseEvents)
                row.addWidget(self.nav_badge)
            self.nav_buttons.append(item)
        for index in NAV_ORDER:
            nav.addWidget(self.nav_buttons[index])
        self.nav_buttons[0].setChecked(True)
        self.nav_badge.setProperty("active", "true")
        nav.addStretch(1)
        self.machine_button = QPushButton("Thông số máy")
        self.machine_button.setObjectName("nav")
        self.machine_button.setCursor(Qt.PointingHandCursor)
        self.machine_button.setIcon(nav_icon("list"))
        self.machine_button.setIconSize(QSize(18, 18))
        self.machine_button.setToolTip("Mở cửa sổ đo CPU, RAM, mạng của máy")
        self.machine_button.clicked.connect(lambda _checked=False: self.show_machine())
        nav.addWidget(self.machine_button)
        nav.addSpacing(8)
        engine = card("engineCard")
        engine_layout = QVBoxLayout(engine)
        engine_layout.setContentsMargins(12, 11, 12, 11)
        engine_layout.setSpacing(4)
        self.connection = label("●  Đang kết nối…", "engineState")
        self.connection.setStyleSheet("color: #F5C26B;")
        engine_layout.addWidget(self.connection)
        engine_layout.addWidget(label(f"Cổng {self.paths.port} · v{self.paths.version()}", "engineMeta"))
        engine_layout.addWidget(label("Đóng cửa sổ không dừng live", "engineMeta"))
        nav.addWidget(engine)
        return sidebar

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)
        return page, layout

    @staticmethod
    def _actions(*widgets: QWidget) -> QWidget:
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        for widget in widgets:
            row.addWidget(widget)
        return holder

    def _table_card(self, table: DataTable, change: Callable, note: str, bulk: QWidget | None = None) -> tuple[QFrame, QLabel, QLabel]:
        frame = card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        layout.addWidget(table, 1)
        footer = QFrame()
        footer.setObjectName("tableFooter")
        footer.setFixedHeight(48)
        row = QHBoxLayout(footer)
        row.setContentsMargins(16, 0, 16, 0)
        row.setSpacing(8)
        count = ElidedLabel(note, "muted")
        row.addWidget(count, 1)
        if bulk is not None:
            row.addWidget(bulk)
        previous = button("", lambda: change(-1), glyph="prev")
        following = button("", lambda: change(1), glyph="next")
        for widget, tip in ((previous, "Trang trước"), (following, "Trang sau")):
            widget.setProperty("size", "small")
            widget.setFixedWidth(32)
            widget.setToolTip(tip)
        position = label("1 / 1")
        position.setStyleSheet("font-size: 12px; font-weight: 600; padding: 0 4px;")
        row.addWidget(previous)
        row.addWidget(position)
        row.addWidget(following)
        layout.addWidget(footer)
        return frame, count, position

    # -------------------------------------------------------------- bulk delete
    def _bulk_bar(self, kind: str, table: DataTable) -> QWidget:
        """Shown in the table footer while boxes are ticked."""
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        everything = button("", lambda: self.check_everything(kind))
        clear = button("Bỏ chọn", lambda: table.set_checks(()))
        delete = button("", lambda: self.delete_checked(kind), "danger")
        for widget in (everything, clear, delete):
            widget.setProperty("size", "small")
            row.addWidget(widget)
        bar.hide()
        self.bulk[kind] = {"table": table, "bar": bar, "all": everything, "clear": clear, "delete": delete, "rows": {}, "running": None}
        table.checksChanged.connect(lambda: self.render_bulk(kind))
        return bar

    def keep_checks(self, kind: str, rows: list[dict]) -> None:
        """Rows now listed (all pages, after the search). Whatever is hidden, gone or in use is no longer ticked."""
        state = self.bulk[kind]
        state["rows"] = {row["key"]: row for row in rows if row["checkable"]}
        state["table"].set_checks(state["table"].checked & state["rows"].keys())
        self.render_bulk(kind)

    def check_everything(self, kind: str) -> None:
        self.bulk[kind]["table"].set_checks(self.bulk[kind]["rows"])

    def render_bulk(self, kind: str) -> None:
        state = self.bulk[kind]
        count, running = len(state["table"].checked), state["running"]
        state["bar"].setVisible(bool(count or running))
        state["all"].setText(f"Chọn cả {len(state['rows'])}")
        state["all"].setVisible(not running and state["table"].page_state() == "on" and count < len(state["rows"]))
        state["clear"].setVisible(not running)
        state["delete"].setText(f"Đang xóa {running['done']}/{running['total']}" if running else f"Xóa {count} {'video' if kind == 'video' else 'dòng'}")
        state["delete"].setEnabled(self.online and not running)

    def delete_checked(self, kind: str) -> None:
        state = self.bulk[kind]
        rows = [state["rows"][key] for key in state["rows"] if key in state["table"].checked]
        if not rows or state["running"] or not self.online:
            return
        names = "\n".join(f"• {row['cells'][0]}" for row in rows[:8]) + (f"\n• … và {len(rows) - 8} mục khác" if len(rows) > 8 else "")
        if kind == "video":
            size = format_bytes(sum(int(row["item"].get("sizeBytes") or 0) for row in rows))
            title, text = "Xóa video vĩnh viễn", f"Xóa {len(rows)} video ({size})?\n\n{names}\n\nFile bị xóa khỏi ổ đĩa, không thể hoàn tác."
        else:
            jobs = sum(row["kind"] == "job" for row in rows)
            title, text = "Xóa nhiều dòng", (f"Xóa {len(rows)} dòng?\n\n{names}\n\nKhông thể hoàn tác. File video được giữ nguyên."
                                           + (f" {jobs} lượt tải Google Drive sẽ bị hủy." if jobs else ""))
        if not self.confirm(title, text):
            return
        state["running"] = {"done": 0, "total": len(rows), "failed": [], "left": rows}
        self.delete_next(kind)

    def delete_next(self, kind: str) -> None:
        """One at a time through the ordinary commands: the engine refuses what is in use, the rest goes on."""
        state = self.bulk[kind]
        running = state["running"]
        self.render_bulk(kind)
        if not running["left"] or not self.online:
            state["running"] = None
            removed = running["total"] - len(running["failed"]) - len(running["left"])
            state["table"].set_checks(())
            self.refresh_videos()
            self.render_bulk(kind)
            self.statusBar().showMessage(f"Đã xóa {removed}/{running['total']} {'video' if kind == 'video' else 'dòng'}.", 8000)
            problems = running["failed"] + ([f"{len(running['left'])} mục chưa xóa vì mất kết nối engine"] if running["left"] else [])
            if problems:
                self.show_error(f"Còn {len(running['failed']) + len(running['left'])} mục chưa xóa được: " + "; ".join(problems[:3])
                                + ("…" if len(problems) > 3 else ""))
            return
        row = running["left"].pop(0)

        def finished(reason: object = None) -> None:
            running["done"] += 1
            if reason is not None:
                running["failed"].append(f"{row['cells'][0]} ({reason})")
            self.delete_next(kind)

        command, params = ("delete-video", {"path": row["item"]["path"]}) if kind == "video" else self.delete_command(row)
        if not self.request(command, params, success=lambda _result: finished(), failure=finished, key=f"bulk:{row['key']}"):
            finished("đang có yêu cầu khác")

    # -------------------------------------------------------------- dashboard
    def _dashboard(self) -> tuple[QWidget, QWidget]:
        page, layout = self._page()
        kpis = QHBoxLayout()
        kpis.setSpacing(14)
        self.kpi_live, self.kpi_waiting, self.kpi_attention, self.kpi_upload = (
            KpiCard("Đang phát"), KpiCard("Chờ lịch"), KpiCard("Cần xử lý"), KpiCard("Upload ước tính"))
        for widget in (self.kpi_live, self.kpi_waiting, self.kpi_attention, self.kpi_upload):
            kpis.addWidget(widget, 1)
        self.kpi_upload.make_clickable("Bấm để khai báo băng thông upload của máy")
        self.kpi_upload.clicked.connect(self.edit_upload_capacity)
        layout.addLayout(kpis)
        body = QHBoxLayout()
        body.setSpacing(16)
        self.stream_table = DataTable(["Livestream", "Chế độ", "Bắt đầu", "Tiến độ", "Trạng thái"], [27, 20, 16, 17, 20], checkable=True)
        self.stream_model = self.stream_table.rows_model
        self.stream_table.selectionModel().selectionChanged.connect(self.selection_changed)
        self.stream_table.doubleClicked.connect(self.edit_selected)
        self.stream_table.capacityChanged.connect(lambda rows: self.set_page_size("stream", rows))
        table_card, self.stream_count, self.stream_position = self._table_card(
            self.stream_table, self.change_stream_page, "", self._bulk_bar("stream", self.stream_table))
        self.empty = label("Chưa có livestream. Chọn “Thêm live” để lưu cấu hình đầu tiên.", "muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.stream_table.set_overlay(self.empty)
        body.addWidget(table_card, 1)
        body.addWidget(self._detail_panel())
        layout.addLayout(body, 1)
        self.search = SearchField("Tìm livestream hoặc video…", 280)
        self.search.textChanged.connect(self.search_changed)
        self.add_button = button("Thêm live", self.add_stream, "primary", glyph="plus")
        return page, self._actions(self.search, self.add_button)

    def _detail_panel(self) -> QFrame:
        panel = card()
        panel.setFixedWidth(300)
        self.detail_panel = panel
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.detail_stack = QStackedWidget()
        layout.addWidget(self.detail_stack, 1)
        # Overview when nothing is selected: upcoming schedules, never an empty panel.
        overview = QWidget()
        overview_layout = QVBoxLayout(overview)
        overview_layout.setContentsMargins(0, 0, 0, 0)
        overview_layout.setSpacing(10)
        overview_layout.addWidget(label("Tổng quan", "cardTitle"))
        overview_layout.addWidget(label("Chọn một livestream trong bảng để xem chi tiết và điều khiển.", "muted", wrap=True))
        self.overview_sections: dict[str, QLabel] = {}
        for title in ("ĐANG PHÁT", "LỊCH SẮP TỚI", "CẦN XỬ LÝ"):
            overview_layout.addWidget(divider())
            overview_layout.addWidget(label(title, "sectionLabel"))
            section = label("", "body")
            section.setAlignment(Qt.AlignTop | Qt.AlignLeft)
            section.setTextFormat(Qt.RichText)
            self.overview_sections[title] = section
            overview_layout.addWidget(section)
        overview_layout.addStretch(1)
        self.upcoming = self.overview_sections["LỊCH SẮP TỚI"]
        self.detail_stack.addWidget(overview)
        # Selected stream / Drive job.
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(12)
        top = QHBoxLayout()
        self.detail_title = ElidedLabel("", "cardTitle")
        self.detail_pill = Pill()
        top.addWidget(self.detail_title, 1)
        top.addWidget(self.detail_pill)
        detail_layout.addLayout(top)
        self.detail_meta = ElidedLabel("", "muted")
        detail_layout.addWidget(self.detail_meta)
        progress = QGridLayout()
        progress.setHorizontalSpacing(8)
        progress.setVerticalSpacing(2)
        self.detail_sent_caption = label("Đã phát", "muted")
        self.detail_target_caption = label("Mục tiêu", "muted")
        self.detail_sent = label("—", "bigNumber")
        self.detail_target = label("—", "bigNumber")
        self.detail_target.setProperty("tone", "muted")
        progress.addWidget(self.detail_sent_caption, 0, 0)
        progress.addWidget(self.detail_target_caption, 0, 1, Qt.AlignRight)
        progress.addWidget(self.detail_sent, 1, 0)
        progress.addWidget(self.detail_target, 1, 1, Qt.AlignRight)
        self.detail_meter = Meter(8, "live")
        progress.addWidget(self.detail_meter, 2, 0, 1, 2)
        detail_layout.addLayout(progress)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(7)
        self.detail_rows: list[tuple[QLabel, QLabel]] = []
        for row in range(7):
            name, value = label("", "muted"), ElidedLabel("", "", Qt.ElideMiddle)
            name.setStyleSheet("font-size: 13px;")
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            name.setFixedHeight(19)
            value.setFixedHeight(19)
            grid.addWidget(name, row, 0)
            grid.addWidget(value, row, 1)
            self.detail_rows.append((name, value))
        grid.setColumnStretch(1, 1)
        detail_layout.addLayout(grid)
        events_divider, events_title = divider(), label("SỰ KIỆN GẦN ĐÂY", "sectionLabel")
        detail_layout.addWidget(events_divider)
        detail_layout.addWidget(events_title)
        self.detail_events = label("", "muted")
        self.detail_events.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.detail_events.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        detail_layout.addWidget(self.detail_events, 1)
        self.detail_events_block = (events_divider, events_title, self.detail_events)
        detail_layout.addStretch(0)
        self.detail_stack.addWidget(detail)
        # Actions always sit at the bottom; enablement follows engine state.
        self.start_button = button("Bắt đầu livestream", lambda: self.control_stream("start"), "start")
        self.stop_button = button("Dừng livestream", lambda: self.control_stream("stop"), "danger")
        layout.addWidget(self.start_button)
        layout.addWidget(self.stop_button)
        secondary = QHBoxLayout()
        secondary.setSpacing(8)
        self.edit_button = button("Sửa", self.edit_selected)
        self.delete_button = button("Xóa", self.delete_selected)
        for widget in (self.edit_button, self.delete_button):
            secondary.addWidget(widget, 1)
        layout.addLayout(secondary)
        return panel

    # ----------------------------------------------------------------- videos
    def _videos(self) -> tuple[QWidget, QWidget]:
        page, layout = self._page()
        kpis = QHBoxLayout()
        kpis.setSpacing(14)
        self.kpi_videos, self.kpi_size, self.kpi_disk, self.kpi_in_use = (
            KpiCard("Tổng video"), KpiCard("Dung lượng"), KpiCard("Ổ đĩa còn trống"), KpiCard("Đang được dùng"))
        self.disk_meter = Meter(6, "info")
        self.disk_meter.setFixedWidth(48)
        self.kpi_disk.extra.addWidget(self.disk_meter, 0, Qt.AlignVCenter)
        for widget in (self.kpi_videos, self.kpi_size, self.kpi_disk, self.kpi_in_use):
            kpis.addWidget(widget, 1)
        layout.addLayout(kpis)
        self.video_table = DataTable(["Tên video", "Dung lượng", "Cập nhật", "Nguồn", "Trạng thái"], [40, 12, 18, 15, 15], right=(1,), checkable=True)
        self.video_model = self.video_table.rows_model
        self.video_table.selectionModel().selectionChanged.connect(self.update_actions)
        self.video_table.capacityChanged.connect(lambda rows: self.set_page_size("video", rows))
        table_card, self.video_count, self.video_position = self._table_card(
            self.video_table, self.change_video_page, "", self._bulk_bar("video", self.video_table))
        layout.addWidget(table_card, 1)
        self.video_search = SearchField("Tìm video…", 220)
        self.video_search.textChanged.connect(lambda _text: self.change_video_page(-10_000))
        self.delete_video_button = button("Xóa video", self.delete_video, "danger")
        return page, self._actions(self.video_search, button("Làm mới", self.refresh_videos),
                                   button("Mở thư mục", self.open_video_folder), self.delete_video_button)

    # ------------------------------------------------------------------- logs
    def _logs(self) -> tuple[QWidget, QWidget]:
        page, layout = self._page()
        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.log_filter = Chips(LOG_FILTERS)
        self.log_filter.currentIndexChanged.connect(self.filter_logs)
        filters.addWidget(self.log_filter)
        filters.addStretch(1)
        # 260 px keeps the five full-width chips and the search on one row at the minimum window size.
        self.log_search = SearchField("Tìm trong nhật ký…", 260)
        self.log_search.textChanged.connect(self.filter_logs)
        filters.addWidget(self.log_search)
        layout.addLayout(filters)
        self.log_table = DataTable(["Thời gian", "Mức", "Nhóm", "Nội dung"], [10, 14, 11, 65], row_height=40)
        self.log_model = self.log_table.rows_model
        self.log_table.capacityChanged.connect(lambda rows: self.set_page_size("log", rows))
        table_card, self.log_count, self.log_position = self._table_card(
            self.log_table, self.change_log_page, "Mới nhất ở trên · giữ 1.000 dòng của phiên giao diện · nhật ký đầy đủ do engine lưu")
        layout.addWidget(table_card, 1)
        return page, self._actions(button("Mở thư mục log", self.open_log_folder), button("Xóa hiển thị", self.clear_logs))

    # --------------------------------------------------------------- telegram
    def _telegram(self) -> tuple[QWidget, QWidget]:
        page, layout = self._page()
        columns = QHBoxLayout()
        columns.setSpacing(16)
        self.telegram_group = card()
        group = QVBoxLayout(self.telegram_group)
        group.setContentsMargins(20, 18, 20, 18)
        group.setSpacing(10)
        top = QHBoxLayout()
        top.addWidget(label("Kết nối bot", "cardTitle"), 1)
        self.telegram_pill = Pill("Chưa cấu hình", "neutral")
        top.addWidget(self.telegram_pill)
        group.addLayout(top)
        self.telegram_status = ElidedLabel("Chưa đọc cấu hình", "muted")
        group.addWidget(self.telegram_status)
        fields = QGridLayout()
        fields.setHorizontalSpacing(16)
        fields.setVerticalSpacing(6)
        self.telegram_token = QLineEdit()
        self.telegram_token.setEchoMode(QLineEdit.Password)
        self.telegram_token.setPlaceholderText("Dán bot token từ BotFather, app tự tìm Chat ID")
        self.telegram_chat = QLineEdit()
        self.telegram_chat.setPlaceholderText("Ví dụ -1001234567890")
        self.telegram_candidates = QComboBox()
        self.telegram_candidates.addItem("Chọn chat sau khi tìm…", "")
        # Explicit int overload: QComboBox also has a deprecated (QString) one.
        self.telegram_candidates.currentIndexChanged[int].connect(self.select_chat)
        fields.addWidget(label("Bot token", "fieldLabel"), 0, 0, 1, 2)
        fields.addWidget(self.telegram_token, 1, 0, 1, 2)
        fields.addWidget(label("Chat ID", "fieldLabel"), 2, 0)
        fields.addWidget(label("Chọn từ chat tìm thấy", "fieldLabel"), 2, 1)
        fields.addWidget(self.telegram_chat, 3, 0)
        fields.addWidget(self.telegram_candidates, 3, 1)
        fields.setRowMinimumHeight(2, 24)
        fields.setColumnStretch(0, 1)
        fields.setColumnStretch(1, 1)
        group.addLayout(fields)
        checks = QHBoxLayout()
        checks.setSpacing(8)
        self.lookup_button = button("Tìm chat tự động", self.auto_connect_telegram, glyph="search")
        checks.addWidget(self.lookup_button)
        checks.addWidget(button("Mở BotFather", lambda: QDesktopServices.openUrl(QUrl("https://t.me/BotFather"))))
        checks.addStretch(1)
        self.telegram_enabled = QCheckBox("Bật thông báo")
        checks.addWidget(self.telegram_enabled)
        group.addLayout(checks)
        group.addWidget(label("SỰ KIỆN ĐƯỢC GỬI", "sectionLabel"))
        events = QGridLayout()
        events.setHorizontalSpacing(8)
        events.setVerticalSpacing(6)
        for index, (title, detail, tone) in enumerate(TELEGRAM_EVENTS):
            events.addWidget(self._event_tile(title, detail, tone), index // 2, index % 2)
        group.addLayout(events, 1)
        group.addWidget(divider())
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addWidget(button("Lưu cấu hình", self.save_telegram, "primary"))
        actions.addWidget(button("Gửi tin thử", self.test_telegram))
        actions.addStretch(1)
        actions.addWidget(button("Xóa cấu hình", self.remove_telegram, "danger"))
        group.addLayout(actions)
        columns.addWidget(self.telegram_group, 3)
        side = QVBoxLayout()
        side.setSpacing(16)
        status = card()
        status_layout = QVBoxLayout(status)
        status_layout.setContentsMargins(20, 18, 20, 18)
        status_layout.setSpacing(10)
        status_layout.addWidget(label("Trạng thái", "cardTitle"))
        status_grid = QGridLayout()
        status_grid.setVerticalSpacing(10)
        self.telegram_facts: dict[str, QLabel] = {}
        for row, name in enumerate(("Bot", "Gửi tới", "Thông báo", "Bảo mật")):
            status_grid.addWidget(label(name, "muted"), row, 0)
            value = label("—")
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            status_grid.addWidget(value, row, 1)
            self.telegram_facts[name] = value
        self.telegram_facts["Bảo mật"].setText("Token mã hóa DPAPI")
        status_grid.setColumnStretch(1, 1)
        status_layout.addLayout(status_grid)
        side.addWidget(status)
        guide = card()
        guide_layout = QVBoxLayout(guide)
        guide_layout.setContentsMargins(20, 18, 20, 18)
        guide_layout.setSpacing(18)
        guide_layout.addWidget(label("Thiết lập lần đầu", "cardTitle"))
        self.telegram_steps: list[QLabel] = []
        for number, (title, detail) in enumerate((("Tạo bot với BotFather", "Nhận bot token dạng 123456:ABC…"),
                                                  ("Thêm bot vào nhóm hoặc nhắn cho bot", "Để Telegram ghi nhận nơi nhận cảnh báo"),
                                                  ("Dán token vào đây", "App tự kiểm tra bot và điền Chat ID"),
                                                  ("Lưu và gửi tin thử", "Xác nhận cảnh báo tới đúng nơi")), start=1):
            row = QHBoxLayout()
            row.setSpacing(12)
            badge = label(str(number))
            badge.setFixedSize(26, 26)
            badge.setAlignment(Qt.AlignCenter)
            self.telegram_steps.append(badge)
            row.addWidget(badge, 0, Qt.AlignTop)
            text = QVBoxLayout()
            text.setSpacing(1)
            heading = label(title)
            heading.setStyleSheet("font-weight: 600;")
            text.addWidget(heading)
            text.addWidget(label(detail, "muted"))
            row.addLayout(text, 1)
            guide_layout.addLayout(row)
        guide_layout.addStretch(1)
        side.addWidget(guide, 1)
        columns.addLayout(side, 2)
        layout.addLayout(columns, 1)
        self.set_telegram({})
        return page, self._actions()

    @staticmethod
    def _event_tile(title: str, detail: str, tone: str) -> QFrame:
        from .theme import TONES

        class EventTile(QFrame):
            # Title and description on two lines when the tile has the height for it; on the
            # minimum window size only the title shows (description stays in the tooltip),
            # so a description is never cut off with an ellipsis.
            def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
                super().resizeEvent(event)
                sub.setVisible(self.height() >= 44)

        tile = EventTile()
        tile.setMinimumHeight(34)
        tile.setMaximumHeight(56)
        tile.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        tile.setStyleSheet("QFrame { border: 1px solid #EEF2F6; border-radius: 8px; background: white; }"
                           " QLabel { border: none; background: transparent; }")
        row = QHBoxLayout(tile)
        row.setContentsMargins(12, 0, 12, 0)
        row.setSpacing(10)
        dot = QLabel()
        dot.setFixedSize(8, 8)
        dot.setStyleSheet(f"background: {TONES[tone][1]}; border-radius: 4px;")
        row.addWidget(dot, 0, Qt.AlignVCenter)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(1)
        text.addStretch(1)
        heading = label(title)
        heading.setStyleSheet("font-weight: 600; border: none;")
        text.addWidget(heading)
        sub = ElidedLabel(detail, "muted")
        text.addWidget(sub)
        text.addStretch(1)
        row.addLayout(text, 1)
        tile.setToolTip(f"{title}: {detail}")
        return tile

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Narrow windows give the table the room; the panel keeps every field.
        self.detail_panel.setFixedWidth(300 if self.width() >= 1260 else 252)
        # Short windows drop the recent-events block rather than squeezing facts.
        roomy = self.height() >= 740
        for widget in self.detail_events_block:
            widget.setVisible(roomy)

    # ------------------------------------------------------------- navigation
    def start(self) -> None:
        self.bridge.start()

    def show_page(self, number: int) -> None:
        self.pages.setCurrentIndex(number)
        self.header_actions.setCurrentIndex(number)
        self.title.setText(PAGES[number][0])
        self.hint.setText(PAGES[number][1])
        for index, item in enumerate(self.nav_buttons):
            item.setChecked(index == number)
        self.nav_badge.setProperty("active", "true" if number == 0 else "false")
        restyle(self.nav_badge)
        if number == 4:
            self.batch.table.setFocus()
        if self.online and number == 1:
            self.refresh_videos()
        elif self.online and number == 3:
            self.refresh_telegram()

    def _batch(self) -> tuple[QWidget, QWidget]:
        self.batch = BatchPage(self)
        return self.batch, self._actions(self.batch.check_button, self.batch.schedule_button)

    def machine_lives(self) -> list[dict]:
        """What the machine window shows and logs about running lives: names and speeds only."""
        return [{"name": str(item.get("name") or "Livestream")[:60], "speed": item.get("speedNow", item.get("speed")),
                 "lag": (item.get("lagNowMs", item.get("lagMs")) or 0) / 1_000, "status": item.get("status"), "slow": bool(item.get("slow")),
                 "mbps": (self.stream_kbps(item) / 1_000) or None}
                for item in self.streams if item.get("status") in STREAMING]

    def show_machine(self) -> None:
        if self.machine is not None:
            self.machine.reveal()

    def set_page_size(self, kind: str, rows: int) -> None:
        rows = max(3, rows)
        if self.page_sizes.get(kind) == rows:
            return
        self.page_sizes[kind] = rows
        {"stream": self.render_streams, "video": self.render_videos, "log": self.mark_logs_dirty}[kind]()

    # ---------------------------------------------------------------- request
    def request(self, command: str, params: dict | None = None, *, success: Callable | None = None,
                failure: Callable | None = None, key: str | None = None) -> bool:
        if self.closing:
            return False
        identity = key or command
        if identity in self.pending:
            return False
        self.pending.add(identity)
        self.update_actions()

        def complete(ok: bool, result: Any) -> None:
            self.pending.discard(identity)
            if self.closing:
                return
            self.update_actions()
            if ok:
                self.error_banner.hide()
                if success:
                    success(result)
            else:
                (failure or self.show_error)(result)

        accepted = self.bridge.request(command, params, success=lambda result: complete(True, result),
                                       failure=lambda reason: complete(False, reason))
        if not accepted:
            self.pending.discard(identity)
            self.update_actions()
        return accepted

    def handle_event(self, event: str, payload: Any) -> None:
        if self.closing or not isinstance(payload, dict):
            return
        if event == "ready":
            self.online = True
            self.connection.setStyleSheet("color: white;")
            self.connection.setText("<span style='color:#34C38F'>●</span>&nbsp; Engine đã kết nối")
            self.error_banner.hide()
            self.refresh_all()
            self.batch.ready()
            if any(isinstance(dialog, PlaylistDialog) for dialog in self.dialogs):
                # After a reconnect the editor learns which downloads the engine still has.
                self.request("drive-fetch-list", {}, success=lambda result: [
                    dialog.apply_fetch_state((result or {}).get("items") or [])
                    for dialog in list(self.dialogs) if isinstance(dialog, PlaylistDialog)])
        elif event == "state":
            self.revisions[event] += 1
            self.set_streams(payload)
        elif event == "drive-job-state":
            self.revisions[event] += 1
            self.set_jobs(payload)
        elif event == "batch-state":
            self.batch.apply_state(payload)
        elif event == "drive-fetch-state":
            for dialog in list(self.dialogs):
                if isinstance(dialog, PlaylistDialog):
                    dialog.apply_fetch_state(payload.get("items") or [])
        elif event == "download-progress":
            for job in self.jobs:
                if job.get("clientId") == payload.get("downloadId") and job.get("status") not in {"error", "finalizing", "handoff", "activated"}:
                    job.update({name: payload[name] for name in ("downloadedBytes", "totalBytes", "fileName") if name in payload})
                    job["status"] = "downloading"
            self.render_streams()
        elif event in {"backend-exit", "protocol-error"}:
            self.online = False
            self.connection.setText("<span style='color:#F5C26B'>●</span>&nbsp; Mất kết nối engine")
            self.show_error(payload.get("message") or "Đang kết nối lại với Engine…")
            self.batch.offline()
        elif event == "log":
            self.append_log(payload)
        elif event == "download-complete":
            self.refresh_videos()
        elif event == "download-error":
            self.append_log({"level": "ERROR", "category": "downloads", "message": payload.get("message") or "Tải video thất bại."})
        self.update_actions()

    def refresh_all(self) -> None:
        if not self.online:
            return
        for command, event, setter in (("list", "state", self.set_streams), ("list-drive-jobs", "drive-job-state", self.set_jobs)):
            revision = self.revisions[event]
            self.request(command, success=lambda result, marker=revision, kind=event, callback=setter:
                         callback(result) if self.revisions[kind] == marker else None)
        self.refresh_videos()
        self.refresh_telegram()
        self.request("get-settings", success=self.set_settings)

    def set_settings(self, result: dict) -> None:
        value = (result or {}).get("uploadMbps")
        self.upload_capacity = float(value) if value else None
        self.speed_guard = str((result or {}).get("speedGuard") or "auto")
        self.render_kpis()

    def edit_upload_capacity(self) -> None:
        if not self.online:
            return
        dialog = NetworkSettingsDialog(self, self.upload_capacity, self.speed_guard)
        if dialog.exec_() == NetworkSettingsDialog.Accepted:
            self.request("update-settings", {"uploadMbps": dialog.upload_value(), "speedGuard": dialog.mode.currentData()},
                         success=self.set_settings,
                         failure=lambda reason: self.show_error("Chưa lưu được cài đặt đường truyền: " + str(reason)))

    @staticmethod
    def stream_kbps(stream: dict) -> int:
        """Same estimate as the engine: source video + AAC 128 kbps (one ingest at a time)."""
        bitrate = int((stream.get("media") or {}).get("bitrateKbps") or 0)
        return bitrate + 128 if bitrate else 0

    def bandwidth_forecast(self, item: dict) -> str:
        """Upload after this start, as the engine will estimate it (warning only, never a block)."""
        current = sum(self.stream_kbps(stream) for stream in self.streams
                      if stream.get("status") in STREAMING and stream.get("id") != item.get("id")) / 1000
        own = self.stream_kbps(item) / 1000
        if not own:
            base = f"Băng thông upload hiện dùng ≈ {current:.1f} Mbps; live này được đo khi bắt đầu."
            total = current
        else:
            total = current + own
            base = f"Băng thông upload sau khi bắt đầu ≈ {total:.1f} Mbps."
        capacity = self.upload_capacity
        if not capacity:
            return base + " Chưa khai báo băng thông máy (bấm ô Upload ước tính)."
        if total > capacity:
            return base + f"\n⚠ Vượt {capacity:g} Mbps đã khai báo: live có thể bị giật hoặc buffer."
        if total > capacity * 0.8:
            return base + f"\n⚠ Gần chạm {capacity:g} Mbps đã khai báo."
        return base + f" Máy khai báo {capacity:g} Mbps."

    def set_streams(self, result: dict) -> None:
        self.streams = list(result.get("streams") or [])
        self.render_streams()

    def set_jobs(self, result: dict) -> None:
        self.jobs = list(result.get("jobs") or [])
        self.render_streams()

    @staticmethod
    def selected(view, model) -> dict | None:
        selected = view.selectionModel().selectedRows()
        return model.rows[selected[0].row()] if selected and selected[0].row() < len(model.rows) else None

    @staticmethod
    def replace_rows(view, model, rows: list[dict]) -> None:
        selected = MainWindow.selected(view, model)
        key = selected["key"] if selected else None
        model.replace(rows)
        if key is not None:
            for index, row in enumerate(rows):
                if row["key"] == key:
                    view.selectRow(index)
                    break

    # -------------------------------------------------------------- streams
    def stream_row(self, kind: str, item: dict) -> dict:
        config = item.get("input", {}) if kind == "job" else item
        name = str(config.get("name") or "Livestream")
        video = item.get("fileName") or Path(str(config.get("video") or "")).name or "Google Drive"
        if kind == "job":
            video = f"Google Drive · {video}" if video != "Google Drive" else video
        playlist_count = len(config.get("playlist") or [])
        if kind == "stream" and playlist_count >= 2:
            video = f"Danh sách {playlist_count} video"
            if item.get("status") in STREAMING and item.get("playlistCurrent"):
                video = f"{item.get('playlistIndex')}/{playlist_count} · {item['playlistCurrent']}"
        mode = config.get("playbackMode") or ("repeat_forever" if config.get("run247") else "repeat_duration")
        if mode == "repeat_forever":
            duration = "Liên tục 24/7"
        elif mode == "once":
            duration = "1 lượt · danh sách" if playlist_count >= 2 else "1 lượt · chờ tải"
        else:
            duration = "Lặp · " + short_duration(str(config.get("duration") or "—"))
        start_at = parse_start(config.get("startAt", ""))
        start = start_at.strftime("%d/%m %H:%M") if config.get("schedule") and start_at else "Thủ công"
        start_details = str(config.get("startAt") or "—") if config.get("schedule") else "Thủ công"
        if item.get("actualStartedAt"):
            start_details += f"\nBắt đầu thực tế: {item['actualStartedAt']}"
        progress_text, progress, tone, remaining_text = "—", None, "muted", ""
        status = str(item.get("status"))
        if kind == "stream":
            state = STATUS_LABELS.get(status, status)
            pill = STATUS_TONES.get(status, "neutral")
            if status == "Live" and item.get("slow"):
                state, pill = "Phát chậm", "warn"
            sent, target = item.get("mediaSentMs") or 0, item.get("mediaTargetMs")
            if mode == "once" and item.get("sourceDurationMs"):
                total = int(item["sourceDurationMs"])
                duration = "1 lượt · " + clock(total)
                position = int(item.get("sourcePositionMs") or 0)
                remaining_text = f"Còn lại: {clock(total - position)} nội dung nguồn"
                if status in STREAMING:
                    percentage = min(99, int(position * 100 / total))
                    progress = (position / total, "live", f"{clock(position)} · {percentage}%")
            elif status in STREAMING and target:
                progress = (sent / target, "live", f"{clock(sent)} · {min(99, int(sent * 100 / target))}%")
            elif status in STREAMING:
                progress_text, tone = f"Đã phát {clock(sent)}", ""
            if status == "Waiting" and item.get("targetStart"):
                begin = parse_start(item["targetStart"])
                if begin:
                    progress_text = "Còn " + clock((begin - datetime.now()).total_seconds() * 1000)
            elif status == "Ended" and sent:
                progress_text = f"Hoàn tất {clock(sent)}"
            elif status == "Stopped" and sent:
                progress_text = f"Dừng lúc {clock(sent)}"
            elif status == "Error":
                progress_text, tone = "Cần kiểm tra nhật ký", "error"
        else:
            state = {"countdown": f"Đợi {item.get('countdown', 0)}s", "queued": "Chờ tải", "finalizing": "Đang lưu",
                     "handoff": "Đang kích hoạt", "error": "Lỗi tải"}.get(status, "Đang tải")
            pill = "error" if status == "error" else "warn"
            if status == "downloading" and item.get("totalBytes"):
                percentage = min(100, int(item.get("downloadedBytes", 0) * 100 / item["totalBytes"]))
                state = f"Đang tải {percentage}%"
                progress = (percentage / 100, "info", f"{format_bytes(item.get('downloadedBytes', 0))} / {format_bytes(item['totalBytes'])}")
            short = None
            if item.get("armed"):
                short = "Đã hẹn"
                state = "Đã hẹn · " + state
                if mode == "once" and config.get("schedule") and start_at and start_at < datetime.now():
                    state = "Trễ hẹn · " + state
                    short = "Trễ hẹn"
        identifier = item.get("clientId") if kind == "job" else item.get("id")
        row = {"key": f"{kind}:{identifier}", "kind": kind, "item": item,
               "cells": [name, duration, start, progress[2] if progress else progress_text, state],
               "tooltips": [f"{name}\n{video}", duration, start_details,
                            (progress[2] if progress else progress_text) + (f"\n{remaining_text}" if remaining_text else ""), state],
               "sub": {0: video}, "pill": {4: pill}, "tone": {3: tone},
               "checkable": status in EDITABLE if kind == "stream" else status not in JOB_LOCKED}
        if not row["checkable"]:
            row["tooltips"][0] += "\nChưa xóa được: hãy dừng hoặc hủy lịch trước." if kind == "stream" else "\nChưa hủy được ở bước này."
        if progress:
            row["progress"] = {3: progress}
        if kind == "job" and short:
            row["pill_text"] = {4: short}
        return row

    def render_streams(self) -> None:
        rows = []
        query = self.search.text().strip().casefold()
        for kind, items in (("job", self.jobs), ("stream", self.streams)):
            for item in items:
                row = self.stream_row(kind, item)
                if query and query not in f"{row['cells'][0]} {row['sub'][0]}".casefold():
                    continue
                rows.append(row)
        size = self.page_sizes["stream"]
        visible, self.stream_page, pages = paginate(rows, self.stream_page, size)
        self.replace_rows(self.stream_table, self.stream_model, visible)
        self.keep_checks("stream", rows)
        first = self.stream_page * size + 1 if rows else 0
        self.stream_count.setText(f"Hiển thị {first}–{first + len(visible) - 1 if rows else 0} / {len(rows)}")
        self.stream_position.setText(f"{self.stream_page + 1} / {pages}")
        self.empty.setVisible(not rows)
        self.render_kpis()
        self.render_detail()
        self.update_actions()

    def render_kpis(self) -> None:
        live = [stream for stream in self.streams if stream.get("status") in STREAMING]
        waiting = [stream for stream in self.streams if stream.get("status") == "Waiting"]
        errors = sum(stream.get("status") == "Error" for stream in self.streams) + sum(job.get("status") == "error" for job in self.jobs)
        self.nav_badge.setText(str(len(self.streams) + len(self.jobs)))
        self.kpi_live.set(str(len(live)), f"/ {len(self.streams)} livestream", "live" if live else "")
        starts = sorted(filter(None, (parse_start(stream.get("targetStart") or "") for stream in waiting)))
        self.kpi_waiting.set(str(len(waiting)), f"gần nhất {starts[0].strftime('%H:%M %d/%m')}" if starts else "không có lịch chờ")
        self.kpi_attention.set(str(errors), f"lỗi · {len(self.jobs)} tác vụ Drive", "error" if errors else "")
        known = [stream for stream in live if self.stream_kbps(stream)]
        mbps = sum(self.stream_kbps(stream) for stream in known) / 1000
        capacity = self.upload_capacity
        if capacity:
            detail = f"/ {capacity:g} Mbps khai báo".replace(".", ",")
            tone = "error" if mbps > capacity else "warn" if mbps > capacity * 0.8 else ""
        else:
            detail, tone = ("Mbps · bấm để khai báo" if not live else "Mbps đang dùng"), ""
        if live and len(known) < len(live):
            detail += f" · {len(live) - len(known)} live chưa đo"
        self.kpi_upload.set(f"{mbps:.1f}".replace(".", ","), detail, tone)
        metrics = QFontMetrics(self.upcoming.font())
        fit = lambda text, room=170: escape(metrics.elidedText(str(text or "Livestream"), Qt.ElideRight, room))
        none = "<span style='color:#5B6B80'>{}</span>"
        lines = []
        for stream in live[:3]:
            sent, target = int(stream.get("mediaSentMs") or 0), stream.get("mediaTargetMs")
            share = f"{min(99, int(sent * 100 / target))}%" if target else clock(sent)
            lines.append(f"<b style='color:#0E7A4F'>{share}</b>&nbsp;&nbsp;{fit(stream.get('name'))}")
        self.overview_sections["ĐANG PHÁT"].setText("<br>".join(lines) or none.format("Không có live đang phát."))
        upcoming = sorted(((parse_start(stream.get("targetStart") or ""), stream.get("name")) for stream in waiting),
                          key=lambda pair: pair[0] or datetime.max)[:3]
        self.upcoming.setText("<br>".join(f"<b>{when.strftime('%H:%M %d/%m') if when else '—'}</b>&nbsp;&nbsp;{fit(name, 150)}"
                                          for when, name in upcoming) or none.format("Không có lịch chờ."))
        problems = [stream.get("name") for stream in self.streams if stream.get("status") == "Error"]
        problems += [(job.get("input") or {}).get("name") for job in self.jobs if job.get("status") == "error"]
        self.overview_sections["CẦN XỬ LÝ"].setText("<br>".join(f"<b style='color:#B42318'>Lỗi</b>&nbsp;&nbsp;{fit(name)}" for name in problems[:3])
                                                   or none.format("Không có lỗi cần xử lý."))

    def render_detail(self) -> None:
        row = self.selected(self.stream_table, self.stream_model)
        if not row:
            self.detail_stack.setCurrentIndex(0)
            return
        self.detail_stack.setCurrentIndex(1)
        item = row["item"]
        config = item.get("input", {}) if row["kind"] == "job" else item
        self.detail_title.setText(str(config.get("name") or "Livestream"))
        self.detail_pill.set(row.get("pill_text", {}).get(4, row["cells"][4]), row["pill"][4])
        facts: list[tuple[str, str]] = []
        if row["kind"] == "stream":
            hint = item.get("streamKeyHint")
            key_text = f"Khóa luồng …{hint}" if hint else ("Đã lưu khóa luồng" if item.get("streamKeyConfigured") else "Chưa có khóa luồng")
            self.detail_meta.setText(f"{key_text} · {row['cells'][1]}")
            sent, target = int(item.get("mediaSentMs") or 0), item.get("mediaTargetMs")
            if item.get("playbackMode") == "once" and item.get("sourceDurationMs"):
                sent, target = int(item.get("sourcePositionMs") or 0), int(item["sourceDurationMs"])
            self.detail_sent_caption.setText("Đã phát")
            self.detail_target_caption.setText("Mục tiêu" if target else "Chế độ")
            self.detail_sent.setText(clock(sent))
            self.detail_target.setText(clock(target) if target else ("24/7" if item.get("run247") else short_duration(str(item.get("duration") or "—"))))
            self.detail_meter.set(sent / target if target else 0, "live" if item.get("status") != "Error" else "error")
            media = item.get("media") or {}
            playlist_items = item.get("playlist") or []
            live = item.get("status") == "Live"
            if len(playlist_items) >= 2:
                order = "ngẫu nhiên" if item.get("playlistOrder") == "shuffle" else "theo thứ tự"
                if item.get("status") in STREAMING and item.get("playlistCurrent"):
                    facts.append(("Đang phát", f"{item.get('playlistIndex')}/{len(playlist_items)} · {item['playlistCurrent']}"))
                    facts.append(("Kế tiếp", item.get("playlistNext") or ("ngẫu nhiên" if order == "ngẫu nhiên" else "hết danh sách")))
                else:
                    facts.append(("Danh sách", f"{len(playlist_items)} video · {order}"))
            else:
                facts.append(("Video", Path(str(item.get("video") or "")).name or "—"))
            if media:
                bitrate = f" · {(media.get('bitrateKbps') or 0) / 1000:.1f} Mbps".replace(".", ",") if media.get("bitrateKbps") else ""
                codec = " · H.265" if media.get("videoCodec") == "hevc" else ""
                facts.append(("Định dạng", f"{media.get('height', '?')}p{round(media.get('frameRate') or 0)}{codec}{bitrate}"))
            else:
                facts.append(("Định dạng", "Kiểm tra khi bắt đầu"))
            speed = item.get("speedNow", item.get("speed"))
            if live and speed is not None:
                lag = int(item.get("lagNowMs", item.get("lagMs")) or 0) / 1000
                lag_text = f" · chậm {lag:.0f} s" if lag >= 2 else " · đúng thời gian thực"
                facts.append(("Tốc độ", f"{float(speed):.2f}x".replace(".", ",") + lag_text))
            planned, hard = parse_iso(item.get("plannedEndAt")), parse_iso(item.get("hardEndAt"))
            if planned:
                facts.append(("Kết thúc dự kiến", planned.strftime("%H:%M:%S %d/%m")))
            if hard:
                facts.append(("Trần an toàn", hard.strftime("%H:%M:%S %d/%m")))
            on_backup = " · server dự phòng" if item.get("ingestServer") == "backup" else ""
            facts.append(("Phục hồi", f"{int(item.get('retryCount') or 0)} lần{on_backup}"))
        else:
            self.detail_meta.setText("Tác vụ Google Drive · " + row["cells"][1])
            done, total = int(item.get("downloadedBytes") or 0), int(item.get("totalBytes") or 0)
            self.detail_sent_caption.setText("Đã tải")
            self.detail_target_caption.setText("Kích thước")
            self.detail_sent.setText(format_bytes(done))
            self.detail_target.setText(format_bytes(total) if total else "—")
            self.detail_meter.set(done / total if total else 0, "info")
            facts += [("Nguồn", "Google Drive"), ("Tệp", str(item.get("fileName") or "—")),
                      ("Kích hoạt", "Đã hẹn tự phát" if item.get("armed") else "Chưa kích hoạt"),
                      ("Bắt đầu", row["cells"][2])]
        for index, (name, value) in enumerate(self.detail_rows):
            if index < len(facts):
                name.setText(facts[index][0])
                value.setText(facts[index][1])
                if facts[index][0] == "Phục hồi" and item.get("ingestServer") == "backup":
                    value.setToolTip("Server chính không kết nối được; live đang phát qua server dự phòng của YouTube")
                name.show()
                value.show()
            else:
                name.hide()
                value.hide()
        prefix = f"{config.get('name')}:"
        events = [entry for entry in self.logs if entry["message"].startswith(prefix)][-4:]
        metrics = QFontMetrics(self.detail_events.font())
        width = max(80, self.detail_events.width() - 48)
        self.detail_events.setText("<br>".join(
            f"<span style='color:#5B6B80'>{escape(str(entry['timestamp'])[-8:-3])}</span>&nbsp;&nbsp;"
            f"<span style='color:#0F1B2D'>{escape(metrics.elidedText(entry['message'][len(prefix):].strip(), Qt.ElideRight, width))}</span>"
            for entry in reversed(events)) or "Chưa có sự kiện trong phiên giao diện này.")

    def search_changed(self) -> None:
        self.stream_page = 0
        self.render_streams()

    def change_stream_page(self, delta: int) -> None:
        self.stream_page += delta
        self.render_streams()

    def selection_changed(self, *_args) -> None:
        self.render_detail()
        self.update_actions()

    def update_actions(self, *_args) -> None:
        if not hasattr(self, "delete_video_button"):
            return
        row = self.selected(self.stream_table, self.stream_model)
        item = row["item"] if row else {}
        is_stream = bool(row and row["kind"] == "stream")
        status = item.get("status")
        busy = bool(row and row["key"] in self.pending)
        once_job = bool(row and not is_stream and item.get("input", {}).get("playbackMode") == "once")
        self.add_button.setEnabled(self.online)
        self.edit_button.setEnabled(self.online and is_stream and status in EDITABLE and not busy)
        self.start_button.setEnabled(self.online and not busy and ((is_stream and status in STARTABLE) or (once_job and not item.get("armed") and status != "error")))
        self.stop_button.setEnabled(self.online and not busy and ((is_stream and status in STOPPABLE) or (once_job and bool(item.get("armed")))))
        self.delete_button.setEnabled(self.online and bool(row) and not busy and (status in EDITABLE if is_stream else status not in JOB_LOCKED))
        for kind in self.bulk:
            self.render_bulk(kind)
        self.delete_button.setText("Xóa" if is_stream or not row else "Hủy tải")
        # One primary control: Stop while streaming/armed, otherwise Start.
        stopping = self.stop_button.isEnabled() or (is_stream and status in {"Stopping"})
        self.stop_button.setVisible(stopping)
        self.start_button.setVisible(not stopping)
        video = self.selected(self.video_table, self.video_model)
        self.delete_video_button.setEnabled(self.online and bool(video and video["item"].get("deletable")) and "delete-video" not in self.pending)
        self.telegram_group.setEnabled(self.online and "telegram-mutation" not in self.pending)
        self.lookup_button.setEnabled(self.online and "telegram-lookup" not in self.pending)

    # --------------------------------------------------------------- dialogs
    def track_dialog(self, dialog: QWidget) -> None:
        self.dialogs.add(dialog)
        dialog.destroyed.connect(lambda *_args: self.dialogs.discard(dialog))
        dialog.show()

    def add_stream(self) -> None:
        if self.online:
            self.track_dialog(StreamDialog(self, self.save_stream, inspector=self.inspect_for_dialog, requester=self.request_for_dialog))

    def edit_selected(self, *_args) -> None:
        row = self.selected(self.stream_table, self.stream_model)
        if self.online and row and row["kind"] == "stream" and row["item"].get("status") in EDITABLE:
            self.track_dialog(StreamDialog(self, self.save_stream, row["item"], inspector=self.inspect_for_dialog,
                                           requester=self.request_for_dialog))

    def inspect_for_dialog(self, dialog: StreamDialog, video: str, generation: int) -> None:
        self.request("inspect-video", {"video": video},
                     success=lambda result: dialog.apply_inspection(generation, result=result) if dialog in self.dialogs else None,
                     failure=lambda error: dialog.apply_inspection(generation, error=error) if dialog in self.dialogs else None,
                     key=f"inspect:{id(dialog)}:{generation}")

    def request_for_dialog(self, command: str, params: dict, success: Callable | None, failure: Callable | None,
                           key: str) -> bool:
        """Engine requests made by an open dialog (playlist Drive links); callbacks stay on the UI thread."""
        return self.request(command, params, success=success, failure=failure, key=key)

    def save_stream(self, dialog: StreamDialog, config: dict, drive: str | None, activate: bool = False) -> None:
        stream = dialog.stream
        command = "queue-drive-stream" if drive else "update" if stream else "add"
        params = {"stream": config}
        if drive:
            if not hasattr(dialog, "drive_client_id"):
                dialog.drive_client_id = "drive-" + uuid.uuid4().hex
            params.update({"url": drive, "clientId": dialog.drive_client_id, "targetId": stream.get("id") if stream else None})
            if activate:
                if not hasattr(dialog, "drive_activation_id"):
                    dialog.drive_activation_id = uuid.uuid4().hex
                params.update({"activate": True, "activationId": dialog.drive_activation_id})
        elif stream:
            params["id"] = stream["id"]
        else:
            if not hasattr(dialog, "creation_uid"):
                dialog.creation_uid = uuid.uuid4().hex
            config["uid"] = dialog.creation_uid

        def done(result: Any) -> None:
            if dialog in self.dialogs:
                dialog.key.clear()
                dialog.accept()
            self.refresh_videos()
            if activate and drive:
                # Queue and explicit activation commit together, so a tiny
                # download cannot finish/remove the job before a second Start.
                self.statusBar().showMessage("Đã lưu và kích hoạt lịch. Drive tải trễ sẽ phát khi sẵn sàng.", 8000)
            elif activate:
                destination = {"id": result["id"]}
                destination["playbackMode"] = config.get("playbackMode", "repeat_duration")
                self.request("start", destination, key=f"activate:{destination.get('jobId') or destination.get('id')}",
                             success=lambda _result: self.statusBar().showMessage("Đã kích hoạt. Drive tải trễ sẽ phát khi sẵn sàng.", 8000),
                             failure=lambda reason: self.show_error("Đã lưu nhưng chưa xác nhận kích hoạt: " + str(reason)))
            else:
                self.statusBar().showMessage("Đã lưu cấu hình. Chọn Bắt đầu khi muốn phát.", 8000)

        accepted = self.request(command, params, success=done,
                                failure=lambda reason: dialog.show_failure(reason) if dialog in self.dialogs else None,
                                key=f"stream:{stream['id']}" if stream else f"new:{id(dialog)}")
        if not accepted:
            dialog.show_failure("Yêu cầu trước đang được xử lý. Vui lòng đợi.")

    def confirm(self, title: str, text: str) -> bool:
        return ask(self, title, text)

    def control_stream(self, command: str) -> None:
        row = self.selected(self.stream_table, self.stream_model)
        if not row or not self.online:
            return
        item = row["item"]
        if row["kind"] == "job":
            if item.get("input", {}).get("playbackMode") != "once":
                return
            if self.confirm("Điều khiển lịch chờ video", "Kích hoạt lịch; tải xong muộn sẽ phát muộn?" if command == "start" else "Hủy ý định tự phát? Video vẫn tiếp tục tải."):
                self.request(command, {"jobId": item["clientId"], "activationId": uuid.uuid4().hex, "playbackMode": "once"}, key=row["key"])
            return
        if item.get("status") not in (STARTABLE if command == "start" else STOPPABLE):
            return
        text = f"Bắt đầu “{item.get('name')}”?" if command == "start" else f"Dừng hoặc hủy lịch “{item.get('name')}”?"
        if command == "start" and item.get("status") == "Stopped" and item.get("playbackMode") == "once":
            text += " Đây là phiên mới phát lại từ đầu video."
        if command == "start":
            text += "\n\n" + self.bandwidth_forecast(item)
        if self.confirm("Xác nhận điều khiển", text):
            self.request(command, {"id": item["id"], "playbackMode": item.get("playbackMode")}, key=row["key"])

    @staticmethod
    def delete_command(row: dict) -> tuple[str, dict]:
        item = row["item"]
        if row["kind"] == "job":
            return "dismiss-drive-job" if item.get("status") == "error" else "cancel-drive-job", {"jobId": item["clientId"]}
        return "delete", {"id": item["id"]}

    def delete_selected(self) -> None:
        row = self.selected(self.stream_table, self.stream_model)
        if not row or not self.online:
            return
        item = row["item"]
        command, params = self.delete_command(row)
        if row["kind"] == "job":
            if item.get("status") in JOB_LOCKED:
                return
            text = "Hủy hoặc bỏ tác vụ Google Drive này?"
        else:
            if item.get("status") not in EDITABLE:
                return
            text = f"Xóa cấu hình “{item.get('name')}”? File video được giữ nguyên."
        if self.confirm("Xác nhận", text):
            self.request(command, params, key=row["key"], success=lambda _result: self.refresh_videos())

    # ---------------------------------------------------------------- videos
    def refresh_videos(self, *_args) -> None:
        if self.online:
            self.request("list-videos", success=self.set_videos)

    def set_videos(self, result: dict) -> None:
        self.videos = list(result.get("videos") or [])
        self.disk = dict(result.get("disk") or {})
        self.render_videos()

    def render_videos(self) -> None:
        rows = []
        query = self.video_search.text().strip().casefold()
        for video in self.videos:
            name = str(video.get("name") or "")
            if query and query not in name.casefold():
                continue
            modified = datetime.fromtimestamp(float(video["modifiedAt"])).strftime("%d/%m/%Y %H:%M") if video.get("modifiedAt") else "—"
            source = "Kho quản lý" if video.get("source") == "managed" else "Đã cấu hình"
            status, tone = ("Đang dùng", "live") if video.get("inUse") else ("Sẵn sàng", "neutral")
            folder = str(Path(str(video.get("path") or "")).parent)
            rows.append({"key": str(video.get("path")), "item": video, "checkable": bool(video.get("deletable")), "sub": {0: folder}, "pill": {4: tone}, "right": (1,),
                         "cells": [name, format_bytes(video.get("sizeBytes", 0)), modified, source, status],
                         "tooltips": [f"{name}\n{video.get('path')}" + ("" if video.get("deletable") else "\nKhông xóa được: đang được dùng hoặc nằm ngoài kho."), format_bytes(video.get("sizeBytes", 0)), modified, source, status]})
        size = self.page_sizes["video"]
        visible, self.video_page, pages = paginate(rows, self.video_page, size)
        self.replace_rows(self.video_table, self.video_model, visible)
        self.keep_checks("video", rows)
        first = self.video_page * size + 1 if rows else 0
        self.video_count.setText(f"Hiển thị {first}–{first + len(visible) - 1 if rows else 0} / {len(rows)} · bảo trì tự động không bao giờ xóa video")
        self.video_position.setText(f"{self.video_page + 1} / {pages}")
        total = sum(int(video.get("sizeBytes") or 0) for video in self.videos)
        size_text = format_bytes(total).split(" ")
        self.kpi_videos.set(str(len(self.videos)), "video trong kho")
        self.kpi_size.set(size_text[0], size_text[1] if len(size_text) > 1 else "")
        free, capacity = int(self.disk.get("freeBytes") or 0), int(self.disk.get("totalBytes") or 0)
        if capacity:
            self.kpi_disk.set(str(free // 1024 ** 3), f"GiB / {capacity // 1024 ** 3}", "error" if free < capacity * 0.05 else "")
            self.kpi_disk.setToolTip(f"Còn trống {format_bytes(free)} trên {format_bytes(capacity)}")
            self.disk_meter.set(1 - free / capacity, "error" if free < capacity * 0.05 else "info")
        else:
            self.kpi_disk.set("—", "chưa đọc được ổ đĩa")
            self.disk_meter.set(0)
        in_use = sum(bool(video.get("inUse")) for video in self.videos)
        self.kpi_in_use.set(str(in_use), "video không thể xóa")
        self.update_actions()

    def change_video_page(self, delta: int) -> None:
        self.video_page += delta
        self.render_videos()

    def open_video_folder(self) -> None:
        self.open_folder(self.paths.data / "videos")

    def open_log_folder(self) -> None:
        self.open_folder(self.paths.data / "logs")

    def open_folder(self, folder: Path) -> None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                raise OSError("Không mở được thư mục.")
        except OSError as exc:
            self.show_error(exc)

    def delete_video(self) -> None:
        row = self.selected(self.video_table, self.video_model)
        if row and row["item"].get("deletable") and self.confirm("Xóa video vĩnh viễn", f"Xóa file “{row['item'].get('name')}”? Không thể hoàn tác."):
            self.request("delete-video", {"path": row["item"]["path"]}, success=lambda _result: self.refresh_videos())

    # ------------------------------------------------------------------ logs
    def append_log(self, payload: dict) -> None:
        # Engine already redacts keys; never log request params or configuration.
        self.logs.append({"timestamp": payload.get("timestamp") or datetime.now().strftime("%H:%M:%S"),
                          "level": payload.get("level", "INFO"), "category": payload.get("category", "operations"),
                          "message": str(payload.get("message") or "")[:4000]})
        self.logs_dirty = True

    def show_error(self, reason: object) -> None:
        text = str(reason) or "Yêu cầu không thành công."
        self.error_banner.setText(text[:600])
        self.error_banner.show()
        self.append_log({"level": "ERROR", "category": "operations", "message": text})

    def mark_logs_dirty(self, *_args) -> None:
        self.logs_dirty = True

    def filter_logs(self, *_args) -> None:
        self.log_page = 0
        self.logs_dirty = True

    def change_log_page(self, delta: int) -> None:
        self.log_page += delta
        self.logs_dirty = True
        self.render_logs()

    @staticmethod
    def log_matches(entry: dict, choice: int) -> bool:
        category = LOG_CATEGORIES.get(entry["category"], "Vận hành")
        return (choice == 0 or (choice == 1 and entry["level"] in {"WARN", "ERROR"})
                or (choice > 1 and category == LOG_FILTERS[choice]))

    def render_logs(self) -> None:
        if not self.logs_dirty:
            return
        self.logs_dirty = False
        choice = self.log_filter.currentIndex()
        query = self.log_search.text().strip().casefold()
        self.log_filter.set_counts([sum(self.log_matches(entry, index) for entry in self.logs) for index in range(len(LOG_FILTERS))])
        rows = []
        for position, entry in enumerate(reversed(self.logs)):
            if not self.log_matches(entry, choice) or (query and query not in entry["message"].casefold()):
                continue
            level, tone = LOG_LEVELS.get(entry["level"], (entry["level"], "neutral"))
            timestamp = str(entry["timestamp"])
            short = timestamp[11:19] if len(timestamp) >= 19 and timestamp[10] in "T " else timestamp[-8:]
            category = LOG_CATEGORIES.get(entry["category"], "Vận hành")
            rows.append({"key": f"log:{len(self.logs) - position}:{timestamp}", "item": entry, "strong": False,
                         "cells": [short, level, category, entry["message"]], "pill": {1: tone}, "mono": (0,),
                         "tone": {0: "muted", 2: "muted"}, "tooltips": [timestamp, level, category, entry["message"]]})
        size = self.page_sizes["log"]
        visible, self.log_page, pages = paginate(rows, self.log_page, size)
        self.log_model.replace(visible)
        self.log_position.setText(f"{self.log_page + 1} / {pages}")

    def clear_logs(self) -> None:
        self.logs.clear()
        self.logs_dirty = True

    # -------------------------------------------------------------- telegram
    def refresh_telegram(self) -> None:
        if self.online:
            self.request("telegram-status", success=self.set_telegram)

    def set_telegram(self, result: dict) -> None:
        self.telegram = dict(result or {})
        self.telegram_chat.setText(str(result.get("chatId") or ""))
        self.telegram_enabled.setChecked(bool(result.get("enabled")))
        configured = bool(result.get("configured"))
        bot = f"@{result.get('botUsername')}" if result.get("botUsername") else ("Đã lưu" if configured else "—")
        target = str(result.get("chatTitle") or result.get("chatId") or "—")
        self.telegram_status.setText(f"Đã cấu hình {bot} · {target}" if configured else "Chưa cấu hình Telegram")
        if configured and result.get("enabled"):
            self.telegram_pill.set("● Đang hoạt động", "live")
        elif configured:
            self.telegram_pill.set("Đã tắt thông báo", "warn")
        else:
            self.telegram_pill.set("Chưa cấu hình", "neutral")
        self.telegram_facts["Bot"].setText(bot)
        self.telegram_facts["Gửi tới"].setText(target)
        self.telegram_facts["Thông báo"].setText("Bật" if result.get("enabled") else "Tắt")
        done = [configured, configured and bool(result.get("chatId")), bool(result.get("chatId")), configured and bool(result.get("enabled"))]
        for number, (badge, complete) in enumerate(zip(self.telegram_steps, done), start=1):
            badge.setText("✓" if complete else str(number))
            badge.setStyleSheet("border-radius: 13px; font-size: 12px; font-weight: 700; "
                                + ("background: #E3F5EC; color: #0E7A4F;" if complete else "background: #EEF1F5; color: #3D4B5F;"))

    def token_changed(self, text: str) -> None:
        """A complete token starts the lookup by itself; partial typing never calls the engine."""
        self.lookup_poll.stop()
        self.lookup_generation += 1
        if TELEGRAM_TOKEN.fullmatch(text.strip()):
            self.lookup_debounce.start(500)
        else:
            self.lookup_debounce.stop()

    def auto_connect_telegram(self) -> None:
        """Verify the bot, then find and fill the chat; a blank field uses the saved bot."""
        if not self.online:
            return
        self.lookup_poll.stop()
        self.lookup_generation += 1
        generation = self.lookup_generation
        self.lookup_deadline = time.monotonic() + TELEGRAM_POLL_SECONDS
        self.telegram_status.setText("Đang kiểm tra bot…")

        def verified(result: dict) -> None:
            if generation != self.lookup_generation:
                return
            self.telegram_bot = str(result.get("username") or "")
            self.telegram_status.setText(f"Bot hợp lệ @{self.telegram_bot or 'bot'} · đang tìm chat…")
            self.lookup_chats(generation)

        self.request("telegram-verify", {"token": self.telegram_token.text().strip()}, key="telegram-lookup",
                     success=verified, failure=lambda reason: self.lookup_failed(generation, reason))

    def verify_telegram(self) -> None:
        self.auto_connect_telegram()

    def discover_chats(self) -> None:
        self.auto_connect_telegram()

    def lookup_failed(self, generation: int, reason: object) -> None:
        if generation == self.lookup_generation:
            self.lookup_poll.stop()
            self.telegram_status.setText(str(reason) or "Không kiểm tra được bot.")

    def lookup_chats(self, generation: int | None = None) -> None:
        generation = self.lookup_generation if generation is None else generation
        if generation != self.lookup_generation or not self.online:
            return

        def found(result: dict) -> None:
            if generation != self.lookup_generation:
                return
            chats = [chat for chat in result.get("chats", []) if chat.get("chatId")]
            self.telegram_candidates.blockSignals(True)
            self.telegram_candidates.clear()
            self.telegram_candidates.addItem("Chọn chat khác…" if chats else "Chưa tìm thấy chat", "")
            for chat in chats:
                self.telegram_candidates.addItem(f"{chat.get('title') or 'Chat'} · {chat.get('chatId')}", str(chat.get("chatId")))
            recommended = str(result.get("recommended") or (chats[0]["chatId"] if chats else ""))
            index = self.telegram_candidates.findData(recommended) if recommended else -1
            if index > 0:
                self.telegram_candidates.setCurrentIndex(index)
            self.telegram_candidates.blockSignals(False)
            if recommended:
                chosen = next(chat for chat in chats if str(chat["chatId"]) == recommended)
                self.telegram_chat.setText(recommended)
                self.telegram_enabled.setChecked(True)
                self.telegram_status.setText(f"Đã tự điền “{chosen.get('title') or recommended}”. Bấm Lưu cấu hình để áp dụng.")
                return
            remaining = int(self.lookup_deadline - time.monotonic())
            if remaining <= 0:
                self.telegram_status.setText("Chưa thấy chat nào. Thêm bot vào nhóm hoặc nhắn cho bot rồi bấm Tìm chat tự động.")
                return
            bot = f"@{self.telegram_bot}" if getattr(self, "telegram_bot", "") else "bot"
            self.telegram_status.setText(f"Hãy nhắn 1 tin cho {bot} hoặc thêm bot vào nhóm · đang tự dò ({remaining}s)")
            self.lookup_poll.start(3000)

        self.request("telegram-discover-chats", {"token": self.telegram_token.text().strip()}, key="telegram-lookup",
                     success=found, failure=lambda reason: self.lookup_failed(generation, reason))

    def select_chat(self, _index: int) -> None:
        value = self.telegram_candidates.currentData()
        if value:
            self.telegram_chat.setText(str(value))

    def save_telegram(self) -> None:
        def done(result: dict) -> None:
            self.telegram_token.clear()
            self.set_telegram(result)
        self.request("telegram-save", {"token": self.telegram_token.text().strip(), "chatId": self.telegram_chat.text().strip(),
                     "enabled": self.telegram_enabled.isChecked()}, success=done, key="telegram-mutation")

    def test_telegram(self) -> None:
        self.request("telegram-test", {"token": self.telegram_token.text().strip(), "chatId": self.telegram_chat.text().strip()},
                     success=lambda _result: self.telegram_status.setText("Đã gửi tin nhắn thử thành công."), key="telegram-mutation")

    def remove_telegram(self) -> None:
        if self.confirm("Xóa Telegram", "Xóa cấu hình bot đã lưu?"):
            def done(result: dict) -> None:
                self.telegram_token.clear()
                self.set_telegram(result)
            self.request("telegram-remove", success=done, key="telegram-mutation")

    # ----------------------------------------------------------------- misc
    def render_clock(self) -> None:
        self.clock.setText(datetime.now().strftime("%d/%m/%Y  %H:%M:%S"))
        if any(stream.get("status") in {"Waiting", *STREAMING} for stream in self.streams):
            self.render_streams()

    def closeEvent(self, event) -> None:
        self.batch.shutdown()  # sends the last edit while requests are still accepted
        self.closing = True
        self.tick.stop()
        self.log_tick.stop()
        self.lookup_debounce.stop()
        self.lookup_poll.stop()
        self.telegram_token.clear()
        for dialog in tuple(self.dialogs):
            if isinstance(dialog, StreamDialog):
                dialog.key.clear()
                # UI close is allowed even while an accepted backend request
                # continues. Do not leave a disabled modal window alive.
                dialog.set_busy(False)
            dialog.close()
        if self.machine is not None:
            self.machine.shutdown()
        self.bridge.close()  # Deliberately sends no stop or shutdown-engine command.
        super().closeEvent(event)
