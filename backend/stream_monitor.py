"""Live FFmpeg session monitoring: progress/media clock, stderr, pacing, watchdog, bandwidth."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from .engine_settings import WARN_RATIO, session_kbps
from .models import RuntimeStream
from .resource_guard import RotatingBinaryLog, StoragePressureError
from .stream_errors import PACING_LOG_PATTERN


PROGRESS_STALL_SECONDS = 45.0
HEALTH_CHECK_INTERVAL_SECONDS = 2.0
# Position persisted every ~2 s of media: after a power loss or crash at most ~2 s are replayed.
MEDIA_CHECKPOINT_INTERVAL_US = 2_000_000
# While media flows, the UI gets a fresh state at most this often (one snapshot for all lives), so
# the "Đã phát" counter and progress bar move during a live, not only on status changes.
PROGRESS_STATE_INTERVAL_SECONDS = 2.0
MEDIA_RATE_WINDOW_SECONDS = 20.0
MEDIA_RATE_WARN_THRESHOLD = 0.90
MEDIA_RATE_RECOVER_THRESHOLD = 0.97
MEDIA_RATE_WARN_SAMPLES = 3
PACING_SUMMARY_SECONDS = 60.0
# On a slow connection FFmpeg needs about this long to send what it has queued after being told to stop.
AIRTIME_STOP_US = 2_000_000


class FfmpegMonitorMixin:
    """Mixin of StreamManager; relies on its state and helpers."""

    def upload_kbps(self, *, exclude: RuntimeStream | None = None) -> int:
        """Upload currently sent by sessions whose source bitrate is known."""
        return sum(
            session_kbps(getattr(other.prepared_media, "source_bitrate_kbps", 0))
            for other in self.streams.values()
            if other is not exclude and other.status in {"Live", "Retrying", "Finalizing"}
        )

    @staticmethod
    def _bank_airtime(stream: RuntimeStream) -> None:
        """An attempt ended: keep the lag it never repaid, and finish if the entered duration is on air."""
        if stream.slow_reconnect_requested and stream.attempt_media_origin_at is not None:
            # We closed a working connection: it stayed on air while FFmpeg sent its queue, 1-2 s after its last
            # report. (After a network failure the exit comes long after the connection died, so not then.)
            elapsed_us = round((time.monotonic() - stream.attempt_media_origin_at) * 1_000_000)
            media_us = max(0, stream.last_output_us - stream.attempt_media_origin_us)
            stream.attempt_lag_us = max(stream.attempt_lag_us, elapsed_us - media_us)
        stream.slow_airtime_us += stream.counted_lag_us()
        stream.attempt_lag_us = 0
        if stream.slow_airtime_us and stream.is_timed() and stream.on_air_us() >= stream.session_target_media_us:
            stream.airtime_reached = True

    def _track_airtime(self, stream: RuntimeStream, process: asyncio.subprocess.Process, output_us: int, now: float) -> None:
        """End a timed live when its real time on air reaches the entered duration.

        Measured on YouTube (2026-12-24): lives sent at 0.89x were 76 s longer than the media they sent,
        exactly their connected wall time. Sending the rest of the media would only overrun.
        """
        if stream.attempt_media_origin_at is None:
            return
        elapsed_us = round((now - stream.attempt_media_origin_at) * 1_000_000)
        stream.attempt_lag_us = max(0, elapsed_us - (output_us - stream.attempt_media_origin_us))
        if not stream.counted_lag_us() or stream.airtime_reached or stream.stop_requested or self.closing:
            return
        if stream.on_air_us() + AIRTIME_STOP_US >= stream.session_target_media_us:
            stream.airtime_reached = True
            stream.airtime_task = asyncio.create_task(self._terminate_process(process), name=f"airtime-{stream.id}")

    async def _check_bandwidth(self, stream: RuntimeStream, media: Any) -> None:
        """Warn (never block) when a new session would exceed the declared upload capacity."""
        capacity = self.settings.upload_mbps if self.settings else None
        own = session_kbps(getattr(media, "source_bitrate_kbps", 0))
        if not capacity or not own:
            return
        total = (own + self.upload_kbps(exclude=stream)) / 1_000
        if total <= capacity * WARN_RATIO:
            return
        state = "vượt" if total > capacity else "gần chạm"
        await self._log(
            f"{stream.config.name}: băng thông upload ước tính {total:.1f} Mbps {state} mức {capacity:g} Mbps "
            "đã khai báo cho máy; live có thể bị giật hoặc buffer.",
            level="WARN",
            category="operations",
        )

    async def _record_pacing(self, stream: RuntimeStream, lag_seconds: float) -> None:
        now = time.monotonic()
        if stream.pacing_window_started_at is None:
            stream.pacing_window_started_at = now
        stream.pacing_events += 1
        stream.pacing_lag_total_seconds += lag_seconds
        stream.pacing_max_lag_seconds = max(stream.pacing_max_lag_seconds, lag_seconds)
        stream.pacing_lag_ge3 += int(lag_seconds >= 3.0)
        stream.pacing_lag_ge5 += int(lag_seconds >= 5.0)
        stream.session_pacing_events += 1
        stream.session_pacing_max_lag_seconds = max(stream.session_pacing_max_lag_seconds, lag_seconds)
        stream.session_pacing_lag_ge3 += int(lag_seconds >= 3.0)
        stream.session_pacing_lag_ge5 += int(lag_seconds >= 5.0)
        if now - stream.pacing_window_started_at >= PACING_SUMMARY_SECONDS:
            await self._flush_pacing_summary(stream)

    async def _flush_pacing_summary(self, stream: RuntimeStream, *, force: bool = False) -> None:
        if stream.pacing_events <= 0:
            return
        elapsed = time.monotonic() - (stream.pacing_window_started_at or time.monotonic())
        if not force and elapsed < PACING_SUMMARY_SECONDS:
            return
        average = stream.pacing_lag_total_seconds / stream.pacing_events
        level = "WARN" if stream.pacing_max_lag_seconds >= 5.0 else "INFO"
        # Raw log vẫn giữ trong file FFmpeg; nhật ký vận hành chỉ nhận summary.
        await self._log(
            f"{stream.config.name}: pacing {stream.pacing_events} lần — trung bình {average:.2f}s, "
            f"cao nhất {stream.pacing_max_lag_seconds:.2f}s, vượt 3s: {stream.pacing_lag_ge3}, "
            f"vượt 5s: {stream.pacing_lag_ge5}.",
            level=level,
            category="technical",
        )
        stream.pacing_window_started_at = time.monotonic()
        stream.pacing_events = 0
        stream.pacing_lag_total_seconds = 0.0
        stream.pacing_max_lag_seconds = 0.0
        stream.pacing_lag_ge3 = 0
        stream.pacing_lag_ge5 = 0

    async def _consume_logs(self, stream: RuntimeStream, process: asyncio.subprocess.Process, path: Path) -> None:
        if process.stderr is None:
            return
        handle: RotatingBinaryLog | None = None
        try:
            handle = RotatingBinaryLog(path)
        except OSError as exc:
            # Không để lỗi log sau spawn làm pipe stderr đầy và treo livestream.
            await self._log(f"{stream.config.name}: mất khả năng ghi log FFmpeg: {exc}", level="ERROR")
        try:
            while line := await process.stderr.readline():
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    safe_text = text.replace(stream.config.stream_key, "***")
                    # Redact trước cả file và event; dữ liệu bí mật không còn đi qua bất kỳ log sink
                    # nào.
                    if handle:
                        try:
                            handle.write((safe_text + "\n").encode("utf-8", errors="replace"))
                        except (OSError, StoragePressureError) as exc:
                            handle.close()
                            handle = None
                            await self._log(f"{stream.config.name}: {exc}", level="WARN")
                    stream.stderr_tail.append(safe_text)
                    del stream.stderr_tail[:-40]
                    pacing_match = PACING_LOG_PATTERN.search(safe_text)
                    if pacing_match:
                        await self._record_pacing(stream, float(pacing_match.group(3)))
                    else:
                        await self._log(f"{stream.config.name}: {safe_text}", category="technical")
        finally:
            await self._flush_pacing_summary(stream, force=True)
            if handle:
                handle.close()

    async def _consume_progress(self, stream: RuntimeStream, process: asyncio.subprocess.Process) -> None:
        if process.stdout is None:
            return
        while line := await process.stdout.readline():
            text = line.decode("utf-8", errors="replace").strip()
            key, separator, value = text.partition("=")
            if not separator:
                continue
            if key == "progress" and value == "end":
                stream.attempt_progress_ended = True
                continue
            if key == "frame" and stream.config.once and stream.once_source:
                try:
                    frames = int(value)
                except ValueError:
                    continue
                stream.attempt_video_frames = max(stream.attempt_video_frames, frames)
                stream.source_cursor_frame = min(stream.once_source.frame_count, max(
                    stream.source_cursor_frame, stream.attempt_source_frame + stream.attempt_video_frames))
                continue
            if key not in {"out_time_us", "out_time_ms"}:
                continue
            try:
                output_us = int(value)
            except ValueError:
                continue
            if output_us > stream.last_output_us:
                stream.last_output_us = output_us
                if output_us > 0 and stream.attempt_media_origin_at is None:
                    # First media accepted by ingest: origin of this attempt's real-time schedule.
                    stream.attempt_media_origin_at = time.monotonic()
                    stream.attempt_media_origin_us = output_us
                    stream.replay_surplus_us += stream.attempt_replay_us
                    stream.attempt_replay_us = 0
                    if stream.attempt_transition == "next" and stream.transition_started_monotonic is not None:
                        # Only the silence counts: media already sent by the first progress report is not a gap.
                        await self._extend_deadlines(stream, time.monotonic() - stream.transition_started_monotonic
                                                     - output_us / 1_000_000)
                    stream.transition_started_monotonic = None
                if output_us > 0 and stream.confirm_kind is not None:
                    await self._confirm_attempt(stream)
                if stream.config.is_playlist:
                    stream.playlist_item_offset_us = max(stream.playlist_item_offset_us,
                                                         stream.attempt_item_start_us + output_us)
                now_monotonic = time.monotonic()
                stream.last_progress_at = now_monotonic
                # Cộng timeline của attempt vào session; max() chống duplicate/out-of-order và
                # checkpoint atomic giúp engine restart tiếp tục đúng lượng media còn thiếu.
                stream.session_media_sent_us = max(
                    stream.session_media_sent_us,
                    stream.attempt_base_media_us + output_us,
                )
                stream.record_pace(now_monotonic)
                self._track_airtime(stream, process, output_us, now_monotonic)
                if now_monotonic - getattr(self, "_progress_state_at", 0.0) >= PROGRESS_STATE_INTERVAL_SECONDS:
                    self._progress_state_at = now_monotonic
                    await self._emit_state()
                window_started = stream.rate_window_started_at
                if window_started is None:
                    stream.rate_window_started_at = now_monotonic
                    stream.rate_window_started_media_us = stream.session_media_sent_us
                elif now_monotonic - window_started >= MEDIA_RATE_WINDOW_SECONDS:
                    elapsed = max(0.001, now_monotonic - window_started)
                    media_delta = max(0, stream.session_media_sent_us - stream.rate_window_started_media_us)
                    media_rate = media_delta / 1_000_000 / elapsed
                    stream.current_rate = media_rate
                    stream.rate_window_started_at = now_monotonic
                    stream.rate_window_started_media_us = stream.session_media_sent_us
                    if media_rate < MEDIA_RATE_WARN_THRESHOLD:
                        stream.slow_rate_samples += 1
                        if stream.slow_rate_samples >= MEDIA_RATE_WARN_SAMPLES and not stream.slow_rate_alerted:
                            stream.slow_rate_alerted = True
                            await self._log(
                                f"{stream.config.name}: tốc độ media chỉ đạt {media_rate:.2f}x realtime; "
                                "hệ thống vẫn giữ trần dừng. Hãy dùng nguồn video có bitrate phù hợp với upload ổn định của VPS.",
                                level="WARN",
                                category="operations",
                            )
                    else:
                        stream.slow_rate_samples = 0
                        if stream.slow_rate_alerted and media_rate >= MEDIA_RATE_RECOVER_THRESHOLD:
                            stream.slow_rate_alerted = False
                            await self._log(
                                f"{stream.config.name}: tốc độ media đã phục hồi {media_rate:.2f}x realtime.",
                                category="operations",
                            )
                if (
                    self.session_store
                    and not stream.stop_requested
                    and not self.closing
                    and stream.status == "Live"
                    and stream.session_media_sent_us - stream.last_checkpoint_media_us >= MEDIA_CHECKPOINT_INTERVAL_US
                ):
                    try:
                        self._persist_intent(stream, "running", planned_end=stream.planned_end_at)
                    except OSError as exc:
                        if not stream.checkpoint_warning_emitted:
                            stream.checkpoint_warning_emitted = True
                            await self._log(
                                f"{stream.config.name}: chưa ghi được media checkpoint: {exc}; "
                                "livestream vẫn tiếp tục và hệ thống sẽ thử lại.",
                                level="WARN",
                                category="technical",
                            )
                    else:
                        stream.last_checkpoint_media_us = stream.session_media_sent_us
                        if stream.checkpoint_warning_emitted:
                            stream.checkpoint_warning_emitted = False
                            await self._log(
                                f"{stream.config.name}: media checkpoint đã ghi trở lại bình thường.",
                                category="technical",
                            )

    async def _watch_health(self, stream: RuntimeStream, process: asyncio.subprocess.Process) -> None:
        while process.returncode is None and stream.process is process and not stream.stop_requested and not self.closing:
            await asyncio.sleep(HEALTH_CHECK_INTERVAL_SECONDS)
            now = time.monotonic()
            if stream.status == "Live" and now - getattr(self, "_progress_state_at", 0.0) >= PROGRESS_STATE_INTERVAL_SECONDS:
                # Nothing reports progress while the connection hangs; the shown speed must still fall.
                self._progress_state_at = now
                await self._emit_state()
            last_progress = stream.last_progress_at
            if last_progress is None or time.monotonic() - last_progress <= PROGRESS_STALL_SECONDS:
                continue
            stream.watchdog_triggered = True
            await self._log(
                f"{stream.config.name}: FFmpeg không có tiến độ trong {int(PROGRESS_STALL_SECONDS)} giây; "
                "watchdog khởi động lại kết nối.",
                level="WARN",
                category="technical",
            )
            await self._terminate_process(process)
            return
