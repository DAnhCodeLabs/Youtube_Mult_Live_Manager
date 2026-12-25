from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable
from weakref import WeakValueDictionary

from . import playlist
from .config_store import ConfigStore
from .engine_settings import EngineSettingsStore
from .live_log import LiveLogMixin, clock
from .media import MediaProbeError, build_ffmpeg_args, create_stream_plan, media_advisories, probe_media
from .models import RuntimeStream, StreamConfig, ValidationError, duration_seconds, format_start_at, parse_start_at, validate_config
from .resource_guard import MIB, ResourceCapacityError, ensure_storage_capacity, ensure_stream_capacity
from .resource_monitor import ResourceMonitorMixin
from .session_recovery import SessionRecoveryMixin
from .session_store import SessionStore
from .speed_guard import SpeedGuardMixin
from .single_pass import REPLAY_LIMIT_US, balanced_resume_us, inspect_source, keyframe_at_or_before_us, next_keyframe_us, seek_point
from .stream_errors import BusinessError, classify_ffmpeg_error, is_permanent_ffmpeg_error
from .stream_events import StreamEventsMixin
from .stream_monitor import FfmpegMonitorMixin
from .windows_job import ProcessJob


EmitCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
ACTIVE_STATUSES = {"Live", "Waiting", "Retrying", "Stopping", "Finalizing"}
START_BLOCKED_STATUSES = {"Live", "Waiting", "Retrying", "Stopping", "Finalizing", "Ended", "Error"}
RTMP_SERVER = "rtmps://a.rtmps.youtube.com/live2"
# YouTube's secondary ingest; the key is appended after the query, as YouTube Studio shows it.
RTMP_BACKUP_SERVER = "rtmps://b.rtmps.youtube.com/live2?backup=1"
RETRY_DELAYS_SECONDS = (2, 5, 10, 20, 30, 60)
# Consecutive attempts that never reached the ingest before failing over to the other one.
INGEST_FAILOVER_AFTER = 2
# Failures that a different ingest server cannot fix.
NOT_INGEST_FAILURES = {"MEMORY_PRESSURE", "PROCESS_START_FAILED", "SOURCE_FILE_ERROR", "STORAGE_ERROR", "STREAM_AUTH_REJECTED"}
STABLE_ATTEMPT_SECONDS = 60.0
# Media target không được coi là đạt khi còn dù chỉ một phần dương; `progress=end`
# xử lý packet boundary tự nhiên của FFmpeg mà không cắt hụt bằng tolerance giả.
MEDIA_COMPLETION_TOLERANCE_US = 0
GRACEFUL_STOP_SECONDS = 12.0
TERMINATE_STOP_SECONDS = 5.0
DEADLINE_GRACEFUL_STOP_SECONDS = 3.0
DEADLINE_TERMINATE_STOP_SECONDS = 1.0


def late_budget_seconds(config) -> float:
    """How much later than planned a timed live may end, to make up for interruptions.

    The operator's rule: the live on YouTube must last the duration they entered (a few seconds
    either way), whatever happens — network loss, power loss, a slow link. Completion is by media
    actually sent, so an interruption is made up by playing longer; this budget (the live's
    recoveryTimeoutSeconds, 30 minutes by default) is only the last-resort breaker that stops a
    live that cannot recover at all.
    """
    return float(config.recovery_timeout_seconds)


# The machine was too busy to answer; this says nothing about the video, so a live retries.
TRANSIENT_PROBE_CODES = {"MEDIA_PROBE_TIMEOUT", "FFPROBE_START_FAILED"}
TRANSITION_MESSAGES = {"next": "chuyển sang video kế tiếp", "slow": "nối lại vì tốc độ phát thấp"}
HARD_STOP_RESERVE_SECONDS = 5.0
JOB_EXIT_GRACE_SECONDS = 1.0
# Pause before a due activation that failed without scheduling its own retry is tried again.
ACTIVATION_RETRY_SECONDS = 5.0


def serialized_stream(operation):
    """Serialize transitions for one stream; nested calls in the same task are safe."""
    @wraps(operation)
    async def serialized(self, reference, *args, **kwargs):
        stream_id = reference.id if isinstance(reference, RuntimeStream) else reference
        async with self._transition(stream_id):
            current = self._get(stream_id)
            if isinstance(reference, RuntimeStream) and current is not reference:
                raise BusinessError("STREAM_NOT_FOUND", "Phiên livestream không còn tồn tại.")
            return await operation(self, reference, *args, **kwargs)
    return serialized


class StreamManager(SessionRecoveryMixin, FfmpegMonitorMixin, ResourceMonitorMixin, SpeedGuardMixin, LiveLogMixin, StreamEventsMixin):
    def __init__(
        self,
        store: ConfigStore,
        ffmpeg_path: Path,
        log_dir: Path,
        emit: EmitCallback,
        session_store: SessionStore | None = None,
    ) -> None:
        self.store = store
        self.ffmpeg_path = ffmpeg_path
        self.log_dir = log_dir
        self.emit = emit
        self.session_store = session_store
        self.session_intents = session_store.load() if session_store else {}
        self.streams: dict[int, RuntimeStream] = {}
        self.next_id = 1
        self.scheduler_task: asyncio.Task[None] | None = None
        self.resource_task: asyncio.Task[None] | None = None
        self.speed_task: asyncio.Task[None] | None = None
        self.last_slow_reconnect_at = 0.0
        self.uplink_alerted = False
        self.closing = False
        self.process_job = ProcessJob()
        self.data_root = log_dir.parent.resolve()
        self.ffmpeg_memory_state: dict[int, tuple[int, int, int]] = {}
        self.engine_memory_baseline: int | None = None
        self.engine_memory_breaches = 0
        self.resource_alerts: set[str] = set()
        self.last_storage_maintenance = 0.0
        self.last_resource_telemetry = 0.0
        self.initialized = False
        self.transition_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.transition_owners: dict[int, asyncio.Task[Any]] = {}
        self.activation_tasks: dict[int, asyncio.Task[None]] = {}
        self.activation_not_before: dict[int, float] = {}
        self.pending_video_paths: dict[str, int] = {}
        # Ingest endpoints. Production never changes them; end-to-end tests point
        # them at a loopback RTMP receiver to exercise real network sessions.
        # None means the module defaults, read at launch time.
        self.ingest_server: str | None = None
        self.backup_ingest_server: str | None = None
        self.settings: EngineSettingsStore | None = None

    @staticmethod
    def live_window(stream: RuntimeStream) -> tuple[datetime, datetime | None] | None:
        """When an active stream occupies its key: (start, end); end None = until stopped."""
        if stream.status not in ACTIVE_STATUSES:
            return None
        start = stream.target_start or stream.session_started_at or datetime.now()
        if stream.config.run247:
            return start, None
        end = stream.planned_end_at or (start + timedelta(microseconds=stream.requested_media_us) if stream.requested_media_us else None)
        if end is not None and stream.status != "Waiting":
            end = max(end, datetime.now() + timedelta(minutes=1))  # still making up for an interruption
        return start, end

    def key_windows(self) -> list[tuple[str, str, str, tuple[datetime, datetime | None] | None]]:
        """(uid, name, key, window) of every active stream; the key stays inside the engine."""
        return [(stream.config.uid, stream.config.name, stream.config.stream_key, window)
                for stream in self.streams.values() if (window := self.live_window(stream))]

    def _refuse_shared_key(self, stream: RuntimeStream, start: datetime) -> None:
        """YouTube carries one live per key: a second publisher would cut the running one off."""
        end = None if stream.config.run247 or not stream.requested_media_us else start + timedelta(microseconds=stream.requested_media_us)
        for uid, name, key, (other_start, other_end) in self.key_windows():
            if uid != stream.config.uid and key == stream.config.stream_key and (
                    other_end is None or start < other_end) and (end is None or other_start < end):
                until = f"đến {other_end:%H:%M %d/%m}" if other_end else "không giới hạn (24/7)"
                raise BusinessError("STREAM_KEY_IN_USE", f"Khóa luồng này đang dùng cho live “{name}” {until}. "
                                                         "Hãy đổi khóa hoặc dời giờ bắt đầu.")

    def protected_video_paths(self) -> list[str]:
        return [video for stream in self.streams.values() for video in stream.config.videos] + list(self.pending_video_paths)

    @asynccontextmanager
    async def _transition(self, stream_id: int):
        task = asyncio.current_task()
        if self.transition_owners.get(stream_id) is task:
            yield
            return
        lock = self.transition_locks.setdefault(stream_id, asyncio.Lock())
        async with lock:
            self.transition_owners[stream_id] = task
            try:
                yield
            finally:
                self.transition_owners.pop(stream_id, None)

    async def initialize(self) -> None:
        configs = self.store.load()
        self._sanitize_existing_stream_logs()
        seen_uids: set[str] = set()
        for config in configs:
            if config.uid in seen_uids:
                config.uid = uuid.uuid4().hex
            seen_uids.add(config.uid)
            self._append(config)
        # Commit schema/UID atomic trước scheduler và trước mọi command, bảo đảm phiên đầu tiên của
        # dữ liệu cũ vẫn phục hồi được.
        self._save()
        for name in getattr(self.store, "unreadable_keys", []):
            await self._log(f"{name}: không giải mã được khóa luồng trên máy này; hãy sửa live và nhập lại khóa.",
                            level="WARN", category="operations")
        self.initialized = True
        self.scheduler_task = asyncio.create_task(self._scheduler(), name="stream-scheduler")
        # Monitor nhẹ 15 giây bảo vệ RAM/ổ C độc lập UI.
        self.resource_task = asyncio.create_task(self._resource_monitor(), name="resource-monitor")
        self.speed_task = asyncio.create_task(self._speed_guard(), name="speed-guard")
        await self._restore_sessions()
        await self._emit_state()
        await self._log("Sẵn sàng. Thời gian máy chủ: " + format_start_at(datetime.now()))

    def _append(self, config: StreamConfig) -> RuntimeStream:
        stream = RuntimeStream(id=self.next_id, config=config)
        self.streams[stream.id] = stream
        self.next_id += 1
        return stream

    def snapshot(self) -> list[dict[str, Any]]:
        return [stream.to_api() for stream in self.streams.values()]

    def _get(self, stream_id: int) -> RuntimeStream:
        stream = self.streams.get(stream_id)
        if stream is None:
            raise BusinessError("STREAM_NOT_FOUND", "Không tìm thấy live đã chọn.")
        return stream

    def _save(self) -> None:
        self.store.save([stream.config for stream in self.streams.values()])

    async def add(self, config: StreamConfig, *, allow_late_schedule: bool = False) -> dict[str, Any]:
        existing = next((item for item in self.streams.values() if item.config.uid == config.uid), None)
        if existing:
            if existing.config.to_api() == config.to_api():
                return existing.to_api()
            raise BusinessError("CONFIG_UID_EXISTS", "Mã cấu hình đã thuộc một livestream khác.")
        validate_config(config, check_schedule_time=not (allow_late_schedule and config.once))
        candidate = RuntimeStream(id=self.next_id, config=config)
        try:
            await self._prepare(candidate)
        except MediaProbeError as exc:
            await self._log(f"{config.name}: từ chối video khi lưu — {exc}", level="ERROR", category="technical")
            raise BusinessError(exc.code, str(exc)) from exc
        existing = next((item for item in self.streams.values() if item.config.uid == config.uid), None)
        if existing:
            if existing.config.to_api() == config.to_api():
                return existing.to_api()
            raise BusinessError("CONFIG_UID_EXISTS", "Mã cấu hình đã thuộc một livestream khác.")
        stream = self._append(config)
        self._copy_prepared(candidate, stream)
        try:
            self._save()
        except Exception:
            self.streams.pop(stream.id, None)
            raise
        await self._emit_state()
        await self._log(f"{stream.config.name}: đã thêm. Bấm Chạy để kích hoạt.")
        return stream.to_api()

    @serialized_stream
    async def update(self, stream_id: int, config: StreamConfig, *, allow_late_schedule: bool = False) -> dict[str, Any]:
        stream = self._get(stream_id)
        if stream.status in ACTIVE_STATUSES:
            raise BusinessError("STREAM_ACTIVE", "Vui lòng dừng hoặc hủy lịch trước khi sửa.")
        if not config.stream_key:
            # Client views never carry the stored key; blank means "keep it".
            config.stream_key = stream.config.stream_key
        validate_config(config, check_schedule_time=not (allow_late_schedule and config.once))
        candidate = RuntimeStream(id=stream.id, config=config)
        try:
            await self._prepare(candidate)
        except MediaProbeError as exc:
            await self._log(f"{config.name}: từ chối video khi lưu — {exc}", level="ERROR", category="technical")
            raise BusinessError(exc.code, str(exc)) from exc
        previous = (stream.config, stream.status)
        config.uid = stream.config.uid
        stream.config = config
        stream.status = "Ready"
        try:
            self._save()
        except Exception:
            stream.config, stream.status = previous
            raise
        self._copy_prepared(candidate, stream)
        self._begin_session(stream)
        self._clear_intent(stream)
        await self._emit_state()
        await self._log(f"{config.name}: đã cập nhật.")
        return stream.to_api()

    @serialized_stream
    async def delete(self, stream_id: int) -> None:
        stream = self._get(stream_id)
        if stream.status in ACTIVE_STATUSES:
            raise BusinessError("STREAM_ACTIVE", "Vui lòng dừng hoặc hủy lịch trước khi xóa.")
        name = stream.config.name
        previous_streams = self.streams.copy()
        del self.streams[stream_id]
        try:
            self._save()
        except Exception:
            self.streams = previous_streams
            raise
        # Chỉ xóa intent sau khi config đã commit thành công.
        self._clear_intent(stream)
        self._close_live_log(stream)
        await self._emit_state()
        await self._log(f"{name}: đã xóa.")

    @serialized_stream
    async def start(self, stream_id: int, *, ignore_schedule: bool = False, activation_id: str = "", allow_late_schedule: bool = False) -> None:
        stream = self._get(stream_id)
        if (activation_id and activation_id == stream.activation_id
                and self.session_intents.get(stream.config.uid, {}).get("activationId") == activation_id):
            return
        if stream.status in START_BLOCKED_STATUSES:
            messages = {
                "Live": "Live này đang chạy.",
                "Waiting": "Live này đang đợi tới giờ đã lên lịch.",
                "Retrying": "Live này đang tự thử lại.",
                "Stopping": "Live này đang dừng.",
                "Ended": "Live đã hoàn thành; hãy sửa hoặc tạo live mới.",
                "Error": "Live đang lỗi; hãy sửa cài đặt trước khi chạy lại.",
            }
            raise BusinessError("START_NOT_ALLOWED", messages.get(stream.status, "Live đang xử lý chuyển trạng thái."))

        # Chỉ nút Chạy tạo session mới; retry giữ nguyên deadline của session, nên Lưu cấu hình
        # tuyệt đối không tự chạy.
        self._begin_session(stream)
        stream.activation_id = activation_id
        if stream.config.once or stream.config.is_playlist:
            try:
                await self._prepare(stream)
            except MediaProbeError as exc:
                raise BusinessError(exc.code, str(exc)) from exc
        self._initialize_media_target(stream)
        planned = datetime.now()
        if stream.config.schedule and not ignore_schedule:
            try:
                planned = max(planned, parse_start_at(stream.config.start_at))
            except ValueError:
                pass  # reported by the validation below
        self._refuse_shared_key(stream, planned)

        if stream.config.schedule and not ignore_schedule:
            try:
                validate_config(stream.config, check_schedule_time=not (allow_late_schedule and stream.config.once))
                target = parse_start_at(stream.config.start_at)
            except ValidationError as exc:
                stream.status = "Error"
                await self._emit_state()
                await self._lifecycle(stream, "failed", reason=str(exc))
                raise BusinessError(exc.code, str(exc)) from exc
            now = datetime.now()
            stream.requested_start_at = target
            if target <= now:
                if stream.config.once and (allow_late_schedule or (now - target).total_seconds() <= 60):
                    await self._launch(stream, enforce_admission=True)
                    return
                if (now - target).total_seconds() <= 60:
                    # Deadline vẫn neo vào giờ lịch; phần khởi động trễ được trừ khỏi thời gian còn
                    # lại.
                    if stream.requested_media_us is not None:
                        stream.planned_end_at = target + timedelta(microseconds=stream.requested_media_us)
                        stream.hard_end_at = stream.planned_end_at + timedelta(seconds=late_budget_seconds(stream.config))
                    if stream.hard_end_at is not None and stream.hard_end_at <= now:
                        await self._complete_stream(stream, reason="Trần dừng lịch đã qua trước khi FFmpeg khởi động.", degraded=True)
                        return
                    await self._launch(stream, enforce_admission=True)
                    return
                stream.status = "Error"
                await self._emit_state()
                raise BusinessError("SCHEDULE_IN_PAST", "Thời gian lên lịch nằm trong quá khứ.")
            # Preflight khi người dùng bấm Chạy; signature file được kiểm lại lúc launch để không
            # dùng cache nếu file đổi.
            try:
                media, plan = await self._prepare(stream)
                ensure_stream_capacity(media, plan)
            except ResourceCapacityError as exc:
                stream.status = "Ready"
                await self._emit_state()
                await self._log(f"{stream.config.name}: {exc}", level="WARN", stream=stream)
                raise BusinessError("RESOURCE_INSUFFICIENT", str(exc)) from exc
            except OSError:
                await self._log(
                    f"{stream.config.name}: chưa đọc được RAM VPS khi kích hoạt lịch; runtime watchdog vẫn tiếp tục bảo vệ.",
                    level="WARN",
                    category="technical",
                    stream=stream,
                )
            except MediaProbeError as exc:
                stream.status = "Error"
                await self._emit_state()
                await self._log(f"{stream.config.name}: {exc}", level="ERROR", category="technical", stream=stream)
                await self._lifecycle(stream, "failed", reason=str(exc))
                raise BusinessError(exc.code, str(exc)) from exc
            stream.target_start = target
            planned_end = None
            if stream.requested_media_us is not None and not stream.config.once:
                planned_end = target + timedelta(microseconds=stream.requested_media_us)
                stream.planned_end_at = planned_end
                stream.hard_end_at = planned_end + timedelta(seconds=late_budget_seconds(stream.config))
            self._persist_intent(stream, "armed", target_start=target, planned_end=planned_end)
            stream.retry_at = None
            stream.stop_requested = False
            stream.status = "Waiting"
            await self._emit_state()
            await self._log(f"{stream.config.name}: đã lên lịch {format_start_at(target)}.", category="lifecycle", stream=stream)
            await self._lifecycle(stream, "scheduled")
            return

        await self._launch(stream, enforce_admission=True)

    @staticmethod
    def _begin_session(stream: RuntimeStream) -> None:
        if stream.deadline_task:
            stream.deadline_task.cancel()
        stream.stop_requested = False
        stream.target_start = None
        stream.retry_at = None
        stream.retry_at_monotonic = None
        stream.planned_end_at = None
        stream.planned_end_monotonic = None
        stream.hard_end_at = None
        stream.hard_end_monotonic = None
        stream.deadline_task = None
        stream.deadline_reached = False
        stream.retry_count = 0
        stream.session_retries = 0
        stream.retry_streak = 0
        LiveLogMixin._close_live_log(stream)
        stream.log_file = None
        stream.live_log_problem = ""
        stream.early_log = []
        stream.log_resumed = False
        stream.hand_overs = 0
        stream.playlist_gap_seconds = 0.0
        stream.ingest_backup_active = False
        stream.ingest_connect_failures = 0
        stream.session_id = uuid.uuid4().hex
        stream.recovering = False
        stream.confirm_kind = None
        stream.playlist_order = []
        stream.playlist_position = 0
        stream.playlist_pass = 0
        stream.playlist_item_offset_us = 0
        stream.attempt_item_start_us = 0
        stream.replay_surplus_us = 0
        stream.slow_airtime_us = 0
        stream.attempt_lag_us = 0
        stream.airtime_reached = False
        stream.attempt_replay_us = 0
        stream.playlist_skips = 0
        stream.transition_pending = ""
        stream.transition_started_monotonic = None
        stream.attempt_media_origin_at = None
        stream.current_rate = None
        stream.lag_debt_seconds = 0.0
        stream.debt_history = []
        stream.slow_alerted = False
        stream.slow_ticks = 0
        stream.slow_reconnect_requested = False
        stream.slow_reconnects = []
        stream.slow_guard_paused_until = 0.0
        stream.watchdog_triggered = False
        stream.resource_guard_triggered = False
        stream.stderr_tail.clear()
        stream.requested_media_us = None
        stream.session_target_media_us = None
        stream.session_media_sent_us = 0
        stream.last_checkpoint_media_us = 0
        stream.checkpoint_warning_emitted = False
        stream.attempt_base_media_us = 0
        stream.attempt_progress_ended = False
        stream.session_had_recovery = False
        stream.rate_window_started_at = None
        stream.rate_window_started_media_us = 0
        stream.slow_rate_samples = 0
        stream.slow_rate_alerted = False
        stream.session_started_at = None
        stream.session_started_monotonic = None
        stream.session_attempts = 0
        stream.outage_started_monotonic = None
        stream.outage_started_at = None
        stream.last_recovery_downtime_ms = 0
        stream.total_recovery_downtime_ms = 0
        stream.last_error_class = ""
        stream.last_exit_code = None
        stream.pacing_window_started_at = None
        stream.pacing_events = 0
        stream.pacing_lag_total_seconds = 0.0
        stream.pacing_max_lag_seconds = 0.0
        stream.pacing_lag_ge3 = 0
        stream.pacing_lag_ge5 = 0
        stream.session_pacing_events = 0
        stream.session_pacing_max_lag_seconds = 0.0
        stream.session_pacing_lag_ge3 = 0
        stream.session_pacing_lag_ge5 = 0
        stream.session_summary_emitted = False
        stream.once_source = None
        stream.source_cursor_frame = 0
        stream.attempt_source_frame = 0
        stream.attempt_video_frames = 0
        stream.once_eof_confirmed = False
        stream.pending_terminal = None
        stream.activation_id = ""
        stream.requested_start_at = None
        # Giữ cache theo size+mtime; _prepare tự vô hiệu hóa nếu người dùng thay file trước thời
        # điểm chạy.

    @staticmethod
    def _duration_text(seconds: float) -> str:
        total_ms = max(1, math.floor(seconds * 1_000 + 1e-6))
        hours, remainder_ms = divmod(total_ms, 3_600_000)
        minutes, remainder_ms = divmod(remainder_ms, 60_000)
        secs, milliseconds = divmod(remainder_ms, 1_000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{milliseconds:03d}"

    def _initialize_media_target(self, stream: RuntimeStream) -> None:
        if stream.config.once:
            if stream.once_source is None:
                stream.once_source = stream.prepared_once_source
            if stream.once_source is None:
                raise BusinessError("ONCE_SOURCE_NOT_READY", "Chưa xác minh được nguồn video một lượt.")
            stream.requested_media_us = stream.once_source.duration_us
            stream.session_target_media_us = stream.once_source.duration_us
            return
        if stream.config.run247 or stream.session_target_media_us is not None:
            return
        if stream.config.playlist_once:
            # One pass over every video: the media target is the sum of their durations.
            total = self._playlist_duration_us(stream)
            if total <= 0:
                raise BusinessError("PLAYLIST_NOT_READY", "Chưa xác minh được thời lượng các video trong danh sách.")
            stream.requested_media_us = total
            stream.session_target_media_us = total
            return
        configured_seconds = duration_seconds(stream.config.duration)
        if configured_seconds is None:
            raise BusinessError("DURATION_INVALID", "Thời lượng livestream không hợp lệ.")
        stream.requested_media_us = round(configured_seconds * 1_000_000)
        stream.session_target_media_us = stream.requested_media_us

    @staticmethod
    def _media_signature(path: Path) -> tuple[int, int]:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns

    async def _prepare(self, stream: RuntimeStream, *, current_only: bool = False) -> tuple[Any, Any]:
        if stream.config.is_playlist:
            return await self._prepare_playlist(stream, current_only=current_only)
        path = str(Path(stream.config.video).resolve())
        self.pending_video_paths[path] = self.pending_video_paths.get(path, 0) + 1
        try:
            return await self._prepare_media(stream)
        finally:
            remaining = self.pending_video_paths[path] - 1
            if remaining:
                self.pending_video_paths[path] = remaining
            else:
                self.pending_video_paths.pop(path, None)

    async def _prepare_media(self, stream: RuntimeStream) -> tuple[Any, Any]:
        config = stream.config
        video_path = Path(config.video)
        if not self.ffmpeg_path.is_file():
            raise MediaProbeError("FFMPEG_NOT_FOUND", "Không tìm thấy ffmpeg đi kèm ứng dụng.")
        try:
            signature = self._media_signature(video_path)
        except OSError as exc:
            raise MediaProbeError("VIDEO_NOT_FOUND", "Không thể đọc file video đã chọn.") from exc
        if stream.config.once and stream.once_source and not stream.once_source.matches(video_path):
            raise MediaProbeError("ONCE_SOURCE_CHANGED", "Video đã thay đổi sau khi kích hoạt; hãy chọn lại nguồn trước khi phát.")
        if (
            stream.prepared_signature == signature
            and stream.prepared_media is not None
            and stream.prepared_plan is not None
            and (not config.once or stream.prepared_once_source is not None)
        ):
            return stream.prepared_media, stream.prepared_plan
        ffprobe_name = "ffprobe.exe" if self.ffmpeg_path.suffix.lower() == ".exe" else "ffprobe"
        media = await probe_media(self.ffmpeg_path.with_name(ffprobe_name), video_path)
        plan = create_stream_plan(media)
        once_source = await inspect_source(self.ffmpeg_path.with_name(ffprobe_name), video_path, media) if config.once else None
        advisories = media_advisories(media)
        if advisories:
            await self._log(
                f"{config.name}: cảnh báo preflight — {'; '.join(advisories)}. "
                "Video vẫn được chấp nhận ở chế độ Copy.",
                level="WARN",
                category="technical",
                stream=stream,
            )
        stream.prepared_signature = signature
        stream.prepared_media = media
        stream.prepared_plan = plan
        stream.prepared_once_source = once_source
        await self._log(
            f"{config.name}: FFmpeg preflight — {plan.label}; "
            f"nguồn {media.video.codec.upper()} {media.video.width}x{media.video.height} "
            f"{float(media.video.frame_rate):.3f} FPS"
            + (f", khoảng {media.source_bitrate_kbps / 1_000:.1f} Mbps." if media.source_bitrate_kbps else "."),
            category="technical",
            stream=stream,
        )
        return media, plan

    def _playlist_current_path(self, stream: RuntimeStream) -> str:
        items = stream.config.playlist
        if not playlist.valid_order(stream.playlist_order, len(items)):
            stream.playlist_order, stream.playlist_position, stream.playlist_pass = playlist.start(
                len(items), stream.config.playlist_order)
        stream.playlist_position = min(max(0, stream.playlist_position), len(items) - 1)
        return items[stream.playlist_order[stream.playlist_position]]

    async def _prepare_playlist(self, stream: RuntimeStream, *, current_only: bool) -> tuple[Any, Any]:
        """Probe every video at save (all must be streamable), only the current one at launch."""
        if not self.ffmpeg_path.is_file():
            raise MediaProbeError("FFMPEG_NOT_FOUND", "Không tìm thấy ffmpeg đi kèm ứng dụng.")
        items = [self._playlist_current_path(stream)] if current_only else stream.config.playlist
        ffprobe = self.ffmpeg_path.with_name("ffprobe.exe" if self.ffmpeg_path.suffix.lower() == ".exe" else "ffprobe")
        prepared: list[tuple[Any, Any]] = []
        for index, item in enumerate(items, start=1):
            video_path = Path(item)
            label = video_path.name if current_only else f"video {index}/{len(items)} ({video_path.name})"
            try:
                signature = self._media_signature(video_path)
            except OSError as exc:
                raise MediaProbeError("VIDEO_NOT_FOUND", f"Không đọc được {label}.") from exc
            cached = stream.playlist_media.get(item)
            if cached and cached[0] == signature:
                prepared.append(cached[1:])
                continue
            marker = str(video_path.resolve())
            self.pending_video_paths[marker] = self.pending_video_paths.get(marker, 0) + 1
            try:
                media = await probe_media(ffprobe, video_path)
                plan = create_stream_plan(media)
            except MediaProbeError as exc:
                raise MediaProbeError(exc.code, f"{label}: {exc}") from exc
            finally:
                remaining = self.pending_video_paths.get(marker, 1) - 1
                if remaining:
                    self.pending_video_paths[marker] = remaining
                else:
                    self.pending_video_paths.pop(marker, None)
            advisories = media_advisories(media)
            if advisories:
                await self._log(f"{stream.config.name}: cảnh báo preflight {label} — {'; '.join(advisories)}.",
                                level="WARN", category="technical", stream=stream)
            stream.playlist_media[item] = (signature, media, plan)
            prepared.append((media, plan))
        if not current_only:
            shapes = {(media.video.width, media.video.height, round(float(media.video.frame_rate), 2)) for media, _plan in prepared}
            if len(shapes) > 1:
                await self._log(
                    f"{stream.config.name}: các video trong danh sách khác độ phân giải hoặc FPS; "
                    "YouTube có thể chập chờn vài giây ở chỗ chuyển video.",
                    level="WARN", category="technical", stream=stream)
            total = sum(media.duration_seconds for media, _plan in prepared)
            await self._log(f"{stream.config.name}: danh sách {len(prepared)} video hợp lệ, tổng {self._duration_text(total)}.",
                            category="technical", stream=stream)
        media, plan = prepared[0] if current_only else stream.playlist_media[self._playlist_current_path(stream)][1:]
        stream.prepared_media, stream.prepared_plan = media, plan
        stream.prepared_signature = None
        return media, plan

    def _playlist_duration_us(self, stream: RuntimeStream) -> int:
        return sum(round(stream.playlist_media[item][1].duration_seconds * 1_000_000)
                   for item in stream.config.playlist if item in stream.playlist_media)

    @staticmethod
    def _copy_prepared(source: RuntimeStream, destination: RuntimeStream) -> None:
        # add/update preflight trước commit và chuyển cache sang runtime thật; lúc Chạy chỉ probe
        # lại nếu file đã bị thay đổi.
        destination.prepared_media = source.prepared_media
        destination.prepared_plan = source.prepared_plan
        destination.prepared_once_source = source.prepared_once_source
        destination.prepared_signature = source.prepared_signature
        destination.playlist_media = dict(source.playlist_media)

    async def _prepare_for_launch(self, stream: RuntimeStream) -> tuple[Any, Any]:
        if not stream.config.is_playlist:
            return await self._prepare(stream)
        count = len(stream.config.playlist)
        while True:
            try:
                return await self._prepare(stream, current_only=True)
            except MediaProbeError as exc:
                if exc.code in TRANSIENT_PROBE_CODES:
                    raise  # retry the same video; skipping it would lose content
                # One missing or changed video must not end a 24/7 list: skip it, keep the session.
                stream.playlist_skips += 1
                await self._log(f"{stream.config.name}: bỏ qua video {Path(self._playlist_current_path(stream)).name} — {exc}",
                                level="WARN", category="operations", stream=stream)
                if stream.playlist_skips >= count:
                    raise MediaProbeError("PLAYLIST_NO_PLAYABLE_VIDEO", "Không còn video nào trong danh sách phát được.") from exc
                if not self._advance_playlist(stream):
                    raise MediaProbeError("PLAYLIST_NO_PLAYABLE_VIDEO", "Các video còn lại trong danh sách không phát được.") from exc

    def _advance_playlist(self, stream: RuntimeStream) -> bool:
        """Move to the next video; False when a single pass is over."""
        nxt = playlist.advance(stream.playlist_order, stream.playlist_position, stream.playlist_pass,
                               count=len(stream.config.playlist), mode=stream.config.playlist_order,
                               loop=not stream.config.playlist_once)
        if nxt is None:
            return False
        stream.playlist_order, stream.playlist_position, stream.playlist_pass = nxt
        stream.playlist_item_offset_us = 0
        stream.attempt_item_start_us = 0
        return True

    @serialized_stream
    async def _launch(self, stream: RuntimeStream, *, enforce_admission: bool = False) -> None:
        if not stream.session_id:
            stream.session_id = uuid.uuid4().hex
        if stream.process and stream.process.returncode is None:
            raise BusinessError("STREAM_PROCESS_EXISTS", "Livestream đã có tiến trình FFmpeg đang chạy.")
        try:
            # A playlist only needs its next video: missing ones are skipped in _prepare_for_launch.
            validate_config(stream.config, check_schedule_time=False, require_video=not stream.config.is_playlist)
            if not self.ffmpeg_path.is_file():
                raise ValidationError("FFMPEG_NOT_FOUND", "Không tìm thấy ffmpeg.exe.")
        except ValidationError as exc:
            self._clear_intent(stream)
            stream.status = "Error"
            await self._emit_state()
            await self._log(f"{stream.config.name}: {exc}", level="ERROR", category="lifecycle", stream=stream)
            await self._lifecycle(stream, "failed", reason=str(exc))
            raise BusinessError(exc.code, str(exc)) from exc

        if stream.deadline_task:
            stream.deadline_task.cancel()
            stream.deadline_task = None
        if stream.hard_end_at is not None and datetime.now() >= stream.hard_end_at:
            await self._complete_stream(stream, reason="Hết quỹ phục hồi trước khi kích hoạt attempt mới; thời lượng có thể chưa đủ.", degraded=True)
            return

        config = stream.config
        transition = stream.transition_pending
        stream.transition_pending = ""
        try:
            media, plan = await self._prepare_for_launch(stream)
        except MediaProbeError as exc:
            if exc.code in TRANSIENT_PROBE_CODES:
                await self._schedule_retry(stream, str(exc), error_class=exc.code)
                await self._emit_state()
                raise BusinessError(exc.code, str(exc)) from exc
            self._clear_intent(stream)
            stream.status = "Error"
            await self._emit_state()
            await self._log(f"{config.name}: {exc}", level="ERROR", category="technical", stream=stream)
            await self._lifecycle(stream, "failed", reason=str(exc))
            raise BusinessError(exc.code, str(exc)) from exc

        if enforce_admission:
            try:
                free_bytes = ensure_storage_capacity(self.data_root)
                memory, required = ensure_stream_capacity(media, plan)
            except (OSError, ResourceCapacityError) as exc:
                if isinstance(exc, ResourceCapacityError):
                    await self._log(f"{config.name}: {exc}", level="WARN", stream=stream)
                    raise BusinessError("RESOURCE_INSUFFICIENT", str(exc)) from exc
                # Không từ chối live chỉ vì Windows API tạm thời không trả số liệu.
                await self._log(f"{config.name}: chưa đọc được RAM VPS; tiếp tục với watchdog runtime.", level="WARN", category="technical", stream=stream)
            else:
                await self._log(
                    f"{config.name}: kiểm tra RAM đạt — trống {memory.available_bytes // MIB} MB, "
                    f"dự toán luồng {required // MIB} MB; ổ dữ liệu còn {free_bytes // MIB} MB.",
                    category="technical",
                    stream=stream,
                )

        if stream.session_attempts == 0:
            if config.is_playlist and stream.playlist_media:
                # The busiest video of the list decides whether the upload has headroom.
                heaviest = max((entry[1] for entry in stream.playlist_media.values()),
                               key=lambda item: item.source_bitrate_kbps or 0)
                await self._check_bandwidth(stream, heaviest)
            else:
                await self._check_bandwidth(stream, media)

        # `-t` luôn là media còn thiếu; watchdog hardEnd độc lập sẽ cưỡng chế dừng không muộn quá 50
        # giây khi VPS/mạng không thể theo realtime.
        remaining_duration: str | None = None
        seek_seconds = 0.0
        if config.once:
            self._initialize_media_target(stream)
            try:
                stream.attempt_source_frame, seek_seconds = await seek_point(
                    self.ffmpeg_path.with_name("ffprobe.exe" if self.ffmpeg_path.suffix.lower() == ".exe" else "ffprobe"),
                    Path(config.video), stream.once_source, stream.source_cursor_frame, stream.replay_surplus_us)
            except MediaProbeError as exc:
                await self._schedule_retry(stream, str(exc), permanent=exc.code not in TRANSIENT_PROBE_CODES, error_class=exc.code)
                raise BusinessError(exc.code, str(exc)) from exc
            stream.attempt_video_frames = 0
            stream.attempt_replay_us = (stream.once_source.position_us(stream.source_cursor_frame)
                                        - stream.once_source.position_us(stream.attempt_source_frame))
            stream.planned_end_at = datetime.now() + timedelta(microseconds=stream.once_source.duration_us - stream.once_source.position_us(stream.attempt_source_frame))
            if stream.hard_end_at is None:
                stream.hard_end_at = datetime.now() + timedelta(microseconds=stream.once_source.duration_us,
                                                               seconds=config.recovery_timeout_seconds)
        elif config.playlist_once:
            # One pass over the list ends at the end of its last video, never by a media total that
            # replays after a reconnect would inflate. Like single-file once it has its own recovery
            # budget: hard end = first launch + list duration + recovery timeout.
            self._initialize_media_target(stream)
            if stream.planned_end_at is None:
                stream.planned_end_at = datetime.now() + timedelta(microseconds=stream.requested_media_us or 0)
            if stream.hard_end_at is None:
                stream.hard_end_at = stream.planned_end_at + timedelta(seconds=config.recovery_timeout_seconds)
        elif not config.run247:
            self._initialize_media_target(stream)
            if stream.planned_end_at is None:
                stream.planned_end_at = datetime.now() + timedelta(microseconds=stream.requested_media_us or 0)
            if stream.hard_end_at is None:
                stream.hard_end_at = stream.planned_end_at + timedelta(seconds=late_budget_seconds(config))
            if datetime.now() >= stream.hard_end_at:
                await self._complete_stream(stream, reason="Hết quỹ phục hồi trước khi khởi chạy; thời lượng có thể chưa đủ.", degraded=True)
                return
            remaining_media_us = max(1, (stream.session_target_media_us or 0)
                                     - stream.session_media_sent_us - stream.slow_airtime_us)
            remaining_duration = self._duration_text(remaining_media_us / 1_000_000)

        once_options = {"playback_mode": "once", "seek_seconds": seek_seconds} if config.once else {}
        video_path = config.video
        if config.is_playlist:
            video_path = self._playlist_current_path(stream)
            start_us = await self._playlist_resume_us(stream, Path(video_path))
            # The recorded position itself stays: if this attempt never connects, the next one must resume
            # from the same place instead of stepping back another keyframe each time.
            stream.attempt_item_start_us = start_us
            stream.attempt_replay_us = stream.playlist_item_offset_us - start_us
            # Seek 1 ms past the keyframe so float rounding can never land on the GOP before it.
            once_options = {"loop": False, "seek_seconds": start_us / 1_000_000 + (0.001 if start_us else 0.0)}
        args = build_ffmpeg_args(
            media,
            plan,
            video_path=video_path,
            duration=remaining_duration,
            output_url=f"{self._ingest_base(stream)}/{config.stream_key}",
            **once_options,
        )
        # Phiên mới phải commit intent trước spawn. Lịch, retry và recovery đã có intent bền nên
        # không ghi lặp ở bước này.
        intent_exists = stream.config.uid in self.session_intents
        if self.session_store and (not intent_exists or config.once):
            try:
                self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
            except OSError as exc:
                await self._log(
                    f"{config.name}: không thể ghi trạng thái phục hồi trước khi chạy: {exc}",
                    level="ERROR",
                    category="lifecycle",
                    stream=stream,
                )
                raise BusinessError(
                    "SESSION_STATE_SAVE_FAILED",
                    "Không thể lưu trạng thái phục hồi; livestream chưa được khởi động để tránh phiên mồ côi.",
                ) from exc
        try:
            new_log = self._open_live_log(stream)
        except OSError as exc:
            if stream.session_started_at is not None:
                # A live in progress outlives a momentary disk problem; only a first start reports it as final.
                await self._schedule_retry(stream, f"Không thể tạo file log FFmpeg: {exc}")
                await self._emit_state()
                raise BusinessError("LOG_CREATE_FAILED", "Không thể tạo file log FFmpeg; hệ thống sẽ thử lại.") from exc
            self._clear_intent(stream)
            stream.status = "Error"
            stream.retry_at = None
            await self._emit_state()
            await self._log(f"{config.name}: không thể tạo file log: {exc}", level="ERROR", category="lifecycle", stream=stream)
            await self._lifecycle(stream, "failed", reason="Không thể tạo file log FFmpeg.")
            raise BusinessError("LOG_CREATE_FAILED", "Không thể tạo file log FFmpeg; hãy kiểm tra dung lượng và quyền ghi.") from exc
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
        try:
            spawn_task = asyncio.create_task(asyncio.create_subprocess_exec(
                str(self.ffmpeg_path),
                *args,
                cwd=str(Path(video_path).parent),
                # PIPE dành riêng cho lệnh `q` dừng mềm; renderer không bao giờ truy cập trực tiếp
                # pipe này.
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=flags,
            ))
            try:
                process = await asyncio.shield(spawn_task)
            except asyncio.CancelledError:
                # A canceled activation may already have created a child. Reap it
                # before releasing the stream lock, even before job assignment.
                try:
                    process = await spawn_task
                except Exception:
                    pass
                else:
                    await self._terminate_process(process)
                raise
        except OSError as exc:
            await self._schedule_retry(stream, f"Không thể tạo tiến trình FFmpeg: {exc}")
            await self._emit_state()
            raise BusinessError("FFMPEG_START_FAILED", f"Không thể chạy FFmpeg: {exc}") from exc
        try:
            self.process_job.assign(process.pid)
        except OSError as exc:
            # Windows refuses a process that has already exited: there is nothing left to protect and
            # the watcher below judges that exit like any other. One that still runs unprotected could
            # outlive the engine, so it is stopped and the launch retried, never the live given up.
            deadline = time.monotonic() + JOB_EXIT_GRACE_SECONDS
            while process.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if process.returncode is None:
                await self._terminate_process(process)
                await self._schedule_retry(stream, f"Không thể bảo vệ tiến trình FFmpeg: {exc}")
                await self._emit_state()
                raise BusinessError("FFMPEG_JOB_FAILED", f"Không thể bảo vệ tiến trình FFmpeg: {exc}") from exc

        stream.process = process
        stream.status = "Live"
        stream.stop_requested = False
        stream.target_start = None
        stream.retry_at = None
        stream.retry_at_monotonic = None
        stream.attempt_started_at = time.monotonic()
        if stream.session_started_at is None:
            stream.session_started_at = datetime.now()
            stream.session_started_monotonic = stream.attempt_started_at
        if transition != "next":
            stream.session_attempts += 1
        recovered = stream.recovering or stream.retry_count > 0
        # Started/recovered are only true once ingest accepts media (first progress), never at
        # spawn: an unreachable or rejecting server must not produce "live"/"recovered" alerts.
        stream.confirm_kind = "recovered" if recovered else "started"
        if transition:
            # Moving to the next playlist video or a speed reconnect is not a new start or a recovery.
            stream.confirm_kind = None
        stream.attempt_transition = transition
        if transition != "next":
            stream.pace = []  # a new connection starts its own measurement; a hand-over goes on
            stream.stats_at = None
        stream.attempt_media_origin_at = None
        stream.attempt_media_origin_us = 0
        stream.current_rate = None
        stream.lag_debt_seconds = 0.0
        stream.attempt_lag_us = 0
        stream.airtime_reached = False
        stream.debt_history = []
        stream.attempt_base_media_us = stream.session_media_sent_us
        stream.attempt_progress_ended = False
        if stream.planned_end_at is not None:
            nominal_remaining = max(0.0, (stream.planned_end_at - datetime.now()).total_seconds())
            stream.planned_end_monotonic = time.monotonic() + nominal_remaining
        else:
            stream.planned_end_monotonic = None
        if stream.hard_end_at is not None:
            remaining_seconds = max(0.0, (stream.hard_end_at - datetime.now()).total_seconds())
            stream.hard_end_monotonic = time.monotonic() + remaining_seconds
        else:
            stream.hard_end_monotonic = None
        if stream.hard_end_monotonic is not None:
            if stream.deadline_task:
                stream.deadline_task.cancel()
            stream.deadline_task = asyncio.create_task(self._watch_deadline(stream), name=f"deadline-{stream.id}")
        # Cập nhật planned-end là fail-open; checkpoint media tiếp theo sẽ tự thử lại, còn intent
        # nền vẫn đủ để recovery.
        checkpoint_warning = None
        try:
            self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
        except OSError as exc:
            stream.checkpoint_warning_emitted = True
            checkpoint_warning = str(exc)
        stream.last_progress_at = stream.attempt_started_at
        stream.last_output_us = -1
        stream.rate_window_started_at = stream.attempt_started_at
        stream.rate_window_started_media_us = stream.session_media_sent_us
        stream.slow_rate_samples = 0
        stream.watchdog_triggered = False
        stream.resource_guard_triggered = False
        stream.stderr_tail.clear()
        stream.log_task = asyncio.create_task(self._consume_logs(stream, process), name=f"log-{stream.id}")
        stream.progress_task = asyncio.create_task(self._consume_progress(stream, process), name=f"progress-{stream.id}")
        stream.health_task = asyncio.create_task(self._watch_health(stream, process), name=f"health-{stream.id}")
        stream.watch_task = asyncio.create_task(self._watch_process(stream, process), name=f"watch-{stream.id}")
        if checkpoint_warning is not None:
            await self._log(
                f"{config.name}: chưa cập nhật được trạng thái sau khi FFmpeg chạy: {checkpoint_warning}; "
                "intent phục hồi trước spawn vẫn được giữ.", level="WARN", category="technical",
                stream=stream,
            )
        await self._emit_state()
        server = "dự phòng" if stream.ingest_backup_active and config.backup_ingest else "chính"
        item_text = ""
        if config.is_playlist:
            item_text = (f" · video {stream.playlist_position + 1}/{len(config.playlist)}: {Path(video_path).name}"
                         + (f" từ {self._duration_text(stream.attempt_item_start_us / 1_000_000)[:8]}" if stream.attempt_item_start_us else ""))
        if stream.attempt_transition == "next":
            # A normal hand-over was announced when the last video ended; after a skip, say what really plays.
            if stream.playlist_skips:
                await self._log(f"{config.name}: phát tiếp trên server {server}{item_text}.", category="technical", stream=stream)
        else:
            await self._log(f"{config.name}: đang kết nối server {server} YouTube (lần thử {stream.session_attempts}){item_text}.",
                            category="technical", stream=stream)
        if new_log:
            await self._log(f"{config.name}: nhật ký của live này: logs/{Path(stream.log_file).name}", category="technical")
        if stream.session_target_media_us is not None and stream.attempt_transition != "next":
            # After an interruption the nominal end has passed by: count from now what is still to be sent.
            remaining = self._remaining_media_seconds(stream)
            ending = datetime.now() + timedelta(seconds=remaining) if math.isfinite(remaining) else stream.planned_end_at
            if ending and stream.hard_end_at:
                ending = min(ending, stream.hard_end_at)
            await self._log(
                f"{config.name}: kết thúc dự kiến {self._clock_text(ending)}; "
                f"muộn nhất {self._clock_text(stream.hard_end_at)}"
                + (f"; còn phải phát {clock(remaining * 1_000)}" if math.isfinite(remaining) else "") + ".",
                category="technical",
                stream=stream,
            )
        stream.recovering = False

    @staticmethod
    def _clock_text(moment: datetime | None) -> str:
        return moment.strftime("%H:%M:%S %d/%m") if moment else "-"

    async def _confirm_attempt(self, stream: RuntimeStream) -> None:
        """First media accepted by ingest: the attempt is really live (or recovered)."""
        kind, stream.confirm_kind = stream.confirm_kind, None
        if kind is None or stream.stop_requested or self.closing:
            return
        config = stream.config
        if kind == "recovered":
            if stream.outage_started_monotonic is not None:
                stream.last_recovery_downtime_ms = max(0, round((time.monotonic() - stream.outage_started_monotonic) * 1_000))
                stream.total_recovery_downtime_ms += stream.last_recovery_downtime_ms
            else:
                stream.last_recovery_downtime_ms = 0
            await self._log(
                f"{config.name}: đã phục hồi sau {stream.last_recovery_downtime_ms / 1_000:.1f} giây"
                + (f"; tổng {stream.retry_count} lần thử trong phiên." if stream.retry_count else "."),
                category="lifecycle",
                stream=stream,
            )
        else:
            if config.playlist_once:
                mode_text = f"— phát một lượt danh sách {len(config.playlist)} video"
            elif config.once:
                mode_text = "— phát một lượt đến hết video"
            elif config.run247:
                mode_text = "— chạy liên tục 24/7"
            else:
                mode_text = f"— phát đủ {config.duration.split('.')[0]}"
            await self._log(f"{config.name}: đã lên sóng {mode_text}.", category="lifecycle", stream=stream)
        stream.outage_started_monotonic = None
        stream.outage_started_at = None
        await self._lifecycle(stream, kind)

    async def _watch_deadline(self, stream: RuntimeStream) -> None:
        deadline = stream.hard_end_monotonic
        if deadline is None:
            return
        # Bắt đầu shutdown trước hardEnd 5 giây. q được tối đa 3 giây,
        # terminate 1 giây, kill là lớp cuối; nhờ đó process không sống quá hardEnd.
        remaining = deadline - (0 if stream.config.once else HARD_STOP_RESERVE_SECONDS) - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)
        if stream.stop_requested or self.closing or stream.hard_end_monotonic != deadline:
            return
        # Media target xử lý kết thúc bình thường; hardEnd chỉ là cầu dao cuối (hết quỹ phục hồi).
        stream.deadline_reached = True
        process = stream.process
        if process and process.returncode is None:
            await self._log(
                f"{stream.config.name}: đã hết giới hạn phục hồi; đang dừng mềm FFmpeg.",
                level="WARN",
                category="lifecycle",
                stream=stream,
            )
            await self._terminate_process(
                process,
                graceful_timeout=DEADLINE_GRACEFUL_STOP_SECONDS,
                terminate_timeout=DEADLINE_TERMINATE_STOP_SECONDS,
            )
            return
        await self._complete_stream(
            stream,
            reason="Đã tới trần dừng trong lúc chờ phục hồi; media có thể chưa đủ do VPS/mạng.",
            degraded=True,
        )

    def _ingest_base(self, stream: RuntimeStream) -> str:
        if stream.config.backup_ingest and stream.ingest_backup_active:
            return self.backup_ingest_server or RTMP_BACKUP_SERVER
        return self.ingest_server or RTMP_SERVER

    async def _track_ingest_failover(self, stream: RuntimeStream) -> None:
        """Switch ingest only when the current one cannot be reached at all, never on a mid-stream drop."""
        if not stream.config.backup_ingest or stream.last_error_class in NOT_INGEST_FAILURES:
            return
        if stream.last_output_us > 0:
            # The attempt reached YouTube and sent media: a drop, not an unreachable ingest.
            stream.ingest_connect_failures = 0
            return
        stream.ingest_connect_failures += 1
        if stream.ingest_connect_failures < INGEST_FAILOVER_AFTER:
            return
        lost = "server dự phòng" if stream.ingest_backup_active else "server chính"
        stream.ingest_backup_active = not stream.ingest_backup_active
        stream.ingest_connect_failures = 0
        target = "server dự phòng" if stream.ingest_backup_active else "server chính"
        await self._log(
            f"{stream.config.name}: không kết nối được {lost} YouTube sau {INGEST_FAILOVER_AFTER} lần thử liên tiếp; "
            f"chuyển sang {target}.",
            level="WARN",
            category="operations",
            stream=stream,
        )

    _is_permanent_ffmpeg_error = staticmethod(is_permanent_ffmpeg_error)
    _classify_ffmpeg_error = staticmethod(classify_ffmpeg_error)

    @serialized_stream
    async def _schedule_retry(
        self,
        stream: RuntimeStream,
        reason: str,
        *,
        permanent: bool = False,
        error_class: str | None = None,
    ) -> None:
        if stream.stop_requested or self.closing:
            stream.status = "Stopped"
            stream.retry_at = None
            return
        now = datetime.now()
        remaining_wall_seconds = (
            (stream.hard_end_at - now).total_seconds()
            if stream.hard_end_at is not None
            else None
        )
        if remaining_wall_seconds is not None and remaining_wall_seconds <= 0:
            if stream.config.once:
                permanent = True
                reason = "Hết giới hạn thời gian phục hồi; video chưa được xác nhận phát hết."
                error_class = "ONCE_RECOVERY_EXHAUSTED"
            else:
                await self._complete_stream(stream, reason="Hết quỹ phục hồi trong lúc chờ kết nối lại; thời lượng có thể chưa đủ.", degraded=True)
                return
        if permanent:
            stream.last_error_class = error_class or self._classify_ffmpeg_error(stream.stderr_tail, reason)
            stream.pending_terminal = ("failed", {"reason": reason, "error_class": stream.last_error_class})
            if stream.config.once and stream.once_source:
                self._persist_intent(stream, "failed", planned_end=stream.planned_end_at)
            else:
                self._clear_intent(stream)
            stream.pending_terminal = None
            stream.status = "Error"
            stream.retry_at = None
            stream.retry_at_monotonic = None
            if stream.deadline_task:
                if stream.deadline_task is not asyncio.current_task():
                    stream.deadline_task.cancel()
                stream.deadline_task = None
            await self._log(
                f"{stream.config.name}: lỗi không thể tự phục hồi; cần kiểm tra cấu hình. {reason}",
                level="ERROR",
                category="lifecycle",
                stream=stream,
            )
            await self._lifecycle(stream, "failed", reason=reason)
            return

        uptime = time.monotonic() - stream.attempt_started_at if stream.attempt_started_at is not None else 0
        if stream.outage_started_monotonic is None:
            stream.outage_started_monotonic = time.monotonic()
            stream.outage_started_at = datetime.now()
        stream.last_error_class = error_class or self._classify_ffmpeg_error(stream.stderr_tail, reason)
        await self._track_ingest_failover(stream)
        stream.retry_count += 1
        stream.session_retries += 1
        stream.retry_streak = 1 if uptime >= STABLE_ATTEMPT_SECONDS else stream.retry_streak + 1
        base_delay = RETRY_DELAYS_SECONDS[min(stream.retry_streak - 1, len(RETRY_DELAYS_SECONDS) - 1)]
        # Jitter xác định theo stream/attempt tránh nhiều live reconnect cùng lúc,
        # đồng thời giữ unit test ổn định.
        jitter = ((stream.id * 17 + stream.retry_count * 13) % 100) / 100
        delay = base_delay + jitter
        stream.status = "Retrying"
        stream.session_had_recovery = True
        stream.retry_at = now + timedelta(seconds=delay)
        stream.retry_at_monotonic = time.monotonic() + delay
        if remaining_wall_seconds is not None:
            stream.hard_end_monotonic = time.monotonic() + max(0.0, remaining_wall_seconds)
            if stream.deadline_task:
                stream.deadline_task.cancel()
            stream.deadline_task = asyncio.create_task(self._watch_deadline(stream), name=f"deadline-{stream.id}")
            if delay >= remaining_wall_seconds:
                stream.retry_at = stream.hard_end_at
                stream.retry_at_monotonic = stream.hard_end_monotonic
        self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
        await self._log(
            f"{stream.config.name}: mất luồng [{stream.last_error_class}] ({reason}); "
            f"thử lại lần {stream.retry_count} sau {delay:.1f} giây.",
            level="WARN",
            category="lifecycle",
            stream=stream,
        )
        await self._lifecycle(stream, "retrying", reason=reason)

    @serialized_stream
    async def _complete_stream(self, stream: RuntimeStream, *, reason: str = "", degraded: bool = False) -> None:
        if stream.status == "Ended":
            return
        if stream.config.once:
            if degraded:
                await self._schedule_retry(stream, "Video chưa phát hết trước giới hạn an toàn.", permanent=True,
                                           error_class="ONCE_RECOVERY_EXHAUSTED")
                await self._emit_state()
                return
            if not stream.once_eof_confirmed:
                raise BusinessError("ONCE_EOF_UNCONFIRMED", "Chưa xác nhận EOF, không thể báo hoàn thành.")
        stream.pending_terminal = ("completed", {"reason": reason, "degraded": degraded})
        if stream.config.once:
            self._persist_intent(stream, "completed", planned_end=stream.planned_end_at)
        else:
            self._clear_intent(stream)
        stream.pending_terminal = None
        if stream.deadline_task:
            current = asyncio.current_task()
            if stream.deadline_task is not current:
                stream.deadline_task.cancel()
            stream.deadline_task = None
        stream.status = "Ended"
        stream.retry_at = None
        stream.retry_at_monotonic = None
        stream.planned_end_monotonic = None
        stream.hard_end_monotonic = None
        hard_deadline_reached = stream.deadline_reached or degraded
        stream.deadline_reached = hard_deadline_reached
        await self._emit_state()
        target_us = stream.session_target_media_us
        await self._log(
            f"{stream.config.name}: "
            + ("đã kết thúc vì hết thời gian phục hồi" if hard_deadline_reached else "đã phát xong")
            + f"; lên sóng {clock(stream.on_air_us() / 1_000)}" + (f"/{clock(target_us / 1_000)}" if target_us else "")
            + f".{f' {reason}' if reason else ''}",
            level="WARN" if hard_deadline_reached else "INFO",
            category="lifecycle",
            stream=stream,
        )
        await self._emit_session_summary(stream, "completed_degraded" if hard_deadline_reached else "completed")
        await self._lifecycle(stream, "completed_degraded" if hard_deadline_reached else "completed", reason=reason)

    async def _watch_process(self, stream: RuntimeStream, process: asyncio.subprocess.Process) -> None:
        exit_code = await process.wait()
        if stream.process is not process:
            return
        if stream.health_task:
            stream.health_task.cancel()
        background_tasks = [task for task in (stream.log_task, stream.progress_task, stream.health_task) if task]
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        await self._finish_process(stream, process, exit_code)

    @serialized_stream
    async def _finish_process(self, stream: RuntimeStream, process: asyncio.subprocess.Process, exit_code: int) -> None:
        if stream.process is not process:
            return
        try:
            await self._judge_exit(stream, exit_code)
        except OSError as exc:
            # The state file could not be written (full disk, a scanner holding it). FFmpeg is gone, so a
            # stream left "Live" would never end; its verdict is kept and committed by the scheduler.
            # A retry has already been scheduled in memory and needs nothing more.
            stream.slow_reconnect_requested = False
            if stream.status == "Live" and stream.pending_terminal is not None:
                stream.status = "Finalizing"
            await self._log(f"{stream.config.name}: chưa ghi được trạng thái phiên: {exc}; hệ thống sẽ tự ghi lại.",
                            level="ERROR", category="operations", stream=stream)
            await self._emit_state()

    async def _judge_exit(self, stream: RuntimeStream, exit_code: int) -> None:
        stream.last_exit_code = exit_code
        stream.process = None
        stream.log_task = None
        stream.progress_task = None
        stream.health_task = None
        error_tail = list(stream.stderr_tail)
        self._bank_airtime(stream)
        if stream.deadline_task:
            stream.deadline_task.cancel()
            stream.deadline_task = None
        if stream.stop_requested or self.closing:
            stream.status = "Stopped"
            stream.retry_at = None
            await self._log(f"{stream.config.name}: " + (
                "đã dừng theo yêu cầu." if stream.stop_requested
                else "tạm ngắt vì engine đang tắt; live tự tiếp tục khi engine chạy lại."), category="lifecycle", stream=stream)
            # Dev hot-reload/engine supervisor không được báo sai là người dùng
            # đã bấm Dừng; recovery sau đó sẽ phát event recovered riêng.
            if stream.stop_requested:
                await self._emit_session_summary(stream, "stopped")
                await self._lifecycle(stream, "stopped")
        # progress=end + đủ media là hoàn tất chuẩn; chỉ hard deadline mới chấp nhận kết thúc
        # degraded và không retry.
        elif stream.airtime_reached:
            await self._complete_stream(
                stream, reason=f"Đã lên sóng đủ thời lượng theo thời gian thực; đường truyền chậm "
                               f"{stream.slow_airtime_us / 1_000_000:.0f} giây nên phần nội dung đó không phát thêm.")
        elif stream.slow_reconnect_requested and not self._session_due_to_end(stream):
            stream.slow_reconnect_requested = False
            await self._begin_transition(stream, "slow")
        elif stream.config.once:
            await self._finish_once(stream, exit_code, error_tail)
        elif stream.deadline_reached or (
            stream.hard_end_at is not None and datetime.now() >= stream.hard_end_at
        ):
            await self._complete_stream(
                stream,
                reason=f"FFmpeg đóng tại trần dừng với exit code {exit_code}; media có thể chưa đủ.",
                degraded=True,
            )
        elif (
            exit_code == 0
            and not stream.config.playlist_once
            and stream.attempt_progress_ended
            and stream.session_target_media_us is not None
            and stream.session_media_sent_us + stream.slow_airtime_us + MEDIA_COMPLETION_TOLERANCE_US
            >= stream.session_target_media_us
        ):
            await self._complete_stream(stream, reason="Đã gửi đủ thời lượng cần phát và đóng kết nối bình thường.")
        elif self._playlist_item_done(stream, exit_code):
            await self._next_playlist_item(stream)
        else:
            permanent = self._is_permanent_ffmpeg_error(error_tail, media_sent=stream.last_output_us > 0)
            if stream.resource_guard_triggered:
                reason = "resource guard phát hiện RAM FFmpeg vượt ngưỡng an toàn"
            elif stream.watchdog_triggered:
                reason = "watchdog phát hiện treo"
            else:
                # Windows shows negative codes unsigned: 4294957242 is -10054, connection reset.
                reason = f"FFmpeg exit code {exit_code - 2**32 if exit_code >= 2**31 else exit_code}"
            error_class = self._classify_ffmpeg_error(error_tail, reason)
            await self._schedule_retry(stream, reason, permanent=permanent, error_class=error_class)
        stream.slow_reconnect_requested = False
        if stream.status != "Ended":
            await self._emit_state()

    def _session_due_to_end(self, stream: RuntimeStream) -> bool:
        if stream.deadline_reached or (stream.hard_end_at is not None and datetime.now() >= stream.hard_end_at):
            return True
        if stream.config.once:
            source = stream.once_source
            return bool(source and stream.attempt_video_frames >= source.frame_count - stream.attempt_source_frame)
        if stream.config.playlist_once:
            return False
        return (stream.session_target_media_us is not None
                and stream.session_media_sent_us + stream.slow_airtime_us + MEDIA_COMPLETION_TOLERANCE_US
                >= stream.session_target_media_us)

    def _playlist_item_done(self, stream: RuntimeStream, exit_code: int) -> bool:
        if not stream.config.is_playlist or exit_code != 0 or not stream.attempt_progress_ended:
            return False
        if stream.watchdog_triggered or stream.resource_guard_triggered:
            return False
        entry = stream.playlist_media.get(self._playlist_current_path(stream))
        duration_us = round(entry[1].duration_seconds * 1_000_000) if entry else 0
        return playlist.item_finished(stream.playlist_item_offset_us, duration_us)

    async def _next_playlist_item(self, stream: RuntimeStream) -> None:
        finished = Path(self._playlist_current_path(stream)).name
        target = None if stream.config.playlist_once else stream.session_target_media_us
        if target is not None and stream.session_media_sent_us + stream.slow_airtime_us + 1_000_000 >= target:
            await self._complete_stream(stream, reason="Đã phát đủ thời lượng ở cuối một video trong danh sách.")
            return
        if not self._advance_playlist(stream):
            await self._complete_stream(stream, reason="Đã phát hết một lượt danh sách video.")
            return
        stream.playlist_skips = 0
        stream.hand_overs += 1
        # A video played to its end proves the link: short videos never reach STABLE_ATTEMPT_SECONDS, and
        # without this their back-off would climb to 60 s over hours of unrelated short outages.
        stream.retry_streak = 0
        count = len(stream.config.playlist)
        upcoming = Path(self._playlist_current_path(stream)).name
        pass_text = f" (lượt {stream.playlist_pass + 1})" if stream.playlist_position == 0 and stream.playlist_pass else ""
        await self._log(f"{stream.config.name}: xong {finished}; chuyển sang video {stream.playlist_position + 1}/{count}: "
                        f"{upcoming}{pass_text}.", category="operations", stream=stream)
        await self._begin_transition(stream, "next")

    async def _playlist_resume_us(self, stream: RuntimeStream, path: Path) -> int:
        """Where to (re)start the current video: its real keyframe just before the recorded position.

        A single pass must last as long as its videos, so once replays have added up it may take the
        keyframe just after instead (`balanced_resume_us`). Timed lives end on media sent: always before.
        """
        offset = stream.playlist_item_offset_us
        target = playlist.resume_point_us(offset)
        if target <= 0:
            return 0
        ffprobe = self.ffmpeg_path.with_name("ffprobe.exe" if self.ffmpeg_path.suffix.lower() == ".exe" else "ffprobe")
        try:
            before = await keyframe_at_or_before_us(ffprobe, path, target)
            if not stream.config.playlist_once or stream.replay_surplus_us + offset - before <= REPLAY_LIMIT_US:
                return before
            try:
                after = await next_keyframe_us(ffprobe, path, offset)
            except MediaProbeError:
                return before
            return balanced_resume_us(offset, before, after, stream.replay_surplus_us)
        except MediaProbeError:
            # Unknown GOP: keep the wide margin (replay a few seconds) rather than risk a skip.
            return playlist.resume_point_us(offset, playlist.FALLBACK_REWIND_US)

    async def _begin_transition(self, stream: RuntimeStream, kind: str) -> None:
        """Relaunch right away without counting a failure: next playlist video or a speed reconnect."""
        stream.transition_pending = kind
        stream.transition_started_monotonic = time.monotonic()
        stream.status = "Live"
        stream.retry_at = None
        stream.retry_at_monotonic = None
        try:
            self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
        except OSError as exc:
            await self._log(f"{stream.config.name}: chưa lưu được vị trí danh sách: {exc}", level="WARN", category="technical", stream=stream)

    async def _extend_deadlines(self, stream: RuntimeStream, seconds: float) -> None:
        """A playlist hand-over gap moves the nominal end; the recovery budget of a timed live absorbs it.

        A timed live completes on media actually sent, so hand-over silence is simply played later; its
        hard end (planned end + recovery budget) stays put and only stops a live that cannot recover.
        A playlist single pass moves its hard end by the gap, as its budget is meant for outages only.
        """
        if seconds <= 0:
            return
        delta = timedelta(seconds=seconds)
        stream.playlist_gap_seconds += seconds
        if stream.planned_end_at is not None:
            stream.planned_end_at += delta
            if stream.hard_end_at is not None and not stream.config.playlist_once:
                stream.planned_end_at = min(stream.planned_end_at, stream.hard_end_at)
        if stream.planned_end_monotonic is not None:
            stream.planned_end_monotonic += seconds
            if stream.hard_end_monotonic is not None and not stream.config.playlist_once:
                stream.planned_end_monotonic = min(stream.planned_end_monotonic, stream.hard_end_monotonic)
        if not stream.config.playlist_once:
            try:
                self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
            except OSError:
                pass
            return
        if stream.hard_end_at is not None:
            stream.hard_end_at += delta
        if stream.hard_end_monotonic is not None:
            stream.hard_end_monotonic += seconds
            if stream.deadline_task:
                stream.deadline_task.cancel()
            stream.deadline_task = asyncio.create_task(self._watch_deadline(stream), name=f"deadline-{stream.id}")
        try:
            self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
        except OSError:
            pass

    async def _finish_once(self, stream: RuntimeStream, exit_code: int, error_tail: list[str]) -> None:
        source = stream.once_source
        reached_eof = bool(source and stream.attempt_video_frames >= source.frame_count - stream.attempt_source_frame)
        expired = stream.deadline_reached or (stream.hard_end_at is not None and datetime.now() >= stream.hard_end_at)
        clean = exit_code == 0 and stream.attempt_progress_ended and reached_eof
        if clean and not expired and not stream.watchdog_triggered and not stream.resource_guard_triggered:
            stream.once_eof_confirmed = True
            stream.source_cursor_frame = source.frame_count
            try:
                await self._complete_stream(stream, reason="FFmpeg đã đọc một lượt đến cuối video và đóng đầu ra bình thường.")
            except OSError:
                stream.status = "Finalizing"
                await self._log(f"{stream.config.name}: video đã hết; đang chờ ghi xác nhận hoàn thành, không phát lại nguồn.",
                                level="ERROR", category="operations", stream=stream)
            return
        permanent = expired or exit_code == 0 or self._is_permanent_ffmpeg_error(
            error_tail, media_sent=stream.last_output_us > 0, strict_decode=True)
        reason = "Video kết thúc sớm hoặc lỗi đọc nguồn." if exit_code == 0 else f"FFmpeg exit code {exit_code}"
        await self._schedule_retry(stream, reason, permanent=permanent,
                                   error_class="ONCE_RECOVERY_EXHAUSTED" if expired else "ONCE_PREMATURE_EOF" if exit_code == 0 else None)

    @serialized_stream
    async def _finalize_once(self, stream: RuntimeStream) -> None:
        """Commit the verdict of a session whose state file could not be written when it ended."""
        if stream.status != "Finalizing":
            return
        kind, details = stream.pending_terminal or ("completed", {"reason": "Đã ghi xác nhận phát hết video."})
        if kind == "failed":
            await self._schedule_retry(stream, details["reason"], permanent=True, error_class=details["error_class"])
            await self._emit_state()
        else:
            await self._complete_stream(stream, **details)

    async def stop(self, stream_id: int) -> None:
        activation = self.activation_tasks.get(stream_id)
        if activation is not None and activation is not asyncio.current_task():
            activation.cancel()
            await asyncio.gather(activation, return_exceptions=True)
        await self._stop(stream_id)

    @serialized_stream
    async def _stop(self, stream_id: int) -> None:
        stream = self._get(stream_id)
        # Chỉ Live/Waiting/Retrying có stop transition hợp lệ; Stopping bị khóa để tránh lặp
        # terminate trong race window.
        if stream.status not in {"Live", "Waiting", "Retrying", "Finalizing"}:
            raise BusinessError("STOP_NOT_ALLOWED", "Livestream hiện không chạy hoặc không có lịch đang chờ để dừng.")
        # Commit STOPPED trước khi kill process để không có cửa sổ race khiến supervisor khôi phục
        # phiên người dùng đã dừng.
        if stream.config.once and stream.once_source:
            self._persist_intent(stream, "stopped", planned_end=stream.planned_end_at)
        else:
            self._clear_intent(stream)
        stream.stop_requested = True
        stream.planned_end_at = None
        stream.planned_end_monotonic = None
        stream.hard_end_at = None
        stream.hard_end_monotonic = None
        stream.deadline_reached = False
        if stream.deadline_task:
            stream.deadline_task.cancel()
            stream.deadline_task = None
        stream.retry_count = 0
        stream.retry_streak = 0
        stream.transition_pending = ""
        stream.pending_terminal = None
        stream.slow_reconnect_requested = False
        if stream.status == "Waiting":
            stream.status = "Stopped"
            stream.target_start = None
            await self._emit_state()
            await self._log(f"{stream.config.name}: đã hủy lịch.", category="lifecycle", stream=stream)
            await self._lifecycle(stream, "cancelled")
            return
        if stream.status == "Retrying":
            stream.status = "Stopped"
            stream.retry_at = None
            stream.retry_at_monotonic = None
            await self._emit_state()
            await self._log(f"{stream.config.name}: đã hủy thử lại.", category="lifecycle", stream=stream)
            await self._emit_session_summary(stream, "stopped")
            await self._lifecycle(stream, "stopped", reason="Người dùng dừng trong lúc hệ thống đang tự thử lại.")
            return
        if stream.process and stream.process.returncode is None:
            stream.status = "Stopping"
            await self._emit_state()
            await self._log(f"{stream.config.name}: đang dừng...", stream=stream)
            await self._terminate_process(stream.process)
            return
        stream.status = "Stopped"
        await self._emit_state()
        await self._log(f"{stream.config.name}: hiện không chạy.", category="lifecycle")
        await self._lifecycle(stream, "stopped")

    @staticmethod
    async def _terminate_process(
        process: asyncio.subprocess.Process,
        *,
        graceful_timeout: float = GRACEFUL_STOP_SECONDS,
        terminate_timeout: float = TERMINATE_STOP_SECONDS,
    ) -> None:
        if process.returncode is not None:
            return
        # `q` -> terminate -> kill theo ba tầng. Mỗi tầng có timeout hữu hạn nên dừng mềm không thể
        # làm supervisor treo.
        graceful_requested = False
        try:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.write(b"q\n")
                await process.stdin.drain()
                graceful_requested = True
            if graceful_requested:
                await asyncio.wait_for(process.wait(), timeout=graceful_timeout)
                return
        except (BrokenPipeError, ConnectionResetError, ProcessLookupError, OSError):
            if process.returncode is not None:
                return
        except asyncio.TimeoutError:
            pass
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=terminate_timeout)
            return
        except ProcessLookupError:
            return
        except (OSError, asyncio.TimeoutError):
            if process.returncode is None:
                process.kill()
                await asyncio.gather(process.wait(), return_exceptions=True)

    async def _scheduler(self) -> None:
        while not self.closing:
            now = datetime.now()
            monotonic_now = time.monotonic()
            for stream in list(self.streams.values()):
                if stream.id in self.activation_tasks or monotonic_now < self.activation_not_before.get(stream.id, 0):
                    continue
                if stream.status == "Finalizing":
                    task = asyncio.create_task(self._finalize_once(stream), name=f"finalize-{stream.id}")
                    self.activation_tasks[stream.id] = task
                    task.add_done_callback(lambda completed, stream_id=stream.id: self._activation_finished(stream_id, completed))
                    continue
                message = None
                if stream.status == "Waiting" and stream.target_start and now >= stream.target_start:
                    message = "đã đến giờ lên lịch"
                elif (
                    stream.status == "Retrying"
                    and stream.retry_at_monotonic is not None
                    and monotonic_now >= stream.retry_at_monotonic
                ):
                    message = "đang thử lại"
                elif stream.status == "Live" and stream.transition_pending and stream.process is None:
                    message = TRANSITION_MESSAGES.get(stream.transition_pending, "đang nối lại")
                if message:
                    task = asyncio.create_task(self._activate_due(stream, message), name=f"activate-{stream.id}")
                    self.activation_tasks[stream.id] = task
                    task.add_done_callback(lambda completed, stream_id=stream.id: self._activation_finished(stream_id, completed))
            await asyncio.sleep(0.02)

    def _activation_finished(self, stream_id: int, task: asyncio.Task[None]) -> None:
        if self.activation_tasks.get(stream_id) is task:
            self.activation_tasks.pop(stream_id, None)
        if not task.cancelled() and task.exception() is not None and stream_id in self.streams:
            self.activation_not_before[stream_id] = time.monotonic() + ACTIVATION_RETRY_SECONDS
            logging.getLogger("streaming-engine").error("Activation failed stream=%s type=%s", stream_id, type(task.exception()).__name__)

    @serialized_stream
    async def _activate_due(self, stream: RuntimeStream, message: str) -> None:
        transition = message in TRANSITION_MESSAGES.values()
        expected = "Live" if transition else "Retrying" if message == "đang thử lại" else "Waiting"
        if self.closing or stream.stop_requested or stream.status != expected:
            return
        if transition and (not stream.transition_pending or stream.process is not None):
            return
        retry_at = stream.retry_at_monotonic
        try:
            if not transition:  # a hand-over or speed reconnect has already been announced
                await self._log(f"{stream.config.name}: {message}.", category="operations", stream=stream)
            await self._launch(stream, enforce_admission=not transition and message != "đang thử lại")
        except BusinessError as exc:
            if exc.code == "RESOURCE_INSUFFICIENT" or (
                    transition and stream.status == "Live" and stream.process is None and not stream.stop_requested):
                # A hand-over that could not launch must not leave a "Live" stream without FFmpeg.
                await self._schedule_retry(stream, str(exc))
                await self._emit_state()
            elif stream.status == expected and stream.retry_at_monotonic == retry_at:
                # Still due and nothing rescheduled it: without a pause the 20 ms tick would spin on it.
                self.activation_not_before[stream.id] = time.monotonic() + ACTIVATION_RETRY_SECONDS
            await self._log(f"{stream.config.name}: {exc}", level="ERROR", stream=stream)
        except Exception as exc:
            await self._retry_abandoned_launch(stream, exc)
            raise

    async def _retry_abandoned_launch(self, stream: RuntimeStream, exc: Exception) -> None:
        """An unexpected error must not leave a live that nothing will ever start again."""
        if stream.status == "Live" and stream.process is None and not stream.stop_requested and not self.closing:
            await self._schedule_retry(stream, f"Lỗi nội bộ khi khởi chạy ({type(exc).__name__})")
            await self._emit_state()

    async def close(self, *, preserve_sessions: bool = False) -> None:
        self.closing = True
        if self.scheduler_task:
            self.scheduler_task.cancel()
            await asyncio.gather(self.scheduler_task, return_exceptions=True)
        activations = list(self.activation_tasks.values())
        for task in activations:
            task.cancel()
        if activations:
            await asyncio.gather(*activations, return_exceptions=True)
        for task in (self.resource_task, self.speed_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        for stream in list(self.streams.values()):
            if stream.status not in {"Live", "Waiting", "Retrying"}:
                continue
            if preserve_sessions:
                if stream.process and stream.process.returncode is None:
                    await self._terminate_process(stream.process)
            else:
                await self.stop(stream.id)
        watch_tasks = [stream.watch_task for stream in self.streams.values() if stream.watch_task]
        if watch_tasks:
            await asyncio.gather(*watch_tasks, return_exceptions=True)
        try:
            if self.initialized:
                self._save()
        finally:
            for stream in self.streams.values():
                self._close_live_log(stream)
            self.process_job.close()


