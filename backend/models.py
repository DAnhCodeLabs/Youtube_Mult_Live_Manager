from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


PLAYLIST_ORDERS = {"sequential", "shuffle"}
MAX_PLAYLIST_ITEMS = 200
# Below this an attempt is on schedule (progress reports alone jitter by about a second).
AIRTIME_LAG_MIN_US = 2_000_000
# The speed shown while watching: media sent over the last seconds, fresh with every state update.
PACE_WINDOW_SECONDS = 10.0
PACE_MIN_SECONDS = 3.0
PACE_STALL_SECONDS = 2.5  # FFmpeg reports about once a second; silence for longer is a stall


def _string_list(value: Any) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


# Dataclass typed làm nguồn sự thật cho Python service.
@dataclass(slots=True)
class StreamConfig:
    name: str
    video: str
    stream_key: str
    schedule: bool
    start_at: str
    duration: str
    run247: bool
    mode: str
    bitrate: str
    uid: str = ""
    playback_mode: str = ""
    recovery_timeout_seconds: int = 1800
    # Fail over to YouTube's backup ingest when the current ingest cannot be reached at all.
    backup_ingest: bool = False
    # Playlist: two or more local videos played one after another (video == playlist[0]).
    playlist: list[str] = field(default_factory=list)
    playlist_order: str = "sequential"

    def __post_init__(self) -> None:
        if not self.uid:
            self.uid = uuid.uuid4().hex
        if not self.playback_mode:
            self.playback_mode = "repeat_forever" if self.run247 else "repeat_duration"
        if self.playback_mode not in {"repeat_duration", "repeat_forever", "once"}:
            raise ValueError("Invalid playback mode")
        self.run247 = self.playback_mode == "repeat_forever"
        self.playlist = [str(item).strip() for item in (self.playlist or []) if str(item).strip()]
        if len(self.playlist) < 2:
            # One video is an ordinary stream; the playlist envelope is only used for 2+ items.
            self.playlist = []
        else:
            self.video = self.playlist[0]
        if self.playlist_order not in PLAYLIST_ORDERS:
            self.playlist_order = "sequential"
        if self.playback_mode == "once":
            # An older engine cannot safely treat this as a timed looping stream.
            self.duration = "00:00:00"

    @property
    def once(self) -> bool:
        """Single-file single pass (frame cursor/EOF machinery); a playlist pass is `playlist_once`."""
        return self.playback_mode == "once" and not self.playlist

    @property
    def is_playlist(self) -> bool:
        return bool(self.playlist)

    @property
    def playlist_once(self) -> bool:
        return self.playback_mode == "once" and bool(self.playlist)

    @property
    def videos(self) -> list[str]:
        return list(self.playlist) if self.playlist else [self.video]

    @classmethod
    def from_persisted(cls, item: dict[str, Any]) -> "StreamConfig":
        start_at = str(item.get("StartAt") or format_start_at(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)))
        try:
            start_at = format_start_at(parse_start_at(start_at))
        except ValueError:
            pass
        # Contract production là Copy-only; vẫn đọc schema legacy nhưng luôn migration an toàn về
        # Copy, không cần phá streams.json.
        mode = "Copy"
        bitrate = str(item.get("Bitrate") or "20M").strip()
        if not is_valid_bitrate(bitrate):
            bitrate = "20M"
        return cls(
            name=str(item.get("Name") or ""),
            video=str(item.get("Video") or ""),
            stream_key=str(item.get("StreamKey") or ""),
            schedule=item.get("Schedule") is True,
            start_at=start_at,
            duration=str(item.get("Duration") or "00:00:00"),
            run247=item.get("Run247") is True,
            mode=mode,
            bitrate=bitrate,
            uid=str(item.get("Id") or uuid.uuid4().hex),
            playback_mode=str(item.get("PlaybackMode") or ""),
            recovery_timeout_seconds=int(item.get("RecoveryTimeoutSeconds", 1800)),
            backup_ingest=item.get("BackupIngest") is True,
            playlist=_string_list(item.get("Playlist")),
            playlist_order=str(item.get("PlaylistOrder") or "sequential"),
        )

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "StreamConfig":
        return cls(
            name=str(item.get("name") or "").strip(),
            video=str(item.get("video") or "").strip(),
            stream_key=str(item.get("streamKey") or "").strip(),
            schedule=item.get("schedule") is True,
            start_at=str(item.get("startAt") or "").strip(),
            duration=str(item.get("duration") or "").strip(),
            run247=item.get("run247") is True,
            # API cũ có thể còn gửi Encode; backend là nguồn sự thật và luôn
            # khóa Copy để renderer cũ không thể vô tình bật transcode.
            mode="Copy",
            bitrate=str(item.get("bitrate") or "20M").strip(),
            uid=str(item.get("uid") or uuid.uuid4().hex),
            playback_mode=str(item.get("playbackMode") or ""),
            recovery_timeout_seconds=int(item.get("recoveryTimeoutSeconds", 1800)),
            backup_ingest=item.get("backupIngest") is True,
            playlist=_string_list(item.get("playlist")),
            playlist_order=str(item.get("playlistOrder") or "sequential"),
        )

    def to_persisted(self) -> dict[str, Any]:
        result = {
            "Id": self.uid or uuid.uuid4().hex,
            "Name": self.name,
            "Video": self.video,
            "StreamKey": self.stream_key,
            "Schedule": self.schedule,
            "StartAt": self.start_at,
            "Duration": self.duration,
            "Run247": self.run247,
            "Mode": self.mode,
            "Bitrate": self.bitrate,
        }
        # Preserve the exact legacy envelope for the existing playback modes.
        if self.playback_mode == "once":
            result.update({"PlaybackMode": "once", "RecoveryTimeoutSeconds": self.recovery_timeout_seconds})
        elif self.recovery_timeout_seconds != 1800:
            # Timed lives use it too (make-up budget for interruptions); the default stays implicit.
            result["RecoveryTimeoutSeconds"] = self.recovery_timeout_seconds
        if self.backup_ingest:
            result["BackupIngest"] = True
        if self.playlist:
            result["Playlist"] = list(self.playlist)
            result["PlaylistOrder"] = self.playlist_order
        return result

    def to_api(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "video": self.video,
            "streamKey": self.stream_key,
            "schedule": self.schedule,
            "startAt": self.start_at,
            "duration": self.duration,
            "run247": self.run247,
            "mode": self.mode,
            "bitrate": self.bitrate,
            "playbackMode": self.playback_mode,
            "recoveryTimeoutSeconds": self.recovery_timeout_seconds,
            "backupIngest": self.backup_ingest,
            "playlist": list(self.playlist),
            "playlistOrder": self.playlist_order,
        }

    def to_view(self) -> dict[str, Any]:
        # View cho client chỉ báo có/không và 4 ký tự cuối; sửa cấu hình với khóa trống sẽ giữ
        # nguyên khóa đã lưu trong engine.
        view = self.to_api()
        view["streamKey"] = ""
        view["streamKeyConfigured"] = bool(self.stream_key)
        view["streamKeyHint"] = self.stream_key[-4:] if len(self.stream_key) >= 12 else ""
        return view


@dataclass(slots=True)
class RuntimeStream:
    id: int
    config: StreamConfig
    status: str = "Ready"
    process: Any = None
    target_start: datetime | None = None
    retry_at: datetime | None = None
    retry_at_monotonic: float | None = None
    stop_requested: bool = False
    # One log file per session (`live_log.py`): its path, open writer and lines waiting for it to exist.
    log_file: str | None = None
    live_log: Any = None
    live_log_problem: str = ""
    early_log: list[str] = field(default_factory=list)
    log_resumed: bool = False
    stats_at: float | None = None
    stats_media_us: int = 0
    stats_speeds: tuple[float, float] | None = None
    log_task: Any = None
    watch_task: Any = None
    # Health state chỉ tồn tại trong phiên app, tuyệt đối không biến thao tác Lưu cấu hình thành tự
    # kích hoạt lịch.
    progress_task: Any = None
    health_task: Any = None
    deadline_task: Any = None
    planned_end_at: datetime | None = None
    planned_end_monotonic: float | None = None
    # planned_end là mốc danh nghĩa; hard_end = planned_end + quỹ phục hồi (cầu dao cuối), tồn tại
    # độc lập qua retry/restart.
    hard_end_at: datetime | None = None
    hard_end_monotonic: float | None = None
    deadline_reached: bool = False
    attempt_started_at: float | None = None
    last_progress_at: float | None = None
    last_output_us: int = -1
    # Ingest failover (runtime only; each session starts on the primary ingest).
    ingest_backup_active: bool = False
    ingest_connect_failures: int = 0
    retry_count: int = 0
    retry_streak: int = 0
    session_retries: int = 0  # for reports: unlike retry_count, a manual stop does not clear it
    # Một session_id duy nhất từ lúc người dùng bấm Chạy đến khi dừng/kết thúc; retry và engine
    # recovery đều giữ nguyên định danh.
    session_id: str = ""
    recovering: bool = False
    # "started"/"recovered" awaiting the attempt's first accepted media.
    confirm_kind: str | None = None
    watchdog_triggered: bool = False
    # Đánh dấu riêng controlled restart do resource guard; nút Dừng và deadline vẫn dùng đúng state
    # machine cũ.
    resource_guard_triggered: bool = False
    stderr_tail: list[str] = field(default_factory=list)
    prepared_media: Any = None
    prepared_plan: Any = None
    prepared_signature: tuple[int, int] | None = None
    # Media clock cộng dồn qua từng attempt là nguồn sự thật cho thời lượng; không có số bù ẩn.
    requested_media_us: int | None = None
    session_target_media_us: int | None = None
    session_media_sent_us: int = 0
    last_checkpoint_media_us: int = 0
    checkpoint_warning_emitted: bool = False
    attempt_base_media_us: int = 0
    attempt_progress_ended: bool = False
    session_had_recovery: bool = False
    # Cửa sổ rate chỉ làm telemetry/cảnh báo; deadline tường tuyệt đối mới quyết định kết thúc phiên
    # hữu hạn.
    rate_window_started_at: float | None = None
    rate_window_started_media_us: int = 0
    slow_rate_samples: int = 0
    slow_rate_alerted: bool = False
    # Telemetry thuần runtime, không thay đổi schema cấu hình và không tham gia quyết định
    # Copy/media clock.
    session_started_at: datetime | None = None
    session_started_monotonic: float | None = None
    session_attempts: int = 0
    outage_started_monotonic: float | None = None
    outage_started_at: datetime | None = None
    last_recovery_downtime_ms: int = 0
    total_recovery_downtime_ms: int = 0
    last_error_class: str = ""
    last_exit_code: int | None = None
    pacing_window_started_at: float | None = None
    pacing_events: int = 0
    pacing_lag_total_seconds: float = 0.0
    pacing_max_lag_seconds: float = 0.0
    pacing_lag_ge3: int = 0
    pacing_lag_ge5: int = 0
    session_pacing_events: int = 0
    session_pacing_max_lag_seconds: float = 0.0
    session_pacing_lag_ge3: int = 0
    session_pacing_lag_ge5: int = 0
    session_summary_emitted: bool = False
    prepared_once_source: Any = None
    once_source: Any = None
    source_cursor_frame: int = 0
    attempt_source_frame: int = 0
    attempt_video_frames: int = 0
    once_eof_confirmed: bool = False
    # A completion or permanent failure whose durable record could not be written yet: (kind, details).
    pending_terminal: tuple[str, dict[str, Any]] | None = None
    activation_id: str = ""
    # Playlist runtime (persisted in the session intent): the pass order, the current position,
    # and how far into the current video the session already is.
    playlist_order: list[int] = field(default_factory=list)
    playlist_position: int = 0
    playlist_pass: int = 0
    playlist_item_offset_us: int = 0
    attempt_item_start_us: int = 0
    # Single pass: media sent beyond the videos themselves (replays minus skips). The part of the current
    # attempt is counted only once it delivers media, so failed connections change nothing.
    replay_surplus_us: int = 0
    # Timed lives: YouTube's length follows real time while connected, so time an attempt fell behind
    # real time and never repaid counts as on air. Finished attempts add up here (persisted).
    slow_airtime_us: int = 0
    attempt_lag_us: int = 0
    airtime_reached: bool = False
    airtime_task: Any = None
    attempt_replay_us: int = 0
    playlist_media: dict[str, Any] = field(default_factory=dict)
    playlist_skips: int = 0
    # Immediate relaunch without a failure (next playlist item, or a slow-ingest reconnect).
    transition_pending: str = ""
    transition_started_monotonic: float | None = None
    attempt_transition: str = ""
    playlist_gap_seconds: float = 0.0
    hand_overs: int = 0
    # Speed protection (runtime only).
    attempt_media_origin_at: float | None = None
    attempt_media_origin_us: int = 0
    current_rate: float | None = None
    pace: list[tuple[float, int]] = field(default_factory=list)  # (moment, session media sent)
    lag_debt_seconds: float = 0.0
    debt_history: list[tuple[float, float]] = field(default_factory=list)
    slow_alerted: bool = False
    slow_ticks: int = 0
    slow_reconnect_requested: bool = False
    slow_reconnects: list[float] = field(default_factory=list)
    slow_guard_paused_until: float = 0.0
    requested_start_at: datetime | None = None

    def is_timed(self) -> bool:
        """The operator entered a duration (not 24/7, not a single pass of a video or a list)."""
        return not (self.config.once or self.config.playlist_once or self.config.run247) and self.session_target_media_us is not None

    def counted_lag_us(self) -> int:
        """Lag of the current attempt that YouTube counts as live time; ordinary jitter is ignored."""
        return self.attempt_lag_us if self.is_timed() and self.attempt_lag_us >= AIRTIME_LAG_MIN_US else 0

    def on_air_us(self) -> int:
        """Media sent, plus (timed lives) the time a slow connection stayed on air without sending it."""
        return self.session_media_sent_us + self.slow_airtime_us + self.counted_lag_us()

    def downtime_ms(self, now: float) -> int:
        """Time off air in this session, including an interruption that is still going on."""
        current = 0.0 if self.outage_started_monotonic is None else max(0.0, now - self.outage_started_monotonic)
        return self.total_recovery_downtime_ms + round(current * 1_000)

    def record_pace(self, now: float) -> None:
        self.pace.append((now, self.session_media_sent_us))
        while len(self.pace) > 2 and self.pace[1][0] <= now - PACE_WINDOW_SECONDS:
            self.pace.pop(0)

    def pace_now(self, now: float) -> tuple[float | None, float]:
        """(speed over the last seconds, seconds behind real time); a stalled connection falls to 0."""
        if self.status != "Live" or not self.pace:
            return None, 0.0
        last_at, last_media = self.pace[-1]
        until = now if now - last_at > PACE_STALL_SECONDS else last_at
        first_at, first_media = next((item for item in self.pace if item[0] >= until - PACE_WINDOW_SECONDS), self.pace[-1])
        speed = max(0.0, (last_media - first_media) / 1_000_000 / (until - first_at)) if until - first_at >= PACE_MIN_SECONDS else None
        lag = 0.0
        if self.attempt_media_origin_at is not None:
            lag = max(0.0, until - self.attempt_media_origin_at - (self.last_output_us - self.attempt_media_origin_us) / 1_000_000)
        return speed, lag

    def to_api(self) -> dict[str, Any]:
        result = {"id": self.id, **self.config.to_view(), "status": self.status}
        result["targetStart"] = format_start_at(self.target_start) if self.target_start else None
        result["retryAt"] = self.retry_at.isoformat() if self.retry_at else None
        result["logFile"] = self.log_file
        result["plannedEndAt"] = self.planned_end_at.isoformat() if self.planned_end_at else None
        result["hardEndAt"] = self.hard_end_at.isoformat() if self.hard_end_at else None
        result["retryCount"] = self.retry_count
        result["mediaSentMs"] = self.on_air_us() // 1_000
        result["mediaTargetMs"] = self.session_target_media_us // 1_000 if self.session_target_media_us else None
        result["attempts"] = self.session_attempts
        result["recoveryDowntimeMs"] = self.total_recovery_downtime_ms
        source = self.once_source or self.prepared_once_source
        result["sourceDurationMs"] = source.duration_us // 1000 if source else None
        result["sourcePositionMs"] = source.position_us(self.source_cursor_frame) // 1000 if source else None
        result["completionPending"] = self.status == "Finalizing"
        result["requestedStartAt"] = format_start_at(self.requested_start_at) if self.requested_start_at else None
        result["actualStartedAt"] = self.session_started_at.isoformat() if self.session_started_at else None
        result["ingestServer"] = "backup" if self.ingest_backup_active else "primary"
        result["speed"] = round(self.current_rate, 2) if self.current_rate is not None and self.status == "Live" else None
        result["lagMs"] = round(self.lag_debt_seconds * 1_000) if self.status == "Live" else 0
        speed_now, lag_now = self.pace_now(time.monotonic())
        result["speedNow"] = None if speed_now is None else round(speed_now, 2)
        result["lagNowMs"] = round(lag_now * 1_000)
        result["slow"] = bool(self.slow_alerted) and self.status == "Live"
        if self.config.playlist:
            items = self.config.playlist
            order = self.playlist_order or list(range(len(items)))
            position = min(self.playlist_position, len(order) - 1)
            current = order[position] if order else 0
            following = order[position + 1] if position + 1 < len(order) else None
            if following is None and (self.config.playback_mode != "once") and self.config.playlist_order == "sequential":
                following = 0
            result["playlistIndex"] = position + 1
            result["playlistCount"] = len(items)
            result["playlistCurrent"] = Path(items[current]).name
            result["playlistNext"] = Path(items[following]).name if following is not None else None
        if self.prepared_media is not None:
            from .media import media_summary
            result["media"] = media_summary(self.prepared_media)
        return result


class ValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


DATE_FORMATS = (
    "%d-%m-%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
)
# Fraction 1-3 chữ số tương ứng 100/10/1 ms; mọi dữ liệu HH:MM:SS cũ vẫn hợp lệ và không cần
# migration streams.json.
DURATION_PATTERN = re.compile(r"^(\d{1,4}):([0-5]\d):([0-5]\d)(?:\.(\d{1,3}))?$")
BITRATE_PATTERN = re.compile(r"^[1-9][0-9]{0,7}[kKmM]$")


def parse_start_at(value: str, now: datetime | None = None) -> datetime:
    text = value.strip()
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format)
        except ValueError:
            continue
    try:
        time_value = datetime.strptime(text, "%H:%M:%S").time()
    except ValueError as exc:
        raise ValueError("Invalid start date and time") from exc
    current = now or datetime.now()
    target = datetime.combine(current.date(), time_value)
    return target + timedelta(days=1) if target <= current else target


def format_start_at(value: datetime) -> str:
    return value.strftime("%d-%m-%Y %H:%M:%S")


def duration_seconds(value: str) -> float | None:
    match = DURATION_PATTERN.fullmatch(value)
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups()[:3])
    fraction = match.group(4) or ""
    milliseconds = int(fraction.ljust(3, "0")) if fraction else 0
    total = hours * 3600 + minutes * 60 + seconds + milliseconds / 1_000
    return total if total > 0 else None


def is_valid_bitrate(value: str) -> bool:
    if BITRATE_PATTERN.fullmatch(value) is None:
        return False
    return 500 <= bitrate_kbps(value) <= 100_000


def bitrate_kbps(value: str) -> int:
    text = value.strip().lower()
    if BITRATE_PATTERN.fullmatch(text) is None:
        return 0
    amount = int(text[:-1])
    return amount * 1_000 if text.endswith("m") else amount


STREAM_KEY_PATTERN = re.compile(r"[A-Za-z0-9._~-]{1,256}")


def validate_config(
    config: StreamConfig,
    *,
    check_schedule_time: bool,
    now: datetime | None = None,
    require_video: bool = True,
) -> None:
    current = now or datetime.now()
    if not config.name:
        raise ValidationError("NAME_REQUIRED", "Vui lòng nhập tên live.")
    if config.playlist and len(config.playlist) > MAX_PLAYLIST_ITEMS:
        raise ValidationError("PLAYLIST_TOO_LONG", f"Danh sách phát tối đa {MAX_PLAYLIST_ITEMS} video.")
    if require_video:
        for index, video in enumerate(config.videos, start=1):
            if not video or not Path(video).is_file():
                where = f" (video {index} trong danh sách: {Path(video).name})" if config.playlist else ""
                raise ValidationError("VIDEO_NOT_FOUND", f"Không tìm thấy file video{where}.")
    if not config.stream_key:
        raise ValidationError("STREAM_KEY_REQUIRED", "Vui lòng nhập khóa luồng YouTube.")
    if not STREAM_KEY_PATTERN.fullmatch(config.stream_key):
        # The key becomes the last path segment of the RTMP URL: whitespace, '/', '?' or
        # '#' would silently publish to another path. YouTube keys are letters, digits, '-'.
        raise ValidationError("STREAM_KEY_INVALID", "Khóa luồng chỉ gồm chữ, số và dấu gạch (-); hãy dán lại từ YouTube Studio.")
    try:
        target = parse_start_at(config.start_at, current)
    except ValueError as exc:
        raise ValidationError("START_AT_INVALID", "Ngày giờ bắt đầu không hợp lệ.") from exc
    if check_schedule_time and config.schedule and target <= current and (current - target).total_seconds() > 60:
        raise ValidationError("SCHEDULE_IN_PAST", "Thời gian lên lịch nằm trong quá khứ.")
    if config.playback_mode not in {"repeat_duration", "repeat_forever", "once"}:
        raise ValidationError("PLAYBACK_MODE_INVALID", "Chế độ phát không hợp lệ.")
    if not 60 <= config.recovery_timeout_seconds <= 86400:
        raise ValidationError("RECOVERY_TIMEOUT_INVALID", "Giới hạn phục hồi phải từ 1 đến 1440 phút.")
    if config.playback_mode == "repeat_duration" and duration_seconds(config.duration) is None:
        raise ValidationError("DURATION_INVALID", "Thời lượng phải theo HH:MM:SS hoặc HH:MM:SS.mmm và lớn hơn 0.")
    # Mọi request đã được normalize Copy-only; giữ field mode/bitrate chỉ để tương thích dữ liệu và
    # renderer V1.x.
    if config.mode != "Copy":
        raise ValidationError("MODE_INVALID", "StreamNexa chỉ hỗ trợ Siêu nhẹ: Copy video H.264/H.265 và chuẩn hóa audio AAC.")
