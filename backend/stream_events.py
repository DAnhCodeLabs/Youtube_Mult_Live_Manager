"""Operator-facing output of the manager: state broadcasts, logs, lifecycle events, session summaries."""
from __future__ import annotations

import time
import uuid
from datetime import datetime

from .live_log import RESULTS
from .models import RuntimeStream
from .stream_errors import RTMP_SECRET_PATTERN


MAX_STREAM_LOG_BYTES = 10 * 1024 * 1024
RETAINED_STREAM_LOG_BYTES = 4 * 1024 * 1024


class StreamEventsMixin:
    """Mixin of StreamManager; relies on its state and helpers."""

    def _sanitize_existing_stream_logs(self) -> None:
        if not self.log_dir.is_dir():
            return
        for path in self.log_dir.glob("*.log"):
            if path.name.casefold() == "application.log":
                continue
            try:
                size = path.stat().st_size
                if size > MAX_STREAM_LOG_BYTES:
                    # Chỉ seek/read phần đuôi cần giữ.
                    with path.open("rb") as source:
                        source.seek(max(0, size - RETAINED_STREAM_LOG_BYTES))
                        content = source.read(RETAINED_STREAM_LOG_BYTES)
                    newline = content.find(b"\n")
                    if newline >= 0:
                        content = content[newline + 1:]
                    original = b""
                else:
                    original = path.read_bytes()
                    content = original
                text = content.decode("utf-8", errors="replace")
                safe_text = RTMP_SECRET_PATTERN.sub(r"\1***", text)
                encoded = safe_text.encode("utf-8")
                if size > MAX_STREAM_LOG_BYTES or encoded != original:
                    path.write_bytes(encoded)
            except OSError:
                # Log maintenance không được ngăn backend/scheduler khởi động.
                continue

    async def _emit_session_summary(self, stream: RuntimeStream, outcome: str) -> None:
        if stream.session_summary_emitted or stream.session_started_at is None:
            return
        stream.session_summary_emitted = True
        wall_elapsed_ms = (
            max(0, round((time.monotonic() - stream.session_started_monotonic) * 1_000))
            if stream.session_started_monotonic is not None
            else None
        )
        requested_ms = stream.requested_media_us // 1_000 if stream.requested_media_us is not None else None
        # Một record tổng kết có đủ media, wall clock, retry, downtime và pacing để audit tự động.
        await self.emit(
            "session_summary",
            {
                "streamUid": stream.config.uid,
                "sessionId": stream.session_id,
                "name": stream.config.name,
                "outcome": outcome,
                "playbackMode": stream.config.playback_mode,
                "sourceDurationMs": stream.once_source.duration_us // 1_000 if stream.once_source else None,
                "sourcePositionMs": stream.once_source.position_us(stream.source_cursor_frame) // 1_000 if stream.once_source else None,
                "requestedStartAt": stream.requested_start_at.isoformat() if stream.requested_start_at else None,
                "run247": stream.config.run247,
                "startedAt": stream.session_started_at.isoformat(timespec="milliseconds"),
                "finishedAt": datetime.now().isoformat(timespec="milliseconds"),
                "requestedMs": requested_ms,
                "mediaTargetMs": stream.session_target_media_us // 1_000 if stream.session_target_media_us is not None else None,
                "mediaSentMs": stream.session_media_sent_us // 1_000,
                "slowAirtimeMs": stream.slow_airtime_us // 1_000,
                "wallElapsedMs": wall_elapsed_ms,
                "wallDeviationMs": self._wall_deviation_ms(stream, wall_elapsed_ms) if outcome.startswith("completed") else None,
                "attempts": stream.session_attempts,
                "retryCount": stream.session_retries,
                "totalDowntimeMs": stream.downtime_ms(time.monotonic()),
                "lastErrorClass": stream.last_error_class or None,
                "lastExitCode": stream.last_exit_code,
                "hardCapUsed": stream.deadline_reached,
                "pacingEvents": stream.session_pacing_events,
                "pacingMaxLagMs": round(stream.session_pacing_max_lag_seconds * 1_000),
                "pacingLagGe3": stream.session_pacing_lag_ge3,
                "pacingLagGe5": stream.session_pacing_lag_ge5,
            },
        )

    @staticmethod
    def _wall_deviation_ms(stream: RuntimeStream, wall_elapsed_ms: int | None) -> int | None:
        if wall_elapsed_ms is None or stream.requested_media_us is None:
            return None
        return wall_elapsed_ms - stream.requested_media_us // 1_000

    async def _emit_state(self) -> None:
        await self.emit("state", {"streams": self.snapshot()})

    async def _lifecycle(self, stream: RuntimeStream, event_type: str, *, reason: str = "") -> None:
        # Lifecycle contract chỉ chứa whitelist metadata; daemon định dạng/gửi bất đồng bộ nên không
        # thể làm nghẽn FFmpeg.
        if not stream.session_id:
            stream.session_id = uuid.uuid4().hex
        safe_reason = str(reason).replace(stream.config.stream_key, "***") if stream.config.stream_key else str(reason)
        safe_reason = RTMP_SECRET_PATTERN.sub(r"\1***", safe_reason).strip()[:300]
        wall_elapsed_ms = (
            max(0, round((time.monotonic() - stream.session_started_monotonic) * 1_000))
            if stream.session_started_monotonic is not None
            else None
        )
        # Against the requested length, and only once the live has ended: before that it is no deviation.
        ended = event_type in {"completed", "completed_degraded"}
        await self.emit(
            "lifecycle",
            {
                "type": event_type,
                "streamUid": stream.config.uid,
                "sessionId": stream.session_id,
                "name": stream.config.name,
                "status": stream.status,
                "occurredAt": datetime.now().isoformat(timespec="milliseconds"),
                "scheduleAt": stream.target_start.isoformat(timespec="seconds") if stream.target_start else None,
                "plannedEndAt": stream.planned_end_at.isoformat(timespec="milliseconds") if stream.planned_end_at else None,
                "hardEndAt": stream.hard_end_at.isoformat(timespec="milliseconds") if stream.hard_end_at else None,
                "run247": stream.config.run247,
                "duration": stream.config.duration,
                "playbackMode": stream.config.playback_mode,
                "sourceDurationMs": stream.once_source.duration_us // 1_000 if stream.once_source else None,
                "sourcePositionMs": stream.once_source.position_us(stream.source_cursor_frame) // 1_000 if stream.once_source else None,
                "requestedStartAt": stream.requested_start_at.isoformat() if stream.requested_start_at else None,
                "retryCount": stream.session_retries if event_type == "stopped" else stream.retry_count,
                "retryAt": stream.retry_at.isoformat(timespec="milliseconds") if stream.retry_at else None,
                "reason": safe_reason,
                "attempts": stream.session_attempts,
                "downtimeMs": stream.last_recovery_downtime_ms if event_type == "recovered" else None,
                "totalDowntimeMs": stream.total_recovery_downtime_ms,
                "errorClass": stream.last_error_class or None,
                "mediaSentMs": stream.on_air_us() // 1_000,
                "mediaTargetMs": stream.session_target_media_us // 1_000 if stream.session_target_media_us is not None else None,
                "wallElapsedMs": wall_elapsed_ms,
                "wallDeviationMs": self._wall_deviation_ms(stream, wall_elapsed_ms) if ended else None,
                "pacingMaxLagMs": round(stream.session_pacing_max_lag_seconds * 1_000),
                "pacingEvents": stream.session_pacing_events,
            },
        )

        if event_type in RESULTS:
            self._finish_live_log(stream, event_type, safe_reason)

    # Metadata tương thích ngược trên cùng event "log"; consumer cũ vẫn đọc được hai field ban đầu.
    async def _log(self, message: str, *, level: str = "INFO", category: str = "operations", kind: str = "",
                   stream: RuntimeStream | None = None) -> None:
        """Tell the operator; with `stream`, also write the line to that live's own file."""
        if stream is not None:
            self._live_line(stream, level, message)
            if stream.live_log_problem:
                problem, stream.live_log_problem = stream.live_log_problem, ""
                await self._log(f"{stream.config.name}: chưa ghi được nhật ký riêng của live: {problem}", level="WARN")
        payload = {
            "timestamp": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "category": category,
            "message": message,
        }
        if kind:
            # Machine-readable event type for notifications (e.g. speed protection states).
            payload["kind"] = kind
        await self.emit("log", payload)
