from __future__ import annotations

import re
import uuid
from datetime import timedelta
from typing import Callable

from pathlib import Path

from PySide2.QtCore import QDateTime, QDir, QModelIndex, QStandardPaths, QTimer, Qt, Signal
from PySide2.QtWidgets import (QAbstractItemView, QCheckBox, QDateTimeEdit, QDialog, QFileSystemModel, QFrame, QGridLayout,
                               QDoubleSpinBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPlainTextEdit, QSizePolicy,
                               QSpinBox, QStackedWidget, QTableView, QTreeView, QVBoxLayout, QWidget)

from .contract import build_stream_input, split_duration
from .widgets import ChoiceCards, ElidedLabel, Pill, RowDelegate, RowsModel, ScheduleToggle, Segmented, ask, button, label

__all__ = ["StreamDialog", "CalibrationDialog", "button"]

DURATION_INPUT = re.compile(r"^\s*(\d{1,4}:[0-5]\d:[0-5]\d)(?:\.(\d{1,3}))?\s*$")


def _field(caption: str, widget: QWidget) -> QWidget:
    holder = QWidget()
    layout = QVBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.addWidget(label(caption, "fieldLabel"))
    layout.addWidget(widget)
    return holder


def _section(title: str) -> QLabel:
    return label(title, "sectionLabel")


def format_clock(milliseconds: int) -> str:
    seconds = max(0, int(milliseconds) // 1000)
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class StreamDialog(QDialog):
    """Only collects intent. Backend remains authoritative for all validation."""
    def __init__(self, parent: QWidget, submit: Callable, stream: dict | None = None, *, inspector: Callable | None = None,
                 requester: Callable | None = None) -> None:
        super().__init__(parent)
        self.requester = requester
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowModality(Qt.WindowModal)
        self.setObjectName("streamDialog")
        self.stream = stream
        self.submit = submit
        self.busy = False
        self.inspector = inspector
        self.preview_generation = 0
        self.preview_timer = QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.timeout.connect(self.inspect_local)
        source = stream or {}
        self.setWindowTitle("Chỉnh sửa livestream" if stream else "Thêm livestream")
        self.setFixedSize(780, 690)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QFrame()
        header.setObjectName("dialogHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(24, 18, 24, 16)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(label(self.windowTitle(), "pageTitle"))
        hint = label("Lưu cấu hình không tự phát. Chỉ khi bấm “Lưu & bắt đầu” engine mới tạo phiên.", "muted")
        hint.setStyleSheet("font-size: 13px;")
        titles.addWidget(hint)
        header_layout.addLayout(titles, 1)
        close = button("×", self.reject, name="iconButton")
        close.setToolTip("Đóng")
        header_layout.addWidget(close, 0, Qt.AlignTop)
        outer.addWidget(header)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(24, 18, 24, 14)
        layout.setSpacing(10)

        # 1 · Source
        source_head = QHBoxLayout()
        source_head.addWidget(_section("1 · NGUỒN VIDEO"), 1)
        self.source = Segmented([("Video trên máy", "local"), ("Danh sách phát", "playlist"), ("Google Drive", "drive")],
                                segment_width=128)
        source_head.addWidget(self.source)
        layout.addLayout(source_head)
        picker = QHBoxLayout()
        picker.setSpacing(8)
        self.local = QLineEdit(str(source.get("video") or ""))
        self.local.setCursorPosition(0)
        self.local.setPlaceholderText("Chọn video H.264 tương thích")
        self.drive = QLineEdit()
        self.drive.setPlaceholderText("https://drive.google.com/file/d/…/view")
        self.choose = button("Chọn file…", self.choose_file)
        # Playlist: 2+ local videos played one after another (summary here, editing in PlaylistDialog).
        self.playlist_items: list[str] = [str(item) for item in (source.get("playlist") or [])]
        self.playlist_order = str(source.get("playlistOrder") or "sequential")
        self.playlist_info: dict[str, dict] = {}
        self.playlist_summary = QLineEdit()
        self.playlist_summary.setReadOnly(True)
        self.playlist_summary.setObjectName("playlistSummary")
        self.edit_playlist_button = button("Sửa danh sách…", self.edit_playlist)
        picker.addWidget(self.local, 1)
        picker.addWidget(self.drive, 1)
        picker.addWidget(self.playlist_summary, 1)
        picker.addWidget(self.choose)
        picker.addWidget(self.edit_playlist_button)
        layout.addLayout(picker)
        strip = QFrame()
        strip.setObjectName("panel")
        strip.setFixedHeight(44)
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(12, 0, 12, 0)
        strip_layout.setSpacing(6)
        self.media_state = label("", "muted")
        strip_layout.addWidget(self.media_state)
        self.media_chips = [Pill("", "live") for _ in range(5)]
        for chip in self.media_chips:
            chip.hide()
            strip_layout.addWidget(chip)
        strip_layout.addSpacing(6)
        self.source_duration = ElidedLabel("Chọn video để engine kiểm tra định dạng và thời lượng.", "muted")
        self.source_duration.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        strip_layout.addWidget(self.source_duration, 1)
        layout.addWidget(strip)
        layout.addSpacing(8)

        # 2 · Destination
        layout.addWidget(_section("2 · ĐÍCH PHÁT"))
        destination = QHBoxLayout()
        destination.setSpacing(24)
        self.name = QLineEdit(str(source.get("name") or ""))
        self.name.setCursorPosition(0)  # long names show their beginning, not their tail
        self.name.setMaxLength(200)
        self.name.setPlaceholderText("Tên livestream")
        # The engine never returns a saved key; editing keeps it unless replaced.
        self.keeps_saved_key = bool(stream and stream.get("streamKeyConfigured"))
        self.key = QLineEdit(str(source.get("streamKey") or ""))
        self.key.setEchoMode(QLineEdit.Password)
        key_hint = str(source.get("streamKeyHint") or "")
        self.key.setPlaceholderText(
            (f"Để trống để giữ khóa hiện tại (…{key_hint})" if key_hint else "Để trống để giữ khóa hiện tại")
            if self.keeps_saved_key else "Dán khóa luồng từ YouTube Studio")
        destination.addWidget(_field("Tên livestream", self.name), 1)
        destination.addWidget(_field("Khóa luồng YouTube", self.key), 1)
        layout.addLayout(destination)
        self.backup_ingest = QCheckBox("Tự chuyển sang server dự phòng của YouTube khi server chính không kết nối được")
        # On by default for new streams: it costs no bandwidth and only acts when the primary is unreachable.
        self.backup_ingest.setChecked(bool(source.get("backupIngest")) if stream else True)
        self.backup_ingest.setToolTip("Chỉ chuyển khi server chính không kết nối được 2 lần liên tiếp; "
                                      "mất kết nối giữa chừng vẫn thử lại server chính như bình thường.")
        self.backup_ingest.setStyleSheet("font-weight: 400;")
        layout.addWidget(self.backup_ingest)
        layout.addSpacing(8)

        # 3 · Playback
        layout.addWidget(_section("3 · CÁCH PHÁT"))
        self.playback = ChoiceCards([("Lặp theo thời lượng", "Dừng khi đủ thời lượng", "repeat_duration"),
                                     ("Liên tục 24/7", "Chạy tới khi bấm Dừng", "repeat_forever"),
                                     ("Phát một lượt", "Hết video thì dừng", "once")])
        mode = source.get("playbackMode") or ("repeat_forever" if source.get("run247") else "repeat_duration")
        self.playback.setCurrentIndex(max(0, self.playback.findData(mode)))
        if len(self.playlist_items) >= 2:
            self.source.setCurrentIndex(self.source.findData("playlist"))
        layout.addWidget(self.playback)
        timing = QHBoxLayout()
        timing.setSpacing(24)
        clock, milliseconds = split_duration(str(source.get("duration") or "01:00:00.000"))
        self.duration = QLineEdit(f"{clock}.{milliseconds}")
        self.duration.setMaxLength(12)
        self.duration.setPlaceholderText("HH:MM:SS.mmm")
        self.recovery = QSpinBox()
        self.recovery.setRange(1, 1440)
        self.recovery.setSuffix(" phút dự phòng")
        self.recovery.setValue(int(source.get("recoveryTimeoutSeconds") or 1800) // 60)
        self.limit_stack = QStackedWidget()
        self.limit_stack.addWidget(_field("Thời lượng (HH:MM:SS.mmm)", self.duration))
        self.limit_stack.addWidget(_field("Giới hạn phục hồi khi phát một lượt", self.recovery))
        self.limit_stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        timing.addWidget(self.limit_stack, 1)
        start = QHBoxLayout()
        start.setSpacing(8)
        self.schedule = ScheduleToggle()
        self.schedule.setChecked(bool(source.get("schedule")))
        self.start_at = QDateTimeEdit()
        self.start_at.setDisplayFormat("dd-MM-yyyy HH:mm:ss")
        self.start_at.setCalendarPopup(True)
        date = QDateTime.fromString(str(source.get("startAt") or ""), "dd-MM-yyyy HH:mm:ss")
        self.start_at.setDateTime(date if date.isValid() else QDateTime.currentDateTime().addSecs(300))
        start.addWidget(self.schedule)
        start.addWidget(self.start_at, 1)
        start_holder = QWidget()
        start_layout = QVBoxLayout(start_holder)
        start_layout.setContentsMargins(0, 0, 0, 0)
        start_layout.setSpacing(6)
        start_layout.addWidget(label("Bắt đầu", "fieldLabel"))
        start_layout.addLayout(start)
        timing.addWidget(start_holder, 1)
        layout.addLayout(timing)
        self.summary = label("", "notice")
        layout.addWidget(self.summary)
        layout.addStretch(1)
        self.error = label("", "error", wrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        outer.addWidget(body, 1)

        footer = QFrame()
        footer.setObjectName("dialogFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(24, 12, 24, 12)
        footer_layout.setSpacing(8)
        self.progress = label("Copy video, chỉ chuẩn hóa audio AAC · không sửa file gốc", "muted")
        footer_layout.addWidget(self.progress, 1)
        self.cancel = button("Hủy", self.reject)
        self.save = button("Lưu cấu hình", lambda: self.save_input(False))
        self.save_activate = button("Lưu && kích hoạt lịch", lambda: self.save_input(True), "primary")
        for widget in (self.cancel, self.save, self.save_activate):
            footer_layout.addWidget(widget)
        outer.addWidget(footer)

        self.source.currentIndexChanged.connect(self.sync_fields)
        self.schedule.toggled.connect(self.sync_fields)
        self.playback.currentIndexChanged.connect(self.sync_fields)
        self.local.textChanged.connect(self.queue_inspection)
        self.duration.textChanged.connect(self.update_summary)
        self.start_at.dateTimeChanged.connect(self.update_summary)
        self.sync_fields()
        if self.local.text().strip():
            self.queue_inspection()

    # ------------------------------------------------------------ behaviour
    def sync_fields(self, *_args) -> None:
        kind = self.source.currentData()
        drive, listed = kind == "drive", kind == "playlist"
        self.local.setVisible(kind == "local")
        self.drive.setVisible(drive)
        self.playlist_summary.setVisible(listed)
        self.edit_playlist_button.setVisible(listed)
        self.edit_playlist_button.setEnabled(listed and not self.busy)
        self.choose.setVisible(kind == "local")
        self.choose.setEnabled(kind == "local" and not self.busy)
        self.start_at.setEnabled(self.schedule.isChecked() and not self.busy)
        timed = self.playback.currentData() == "repeat_duration"
        once = self.playback.currentData() == "once"
        self.duration.setEnabled(timed and not self.busy)
        self.recovery.setEnabled(once and not self.busy)
        self.limit_stack.setCurrentIndex(1 if once else 0)
        self.limit_stack.setVisible(not self.playback.currentData() == "repeat_forever")
        self.save_activate.setVisible(once)
        self.save_activate.setText("Lưu && kích hoạt lịch" if self.schedule.isChecked() else "Lưu && bắt đầu")
        self.save.setProperty("role", "" if once else "primary")
        self.save.style().unpolish(self.save)
        self.save.style().polish(self.save)
        if drive:
            self.show_media(None, "Định dạng và thời lượng được kiểm tra sau khi tải xong."
                            + (" Lịch đã kích hoạt sẽ phát muộn nếu video chưa sẵn sàng." if once else ""))
        elif listed:
            self.render_playlist_summary()
        else:
            self.queue_inspection()
        self.update_summary()

    def update_summary(self, *_args) -> None:
        mode = self.playback.currentData()
        start = self.start_at.dateTime().toPython() if self.schedule.isChecked() else None
        begin = f"Bắt đầu {start.strftime('%d/%m %H:%M:%S')}" if start else "Bắt đầu khi bấm Bắt đầu trên bảng"
        if mode == "repeat_forever":
            text = f"{begin} · chạy liên tục tới khi bấm Dừng"
        elif mode == "once":
            what = "danh sách" if self.source.currentData() == "playlist" else "video"
            text = f"{begin} · dừng khi phát hết {what}, phục hồi tối đa {self.recovery.value()} phút"
        else:
            match = DURATION_INPUT.fullmatch(self.duration.text())
            if not match:
                text = "Thời lượng phải theo HH:MM:SS hoặc HH:MM:SS.mmm"
            else:
                hours, minutes, seconds = (int(part) for part in match.group(1).split(":"))
                length = timedelta(hours=hours, minutes=minutes, seconds=seconds, milliseconds=int((match.group(2) or "0").ljust(3, "0")))
                ending = f"kết thúc dự kiến <b>{(start + length).strftime('%d/%m %H:%M:%S')}</b>" if start else f"phát đủ <b>{match.group(1)}</b>"
                text = f"{begin} · {ending} · rớt mạng/mất điện thì phát bù cho đủ (tối đa {self.recovery.value()} phút)"
        self.summary.setText(text)

    def queue_inspection(self, *_args) -> None:
        self.preview_generation += 1
        self.preview_timer.stop()
        if self.busy or self.source.currentData() != "local":
            return
        if self.local.text().strip():
            self.show_media(None, "Đang kiểm tra video…")
            if self.inspector:
                self.preview_timer.start(350)
        else:
            self.show_media(None, "Chọn video để engine kiểm tra định dạng và thời lượng.")

    def inspect_local(self) -> None:
        if self.inspector and not self.busy:
            self.inspector(self, self.local.text().strip(), self.preview_generation)

    def show_media(self, chips: list[str] | None, text: str, *, ok: bool = False, error: bool = False) -> None:
        self.media_state.setText("✓ Đủ điều kiện phát" if ok else ("✕ Không phát được" if error else ""))
        self.media_state.setStyleSheet("font-weight: 600; color: %s;" % ("#0E7A4F" if ok else "#B42318"))
        self.media_state.setVisible(ok or error)
        for index, chip in enumerate(self.media_chips):
            if chips and index < len(chips):
                chip.set(chips[index], "live")
                chip.show()
            else:
                chip.hide()
        self.source_duration.setText(text)

    def apply_inspection(self, generation: int, result=None, error=None) -> None:
        if generation != self.preview_generation or self.busy or self.source.currentData() != "local":
            return
        if error:
            message = str(error)
            self.show_media(None, message, error=True)
            return
        total = int(result.get("durationMs") or 0)
        hours, rest = divmod(total, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, ms = divmod(rest, 1000)
        media = result.get("media") or {}
        chips = []
        if media:
            codec = str(media.get("videoCodec") or "").upper().replace("H264", "H.264")
            chips = [codec, f"{media.get('width')}×{media.get('height')}", f"{round(media.get('frameRate') or 0)} fps",
                     str(media.get("pixelFormat") or ""), f"{str(media.get('audioCodec') or '').upper()} {int(media.get('sampleRate') or 0) // 1000} kHz"]
        bitrate = f" · {(media.get('bitrateKbps') or 0) / 1000:.1f} Mbps".replace(".", ",") if media.get("bitrateKbps") else ""
        prefix = "" if chips else "Thời lượng nguồn: "
        self.show_media(chips, f"{prefix}{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}{bitrate}", ok=True)

    def choose_file(self) -> None:
        current = Path(self.local.text().strip()) if self.local.text().strip() else None
        start = current.parent if current and current.parent.is_dir() else None
        paths = getattr(self.parent(), "paths", None)
        library = paths.data / "videos" if paths is not None else None
        picker = VideoPicker(self, start or library, library)
        if picker.exec_() == QDialog.Accepted and picker.selected:
            self.local.setText(picker.selected)
            self.local.setCursorPosition(0)

    def render_playlist_summary(self) -> None:
        count = len(self.playlist_items)
        order = "ngẫu nhiên" if self.playlist_order == "shuffle" else "theo thứ tự"
        self.edit_playlist_button.setText("Sửa danh sách…" if count else "Tạo danh sách…")
        if count == 0:
            self.playlist_summary.setText("Chưa có video — thêm video trên máy hoặc dán link Google Drive")
            self.show_media(None, "Cần ít nhất 2 video; mỗi video được tải và kiểm tra ngay khi thêm.")
            return
        names = ", ".join(Path(item).name for item in self.playlist_items[:3]) + ("…" if count > 3 else "")
        self.playlist_summary.setText(f"{count} video · {names}")
        self.playlist_summary.setCursorPosition(0)
        self.playlist_summary.setToolTip("\n".join(self.playlist_items))
        known = [self.playlist_info[item] for item in self.playlist_items if item in self.playlist_info]
        failed = [info for info in known if info.get("error")]
        total_ms = sum(int(info.get("durationMs") or 0) for info in known if not info.get("error"))
        chips = [f"{count} video", "Ngẫu nhiên" if self.playlist_order == "shuffle" else "Theo thứ tự"]
        if failed:
            self.show_media(None, f"{len(failed)} video không phát được — mở Sửa danh sách để xem.", error=True)
        elif count < 2:
            self.show_media(chips, "Thêm ít nhất một video nữa.")
        elif len(known) == count:
            self.show_media(chips, f"Tổng {format_clock(total_ms)} · phát {order}", ok=True)
        else:
            self.show_media(chips, f"Phát {order} · thời lượng được kiểm tra khi lưu")
        self.update_summary()

    def edit_playlist(self) -> None:
        paths = getattr(self.parent(), "paths", None)
        library = paths.data / "videos" if paths is not None else None
        editor = PlaylistDialog(self, self.playlist_items, self.playlist_order, self.playlist_info, library,
                                inspector=self.inspector, requester=self.requester)
        registry = getattr(self.parent(), "dialogs", None)
        if registry is not None:
            registry.add(editor)
        try:
            if editor.exec_() == QDialog.Accepted:
                self.playlist_items = editor.items()
                self.playlist_order = editor.order.currentData()
                self.playlist_info.update(editor.info)
        finally:
            if registry is not None:
                registry.discard(editor)
        self.render_playlist_summary()

    def save_input(self, activate: bool = False) -> None:
        if self.busy:
            return
        drive = self.source.currentData() == "drive"
        listed = self.source.currentData() == "playlist"
        date = self.start_at.dateTime().toString("dd-MM-yyyy HH:mm:ss")
        match = DURATION_INPUT.fullmatch(self.duration.text())
        clock, milliseconds = (match.group(1), match.group(2) or "0") if match else (self.duration.text().strip(), "0")
        values = {"name": self.name.text(), "video": self.local.text(), "streamKey": self.key.text(),
                  "schedule": self.schedule.isChecked(), "date": date[:10], "time": date[11:],
                  "playbackMode": self.playback.currentData(), "duration": clock, "durationMs": milliseconds.ljust(3, "0"),
                  "recoveryTimeoutSeconds": self.recovery.value() * 60,
                  "backupIngest": self.backup_ingest.isChecked(),
                  "usePlaylist": listed, "playlist": list(self.playlist_items), "playlistOrder": self.playlist_order,
                  "bitrate": str((self.stream or {}).get("bitrate") or "20M")}
        try:
            payload = build_stream_input(values, require_local_file=not drive, keep_existing_key=self.keeps_saved_key)
            if drive and not self.drive.text().strip():
                raise ValueError("Vui lòng nhập link chia sẻ file Google Drive.")
        except ValueError as exc:
            self.show_failure(exc)
            return
        self.set_busy(True)
        self.submit(self, payload, self.drive.text().strip() if drive else None, activate)

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.preview_timer.stop()
        for widget in (self.name, self.key, self.backup_ingest, self.source, self.local, self.drive, self.schedule, self.playback, self.save,
                       self.save_activate, self.cancel, self.edit_playlist_button):
            widget.setEnabled(not busy)
        self.error.hide()
        self.progress.setText("Đang kiểm tra và lưu…" if busy else "Copy video, chỉ chuẩn hóa audio AAC · không sửa file gốc")
        self.sync_fields()

    def show_failure(self, reason: object) -> None:
        self.set_busy(False)
        self.error.setText(str(reason))
        self.error.show()

    def reject(self) -> None:
        if not self.busy:
            self.key.clear()
            super().reject()

    def closeEvent(self, event) -> None:
        if self.busy:
            event.ignore()
        else:
            self.key.clear()
            super().closeEvent(event)


class CalibrationDialog(QDialog):
    def __init__(self, parent: QWidget, stream: dict, status: dict, submit: Callable) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowModality(Qt.WindowModal)
        self.setObjectName("streamDialog")
        self.setWindowTitle("Hiệu chỉnh thời lượng")
        self.setFixedWidth(460)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label("Hiệu chỉnh thời lượng", "pageTitle"))
        layout.addWidget(label(str(stream.get("name") or ""), "cardTitle"))
        facts = QGridLayout()
        facts.setVerticalSpacing(6)
        for row, (name, value) in enumerate((("Bù hiện tại", f"{int(status.get('compensationMs') or 0):+d} ms"),
                                             ("Số mẫu đã học", str(status.get("sampleCount", 0))),
                                             ("Độ tin cậy", {"stable": "Ổn định", "learning": "Đang học"}.get(status.get("confidence"), "Chưa có")))):
            facts.addWidget(label(name, "muted"), row, 0)
            value_label = label(value)
            value_label.setAlignment(Qt.AlignRight)
            facts.addWidget(value_label, row, 1)
        layout.addLayout(facts)
        self.actual = QLineEdit(str(stream.get("duration") or "01:00:00.000"))
        layout.addWidget(_field("Thời lượng thực tế YouTube ghi nhận (HH:MM:SS.mmm)", self.actual))
        layout.addWidget(label("Mở video đã lưu trên YouTube Studio, lấy đúng thời lượng hiển thị.", "muted", wrap=True))
        self.error = label("", "error", wrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(button("Hủy", self.reject))
        self.save = button("Lưu hiệu chỉnh", lambda: submit(self, self.actual.text().strip()), "primary")
        actions.addWidget(self.save)
        layout.addLayout(actions)

    def show_failure(self, reason: object) -> None:
        self.save.setEnabled(True)
        self.error.setText(str(reason))
        self.error.show()


VIDEO_PATTERNS = ["*.mp4", "*.mov", "*.m4v", "*.mkv", "*.ts"]


class VideoPicker(QDialog):
    """In-app video file browser.

    QFileDialog (native or Qt) always records the last folder in HKCU\\Software\\QtProject, and the
    Windows dialog adds its own recent-folder history; this browser reads the file system only and
    stores nothing outside the application.
    """
    def __init__(self, parent: QWidget, start: Path | None, library: Path | None, *, multi: bool = False) -> None:
        super().__init__(parent)
        self.multi = multi
        self.selected_paths: list[str] = []
        self.setObjectName("streamDialog")
        self.setWindowTitle("Chọn video")
        self.setWindowModality(Qt.WindowModal)
        self.setFixedSize(860, 540)
        self.selected = ""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(12)
        head = QHBoxLayout()
        head.addWidget(label("Chọn video", "cardTitle"), 1)
        head.addWidget(label("H.264 + AAC · " + " ".join(pattern[1:] for pattern in VIDEO_PATTERNS), "muted"))
        outer.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.up_button = button("Lên", self.go_up)
        bar.addWidget(self.up_button)
        self.location = QLineEdit()
        self.location.setPlaceholderText("Dán đường dẫn thư mục hoặc file rồi Enter")
        self.location.returnPressed.connect(self.go_to_typed)
        bar.addWidget(self.location, 1)
        outer.addLayout(bar)

        content = QHBoxLayout()
        content.setSpacing(12)
        self.places = QListWidget()
        self.places.setFixedWidth(190)
        self.places.itemClicked.connect(lambda item: self.open_folder(item.data(Qt.UserRole)))
        places: list[tuple[str, str]] = []
        if library is not None:
            library.mkdir(parents=True, exist_ok=True)
            places.append(("Kho video", str(library)))
        for title, location in (("Desktop", QStandardPaths.DesktopLocation), ("Tải xuống", QStandardPaths.DownloadLocation),
                                ("Video", QStandardPaths.MoviesLocation)):
            folder = QStandardPaths.writableLocation(location)
            if folder and Path(folder).is_dir():
                places.append((title, folder))
        for drive in QDir.drives():
            places.append((f"Ổ {drive.absolutePath().rstrip('/')}", drive.absolutePath()))
        for title, folder in places:
            item = QListWidgetItem(title)
            item.setData(Qt.UserRole, folder)
            item.setToolTip(folder)
            self.places.addItem(item)
        content.addWidget(self.places)

        self.model = QFileSystemModel(self)
        self.model.setFilter(QDir.AllDirs | QDir.Files | QDir.NoDotAndDotDot)
        self.model.setNameFilters(VIDEO_PATTERNS)
        self.model.setNameFilterDisables(False)
        self.model.setReadOnly(True)
        self.model.setRootPath("")
        self.view = QTreeView()
        self.view.setModel(self.model)
        self.view.setRootIsDecorated(False)
        self.view.setItemsExpandable(False)
        self.view.setSortingEnabled(True)
        self.view.sortByColumn(0, Qt.AscendingOrder)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection if multi else QAbstractItemView.SingleSelection)
        self.view.setColumnHidden(2, True)
        self.view.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.view.header().setStretchLastSection(False)
        self.view.doubleClicked.connect(self.activate)
        self.view.selectionModel().currentChanged.connect(self.current_changed)
        self.view.selectionModel().selectionChanged.connect(self.selection_changed)
        content.addWidget(self.view, 1)
        outer.addLayout(content, 1)

        footer = QHBoxLayout()
        self.chosen = ElidedLabel("Chưa chọn file", "muted", Qt.ElideMiddle)
        footer.addWidget(self.chosen, 1)
        footer.addWidget(button("Hủy", self.reject))
        self.accept_button = button("Chọn video", self.accept_selected, "primary")
        self.accept_button.setEnabled(False)
        footer.addWidget(self.accept_button)
        outer.addLayout(footer)
        self.open_folder(str(start) if start and Path(start).is_dir() else (places[0][1] if places else QDir.homePath()))

    def open_folder(self, folder: str) -> None:
        if not folder or not Path(folder).is_dir():
            return
        self.view.setRootIndex(self.model.index(folder))
        self.location.setText(str(Path(folder)))
        self.up_button.setEnabled(Path(folder).parent != Path(folder))
        self.set_selected("")

    def go_up(self) -> None:
        folder = Path(self.location.text())
        if folder.parent != folder:
            self.open_folder(str(folder.parent))

    def go_to_typed(self) -> None:
        target = Path(self.location.text().strip().strip('"'))
        if target.is_dir():
            self.open_folder(str(target))
        elif target.is_file():
            self.open_folder(str(target.parent))
            self.set_selected(str(target))

    def current_changed(self, index: QModelIndex, _previous: QModelIndex) -> None:
        if not self.multi:
            self.set_selected("" if not index.isValid() or self.model.isDir(index) else self.model.filePath(index))

    def selection_changed(self, *_args) -> None:
        if not self.multi:
            return
        rows = self.view.selectionModel().selectedRows(0)
        files = sorted((self.model.filePath(index) for index in rows if not self.model.isDir(index)), key=str.casefold)
        self.selected_paths = [str(Path(path)) for path in files]
        self.selected = self.selected_paths[0] if self.selected_paths else ""
        self.chosen.setText(f"Đã chọn {len(files)} video" if files else "Chưa chọn file (giữ Ctrl hoặc Shift để chọn nhiều)")
        self.accept_button.setText(f"Thêm {len(files)} video" if files else "Thêm video")
        self.accept_button.setEnabled(bool(files))

    def set_selected(self, path: str) -> None:
        self.selected = str(Path(path)) if path else ""
        if self.multi:
            self.selected_paths = [self.selected] if self.selected else []
        self.chosen.setText(self.selected or "Chưa chọn file")
        self.accept_button.setEnabled(bool(self.selected))

    def activate(self, index: QModelIndex) -> None:
        if self.model.isDir(index):
            self.open_folder(self.model.filePath(index))
        else:
            self.set_selected(self.model.filePath(index))
            self.accept_selected()

    def accept_selected(self) -> None:
        if self.multi and self.selected_paths and all(Path(item).is_file() for item in self.selected_paths):
            self.accept()
        elif self.selected and Path(self.selected).is_file():
            self.selected_paths = [self.selected]
            self.accept()


class LinkBox(QPlainTextEdit):
    """Multi-line box for Google Drive links; a paste is acted on at once (no extra button press)."""
    pasted = Signal()

    def insertFromMimeData(self, source) -> None:  # noqa: N802 - Qt naming
        super().insertFromMimeData(source)
        QTimer.singleShot(0, self.pasted.emit)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # Enter submits like a paste; Shift+Enter still starts a new line for typing several links.
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
            self.pasted.emit()
            return
        super().keyPressEvent(event)


DRIVE_ACTIVE = {"sending", "checking", "queued", "downloading", "verifying", "retrying"}
# Short headline per failure; the full reason is shown under the list for the selected row.
ERROR_TITLES = {
    "DRIVE_ACCESS_DENIED": "Link chưa chia sẻ công khai", "DRIVE_URL_INVALID": "Link không hợp lệ",
    "DRIVE_FILE_ID_INVALID": "Link không hợp lệ", "DRIVE_FOLDER_UNSUPPORTED": "Đây là link thư mục",
    "DRIVE_FILE_NOT_VIDEO": "Không phải file video", "DRIVE_FILENAME_MISSING": "Drive không trả về file",
    "DRIVE_FILENAME_INVALID": "Tên file không hợp lệ", "DISK_SPACE_LOW": "Ổ đĩa không đủ chỗ",
    "DRIVE_TIMEOUT": "Lỗi mạng", "DRIVE_NETWORK_ERROR": "Lỗi mạng", "DRIVE_HTTP_ERROR": "Drive từ chối tải",
    "DOWNLOAD_INCOMPLETE": "Tải không trọn vẹn", "DOWNLOAD_EMPTY": "File rỗng",
    "ENGINE_OFFLINE": "Engine chưa kết nối", "ENGINE_RESTARTED": "Lượt tải bị dừng",
}


def error_title(code: str) -> str:
    if code in ERROR_TITLES:
        return ERROR_TITLES[code]
    if code.startswith(("VIDEO_", "AUDIO_", "MEDIA_", "ONCE_")):
        return "Định dạng không phát được"
    return "Không dùng được"
LINK_TOKEN = re.compile(r"(?:https?://|(?:www\.)?drive\.google\.com/)\S+", re.IGNORECASE)


def format_size(value: int) -> str:
    size = float(max(0, int(value or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return (f"{size:.0f} {unit}" if unit in {"B", "KB"} else f"{size:.1f} {unit}").replace(".", ",")
        size /= 1024
    return f"{size:.1f} TB"


class PlaylistDialog(QDialog):
    """Build a playlist from videos on this machine and Google Drive links.

    Drive links start downloading the moment they are pasted; the engine checks the link, then the
    first megabytes, then the whole file, so a problem shows here while the list is being edited.
    "Xong" is enabled only when every row is a checked local file.
    """
    def __init__(self, parent: QWidget, items: list[str], order: str, info: dict[str, dict], library: Path | None,
                 *, inspector: Callable | None = None, requester: Callable | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("streamDialog")
        self.setWindowTitle("Danh sách phát")
        self.setWindowModality(Qt.WindowModal)
        self.setFixedSize(940, 660)
        self.library = library
        self.inspector = inspector
        self.requester = requester
        self.info: dict[str, dict] = dict(info)
        self.pending: dict[int, str] = {}
        self.inspecting: str | None = None
        self.generation = 0
        self.rows: list[dict] = []
        self.fetch: dict[str, dict] = {}       # engine fetch id -> latest item view
        self.batches = 0
        self.ended = False  # set once the editor closed; late engine replies must not touch it
        self.finished.connect(lambda _result: setattr(self, "ended", True))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 16)
        outer.setSpacing(12)
        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(label("Danh sách phát", "pageTitle"))
        titles.addWidget(label("Các video phát nối nhau trên cùng một khóa luồng. Mỗi video được kiểm tra ngay khi thêm "
                               "(H.264 + AAC, phát copy không mã hóa lại).", "muted", wrap=True))
        head.addLayout(titles, 1)
        close = button("×", self.reject, name="iconButton")
        close.setToolTip("Đóng")
        head.addWidget(close, 0, Qt.AlignTop)
        outer.addLayout(head)

        # Two ways to add, side by side.
        sources = QHBoxLayout()
        sources.setSpacing(12)
        local_card = QFrame()
        local_card.setObjectName("panel")
        local_layout = QVBoxLayout(local_card)
        local_layout.setContentsMargins(14, 12, 14, 12)
        local_layout.setSpacing(6)
        local_layout.addWidget(label("VIDEO TRÊN MÁY", "sectionLabel"))
        local_layout.addWidget(label("Chọn một hoặc nhiều file có sẵn trên máy này.", "muted", wrap=True))
        local_layout.addStretch(1)
        self.add_local_button = button("Chọn video…", self.add_videos, "primary")
        local_layout.addWidget(self.add_local_button, 0, Qt.AlignLeft)
        sources.addWidget(local_card, 2)
        drive_card = QFrame()
        drive_card.setObjectName("panel")
        drive_layout = QVBoxLayout(drive_card)
        drive_layout.setContentsMargins(14, 12, 14, 12)
        drive_layout.setSpacing(6)
        drive_head = QHBoxLayout()
        drive_head.addWidget(label("LINK GOOGLE DRIVE", "sectionLabel"), 1)
        drive_head.addWidget(label("Dán là tải ngay · mỗi dòng một link", "muted"))
        drive_layout.addLayout(drive_head)
        links_row = QHBoxLayout()
        links_row.setSpacing(8)
        self.links = LinkBox()
        self.links.setObjectName("linkBox")
        self.links.setPlaceholderText("https://drive.google.com/file/d/…/view\nhttps://drive.google.com/file/d/…/view")
        self.links.setFixedHeight(62)
        self.links.pasted.connect(self.submit_links)
        self.links.textChanged.connect(self.update_buttons)
        links_row.addWidget(self.links, 1)
        self.add_links_button = button("Tải về", self.submit_links)
        links_row.addWidget(self.add_links_button, 0, Qt.AlignBottom)
        drive_layout.addLayout(links_row)
        self.link_note = label("", "muted")
        self.link_note.hide()
        drive_layout.addWidget(self.link_note)
        sources.addWidget(drive_card, 3)
        outer.addLayout(sources)

        # The list.
        self.table = QTableView()
        self.table.setObjectName("playlistTable")
        self.model = RowsModel(["#", "Video", "Thời lượng", "Trạng thái"], self.table)
        self.table.setModel(self.model)
        self.table.setItemDelegate(RowDelegate(self.table))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.verticalHeader().setDefaultSectionSize(52)
        header = self.table.horizontalHeader()
        header.setFixedHeight(36)
        header.setHighlightSections(False)
        header.setSectionsClickable(False)
        header.setSectionResizeMode(QHeaderView.Fixed)
        for column, width in enumerate((40, 380, 96, 374)):
            self.table.setColumnWidth(column, width)
        header.setStretchLastSection(True)
        self.table.selectionModel().currentRowChanged.connect(lambda *_args: self.update_buttons())
        self.table.selectionModel().currentRowChanged.connect(lambda *_args: self.show_detail())
        self.empty = label("Chưa có video nào. Chọn video trên máy hoặc dán link Google Drive ở trên.", "muted")
        self.empty.setAlignment(Qt.AlignCenter)
        stack = QStackedWidget()
        stack.addWidget(self.table)
        stack.addWidget(self.empty)
        self.table_stack = stack
        outer.addWidget(stack, 1)
        self.detail = label("", "error", wrap=True)
        self.detail.hide()
        outer.addWidget(self.detail)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        self.up_button = button("Lên", lambda: self.move(-1))
        self.down_button = button("Xuống", lambda: self.move(1))
        self.retry_button = button("Thử lại", self.retry_selected)
        self.remove_button = button("Xóa khỏi danh sách", self.remove_selected, "danger")
        self.clear_failed_button = button("Xóa các video lỗi", self.remove_failed)
        for widget in (self.up_button, self.down_button, self.retry_button, self.remove_button, self.clear_failed_button):
            tools.addWidget(widget)
        tools.addStretch(1)
        tools.addWidget(label("Thứ tự phát", "fieldLabel"))
        self.order = Segmented([("Theo thứ tự", "sequential"), ("Ngẫu nhiên", "shuffle")], segment_width=110)
        self.order.setCurrentIndex(max(0, self.order.findData(order)))
        tools.addWidget(self.order)
        outer.addLayout(tools)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.state = Pill("", "neutral")
        footer.addWidget(self.state)
        self.total = ElidedLabel("", "muted")
        footer.addWidget(self.total, 1)
        footer.addWidget(button("Hủy", self.reject))
        self.done_button = button("Xong", self.accept, "primary")
        footer.addWidget(self.done_button)
        outer.addLayout(footer)
        for item in items:
            self.rows.append({"key": uuid.uuid4().hex, "kind": "local", "path": str(item)})
        self.refresh()
        self.inspect_next()

    # ------------------------------------------------------------ data
    def items(self) -> list[str]:
        return [self.row_path(row) for row in self.rows]

    def row_path(self, row: dict) -> str:
        if row["kind"] == "local":
            return row["path"]
        return str(self.fetch.get(row.get("fetch_id") or "", {}).get("path") or "")

    def row_state(self, row: dict) -> tuple[str, dict]:
        """('ready'|'error'|'busy', details) for any row."""
        if row["kind"] == "local":
            info = self.info.get(row["path"])
            if info is None:
                return "busy", {}
            return ("error", info) if info.get("error") else ("ready", info)
        if row.get("error"):
            return "error", {"error": row["error"], "code": row.get("code", "")}
        item = self.fetch.get(row.get("fetch_id") or "")
        if item is None:
            return "busy", {"status": "sending"}
        if item.get("status") == "ready":
            return "ready", item
        if item.get("status") == "error":
            return "error", {"error": item.get("message") or "Không tải được video.", "code": item.get("code") or ""}
        return "busy", item

    def selected_row(self) -> int:
        index = self.table.currentIndex()
        return index.row() if index.isValid() else -1

    def select_row(self, row: int) -> None:
        if 0 <= row < len(self.rows):
            self.table.selectRow(row)
            self.table.setCurrentIndex(self.model.index(row, 0))

    # ------------------------------------------------------------ add
    def add_videos(self) -> None:
        current = [row["path"] for row in self.rows if row["kind"] == "local"]
        start = Path(current[-1]).parent if current and Path(current[-1]).parent.is_dir() else self.library
        picker = VideoPicker(self, start, self.library, multi=True)
        if picker.exec_() == QDialog.Accepted:
            room = 200 - len(self.rows)
            for path in picker.selected_paths[:max(0, room)]:
                self.rows.append({"key": uuid.uuid4().hex, "kind": "local", "path": path})
            self.refresh()
            self.select_row(len(self.rows) - 1)
            self.inspect_next()

    def submit_links(self) -> None:
        text = self.links.toPlainText()
        urls = [match.group(0).rstrip(").,;\"'") for match in LINK_TOKEN.finditer(text)]
        urls = [url if url.lower().startswith("http") else "https://" + url for url in urls]
        leftover = [line for line in text.splitlines() if line.strip() and not LINK_TOKEN.search(line)]
        room = 200 - len(self.rows)
        notes = []
        if len(urls) > room:
            notes.append(f"Danh sách tối đa 200 video; đã bỏ {len(urls) - room} link cuối.")
            urls = urls[:max(0, room)]
        if leftover:
            notes.append(f"Bỏ qua {len(leftover)} dòng không phải link.")
        self.link_note.setText(" ".join(notes))
        self.link_note.setVisible(bool(notes))
        self.links.clear()
        if not urls:
            return
        rows = [{"key": uuid.uuid4().hex, "kind": "drive", "url": url, "fetch_id": ""} for url in urls]
        self.rows.extend(rows)
        self.refresh()
        self.select_row(len(self.rows) - 1)
        self.send_fetch(rows)

    def send_fetch(self, rows: list[dict]) -> None:
        for row in rows:
            row["error"] = ""
            row["fetch_id"] = ""
        self.batches += 1
        batch = self.batches

        def done(result) -> None:
            if self.ended:  # closed meanwhile: stop what this request started, touch nothing else
                self.cancel_fetch([str(item.get("id") or "") for item in (result or {}).get("items") or []])
                return
            for row, item in zip(rows, (result or {}).get("items") or []):
                if row in self.rows:
                    row["fetch_id"] = str(item.get("id") or "")
                    self.fetch[row["fetch_id"]] = item
                else:  # removed while the request was in flight
                    self.cancel_fetch([str(item.get("id") or "")])
            self.refresh()

        def failed(reason) -> None:
            if self.ended:
                return
            for row in rows:
                row["error"] = f"Chưa gửi được tới engine: {reason}"
                row["code"] = "ENGINE_OFFLINE"
            self.refresh()

        sent = bool(self.requester) and self.requester(
            "drive-fetch-add", {"urls": [row["url"] for row in rows]}, done, failed, f"drive-fetch:{id(self)}:{batch}")
        if not sent:
            failed("engine chưa kết nối")

    def cancel_fetch(self, ids: list[str]) -> None:
        ids = [value for value in ids if value]
        if ids and self.requester:
            self.requester("drive-fetch-cancel", {"ids": ids}, None, lambda _reason: None,
                           f"drive-cancel:{id(self)}:{uuid.uuid4().hex}")

    def apply_fetch_state(self, items: list[dict]) -> None:
        """Full snapshot from the engine; ids it no longer knows were lost (engine restarted)."""
        if self.ended:
            return
        known = {str(item.get("id")): item for item in items or [] if isinstance(item, dict)}
        for row in self.rows:
            fetch_id = row.get("fetch_id")
            if row["kind"] != "drive" or not fetch_id:
                continue
            if fetch_id in known:
                self.fetch[fetch_id] = known[fetch_id]
            elif self.fetch.get(fetch_id, {}).get("status") != "ready":
                self.fetch.pop(fetch_id, None)
                row["fetch_id"] = ""
                row["error"] = "Engine đã khởi động lại nên lượt tải bị dừng; bấm Thử lại."
                row["code"] = "ENGINE_RESTARTED"
        self.refresh()

    # ------------------------------------------------------------ edit
    def move(self, step: int) -> None:
        row = self.selected_row()
        target = row + step
        if row < 0 or not 0 <= target < len(self.rows):
            return
        self.rows.insert(target, self.rows.pop(row))
        self.refresh()
        self.select_row(target)

    def remove_selected(self) -> None:
        row = self.selected_row()
        if row < 0:
            return
        removed = self.rows.pop(row)
        if removed["kind"] == "drive" and self.row_state(removed)[0] == "busy":
            self.cancel_fetch([removed.get("fetch_id") or ""])
        self.refresh()
        self.select_row(min(row, len(self.rows) - 1))

    def remove_failed(self) -> None:
        self.rows = [row for row in self.rows if self.row_state(row)[0] != "error"]
        self.refresh()

    def retry_selected(self) -> None:
        row = self.selected_row()
        if row < 0:
            return
        entry = self.rows[row]
        if entry["kind"] == "drive" and self.row_state(entry)[0] == "error":
            self.cancel_fetch([entry.get("fetch_id") or ""])
            self.send_fetch([entry])
        elif entry["kind"] == "local":
            self.info.pop(entry["path"], None)
            self.inspect_next()
        self.refresh()

    def update_buttons(self) -> None:
        row, count = self.selected_row(), len(self.rows)
        self.up_button.setEnabled(row > 0)
        self.down_button.setEnabled(0 <= row < count - 1)
        self.remove_button.setEnabled(row >= 0)
        failed = 0 <= row < count and self.row_state(self.rows[row])[0] == "error"
        self.retry_button.setVisible(failed)
        self.clear_failed_button.setVisible(any(self.row_state(entry)[0] == "error" for entry in self.rows))
        self.add_links_button.setEnabled(bool(self.links.toPlainText().strip()))
        self.add_local_button.setEnabled(count < 200)

    # ------------------------------------------------------------ render
    def refresh(self) -> None:
        total_ms, failed, busy, done_bytes, all_bytes = 0, 0, 0, 0, 0
        table_rows = []
        for number, row in enumerate(self.rows, start=1):
            state, details = self.row_state(row)
            if row["kind"] == "local":
                path = Path(row["path"])
                name = path.name
                inside = self.library is not None and str(path.parent).casefold() == str(self.library).casefold()
                origin = "Kho video của ứng dụng" if inside else f"Trên máy · {path.parent}"
                tooltip = str(path)
            else:
                item = self.fetch.get(row.get("fetch_id") or "", {})
                name = item.get("fileName") or "Link Google Drive"
                size = item.get("totalBytes")
                origin = "Google Drive" + (f" · {format_size(size)}" if size else "")
                tooltip = row["url"]
            duration = int(details.get("durationMs") or 0) if state == "ready" else 0
            cells = [str(number), name, format_clock(duration) if duration else "—", ""]
            entry = {"key": row["key"], "cells": cells, "sub": {1: origin}, "tone": {0: "muted", 2: "muted"},
                     "right": (), "strong": False, "tooltips": [str(number), tooltip, cells[2], ""]}
            if state == "ready":
                total_ms += duration
                cells[3] = "✓ Sẵn sàng"
                entry["tone"][3] = "live"
                entry["tone"][2] = ""
                label_text = details.get("label") if row["kind"] == "local" else self.describe(details.get("media") or {})
                entry["sub"][3] = label_text or "H.264 + AAC"
            elif state == "error":
                failed += 1
                cells[3] = "✕ " + error_title(str(details.get("code") or ""))
                entry["tone"][3] = "error"
                entry["sub"][3] = "Chọn dòng để xem lý do · Thử lại hoặc Xóa"
                entry["tooltips"][3] = str(details.get("error") or "")
            else:
                busy += 1
                self.describe_busy(row, details, entry)
                if row["kind"] == "drive" and details.get("totalBytes"):
                    all_bytes += int(details.get("totalBytes") or 0)
                    done_bytes += int(details.get("downloadedBytes") or 0)
            table_rows.append(entry)
        self.model.replace(table_rows)
        self.table_stack.setCurrentIndex(0 if self.rows else 1)
        count = len(self.rows)
        parts = [f"{count} video", f"tổng {format_clock(total_ms)}" + (" (chưa đủ)" if busy or failed else "")]
        if count < 2:
            parts.append("cần ít nhất 2 video")
        self.total.setText(" · ".join(parts) if count else "Cần ít nhất 2 video")
        if failed:
            self.state.set(f"{failed} video lỗi — xóa hoặc thử lại", "error")
        elif busy:
            progress = f" · {int(done_bytes * 100 / all_bytes)}%" if all_bytes else ""
            self.state.set(f"Đang tải/kiểm tra {busy} video{progress}", "info")
        elif count >= 2:
            self.state.set("✓ Sẵn sàng phát", "live")
        else:
            self.state.set("Chưa đủ video", "neutral")
        ready = count >= 2 and not failed and not busy
        self.done_button.setEnabled(ready)
        self.done_button.setToolTip("" if ready else "Cần ít nhất 2 video, tất cả đã tải xong và kiểm tra đạt.")
        self.update_buttons()
        self.show_detail()

    def show_detail(self) -> None:
        """Full reason for the selected row when it failed or is waiting to retry."""
        row = self.selected_row()
        text = ""
        if 0 <= row < len(self.rows):
            entry = self.rows[row]
            state, details = self.row_state(entry)
            name = Path(entry["path"]).name if entry["kind"] == "local" else (
                self.fetch.get(entry.get("fetch_id") or "", {}).get("fileName") or entry.get("url", ""))
            if state == "error":
                text = f"{name}: {details.get('error') or ''}"
            elif details.get("status") == "retrying":
                text = f"{name}: {details.get('message') or ''} Engine tự thử lại."
        self.detail.setText(text)
        self.detail.setVisible(bool(text))

    @staticmethod
    def describe_busy(row: dict, details: dict, entry: dict) -> None:
        status = details.get("status") or ("inspecting" if row["kind"] == "local" else "sending")
        texts = {"sending": "Đang gửi…", "checking": "Đang kiểm tra link…", "queued": "Chờ tải",
                 "verifying": "Đang kiểm tra video…", "inspecting": "Đang kiểm tra video…"}
        entry["tone"][3] = "info"
        if status == "downloading":
            done, total = int(details.get("downloadedBytes") or 0), int(details.get("totalBytes") or 0)
            if total:
                entry["progress"] = {3: (done / total, "info", f"{int(done * 100 / total)}% · {format_size(done)} / {format_size(total)}")}
            else:
                entry["cells"][3] = f"Đang tải {format_size(done)}"
            return
        if status == "retrying":
            entry["cells"][3] = f"Thử lại sau {int(details.get('retryIn') or 0)} s"
            entry["tone"][3] = "warn"
            entry["sub"][3] = str(details.get("message") or "")
            return
        entry["cells"][3] = texts.get(status, "Đang xử lý…")
        if status == "queued":
            entry["sub"][3] = "Link hợp lệ · chờ lượt tải"
        elif status == "verifying":
            entry["sub"][3] = f"Đã tải {format_size(details.get('downloadedBytes') or 0)}"

    # ------------------------------------------------------------ local inspection
    def inspect_next(self) -> None:
        if self.inspecting or not self.inspector:
            return
        path = next((row["path"] for row in self.rows if row["kind"] == "local" and row["path"] not in self.info), None)
        if path is None:
            return
        self.generation += 1
        self.pending[self.generation] = path
        self.inspecting = path
        self.refresh()
        self.inspector(self, path, self.generation)

    def apply_inspection(self, generation: int, result=None, error=None) -> None:
        path = self.pending.pop(generation, None)
        if path is None:
            return
        self.inspecting = None
        self.info[path] = {"error": str(error)} if error else {
            "durationMs": int((result or {}).get("durationMs") or 0), "label": self.describe((result or {}).get("media") or {})}
        self.refresh()
        self.inspect_next()

    @staticmethod
    def describe(media: dict) -> str:
        if not media:
            return "H.264 + AAC"
        return f"{media.get('height', '?')}p{round(media.get('frameRate') or 0)} · {(media.get('bitrateKbps') or 0) / 1000:.1f} Mbps".replace(".", ",")

    # ------------------------------------------------------------ close
    def active_fetch_ids(self) -> list[str]:
        return [row["fetch_id"] for row in self.rows
                if row["kind"] == "drive" and row.get("fetch_id") and self.row_state(row)[0] == "busy"]

    def accept(self) -> None:
        for row in self.rows:
            if row["kind"] == "drive":
                self.info[self.row_path(row)] = {"durationMs": int(self.fetch[row["fetch_id"]].get("durationMs") or 0),
                                                 "label": self.describe(self.fetch[row["fetch_id"]].get("media") or {})}
        # Ready items are only remembered by the engine for reuse; release them.
        self.cancel_fetch([row.get("fetch_id") or "" for row in self.rows if row["kind"] == "drive"])
        super().accept()

    def reject(self) -> None:
        active = self.active_fetch_ids()
        if active and not self.confirm_stop(len(active)):
            return
        self.cancel_fetch(active)
        super().reject()

    def confirm_stop(self, count: int) -> bool:
        return ask(self, "Dừng tải video?",
                   f"Đang tải {count} video từ Google Drive. Đóng danh sách sẽ dừng các lượt tải này "
                   "(video đã tải xong vẫn nằm trong kho video).", yes="Dừng tải", no="Tiếp tục tải")

    def app_closing(self) -> bool:
        widget = self.parent()
        while widget is not None:
            if getattr(widget, "closing", False) is True:
                return True
            widget = widget.parent()
        return False

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self.app_closing():
            # The whole app is closing: never block it with a question. Downloads the engine is
            # running finish into the video library on their own (the engine outlives the UI).
            super().closeEvent(event)
            return
        active = self.active_fetch_ids()
        if active and not self.confirm_stop(len(active)):
            event.ignore()
            return
        self.cancel_fetch(active)
        super().closeEvent(event)


class NetworkSettingsDialog(QDialog):
    """Declared upload capacity and the slow-ingest protection mode (both stored by the engine)."""
    def __init__(self, parent: QWidget, upload_mbps: float | None, speed_guard: str) -> None:
        super().__init__(parent)
        self.setObjectName("streamDialog")
        self.setWindowTitle("Đường truyền")
        self.setWindowModality(Qt.WindowModal)
        self.setFixedSize(640, 470)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 16)
        outer.setSpacing(10)
        outer.addWidget(label("Đường truyền", "pageTitle"))
        outer.addWidget(_section("BĂNG THÔNG UPLOAD CỦA MÁY"))
        self.upload = QDoubleSpinBox()
        self.upload.setRange(0.0, 100000.0)
        self.upload.setDecimals(1)
        self.upload.setSuffix(" Mbps")
        self.upload.setSpecialValueText("Chưa khai báo")
        self.upload.setValue(upload_mbps or 0.0)
        outer.addWidget(_field("Upload ổn định (đo tại speedtest.net, nhập khoảng 80% kết quả; 0 = chưa khai báo)", self.upload))
        outer.addSpacing(6)
        outer.addWidget(_section("BẢO VỆ TỐC ĐỘ PHÁT"))
        self.mode = ChoiceCards([("Tự xử lý", "Chẩn đoán và tự nối lại khi cần", "auto"),
                                 ("Chỉ cảnh báo", "Báo qua Nhật ký và Telegram", "warn"),
                                 ("Tắt", "Không theo dõi tốc độ", "off")])
        self.mode.setCurrentIndex(max(0, self.mode.findData(speed_guard)))
        outer.addWidget(self.mode)
        explain = label("Luôn bật: sau một đợt nghẽn ngắn, live tự bù phần chậm ở tốc độ tối đa 1,1x mà không ngắt người xem. "
                        "Tự xử lý: nếu một live chậm kéo dài do kết nối riêng tới YouTube, app tự nối lại (tối đa 3 lần/giờ, "
                        "mỗi lần cách nhau ít nhất 10 phút, không làm khi sắp hết giờ) rồi chuyển server dự phòng nếu cần. "
                        "Khi cả đường upload của máy quá tải, app chỉ cảnh báo vì nối lại không giúp được.", "muted", wrap=True)
        outer.addWidget(explain)
        outer.addStretch(1)
        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(button("Hủy", self.reject))
        footer.addWidget(button("Lưu", self.accept, "primary"))
        outer.addLayout(footer)

    def upload_value(self) -> float | None:
        return round(self.upload.value(), 1) or None
