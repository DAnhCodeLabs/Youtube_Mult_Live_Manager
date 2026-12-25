"""Slow-ingest protection, layers 2-4 (layer 1 is FFmpeg's bounded `-readrate_catchup`).

Layer 2 measures each live attempt's *lag debt*: real time elapsed since its first accepted media
minus the media actually sent. Viewers buffer when it grows; a timed session ends late by it.
Layer 3 diagnoses the cause before acting: the machine's uplink (several lives slow together or the
declared capacity exceeded) or the machine itself (CPU/RAM) cannot be fixed by reconnecting, an
isolated slow connection can. Layer 4 reconnects only that isolated case, bounded by warm-up,
cooldown, an hourly budget, one reconnect at a time per machine and a quiet period near the end;
after repeated reconnects it moves to the backup ingest, then stops acting and asks for attention.
Reconnects resume the missing media through the normal launch path (no replay, no new session).
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import time
from datetime import datetime
from .models import RuntimeStream

SPEED_GUARD_INTERVAL_SECONDS = 10.0
WARMUP_SECONDS = 90.0
SLOW_DEBT_SECONDS = 15.0
SLOW_GROWTH_SECONDS = 5.0
GROWTH_WINDOW_SECONDS = 60.0
RECONNECT_DEBT_SECONDS = 30.0
# Debt that has not fallen at all for this long means layer 1 cannot repay it; waiting longer only
# makes the live end later than planned (the time is made up, but viewers wait through a slow stream).
STUCK_WINDOW_SECONDS = 120.0
RECOVERED_DEBT_SECONDS = 5.0
RECONNECT_COOLDOWN_SECONDS = 600.0
RECONNECT_BUDGET_PER_HOUR = 3
BACKUP_AFTER_RECONNECTS = 2
BACKUP_WINDOW_SECONDS = 1800.0
HOST_RECONNECT_SPACING_SECONDS = 60.0
MIN_REMAINING_SECONDS = 180.0
MIN_HARD_CAP_SECONDS = 120.0
SATURATION_SHARE = 0.6
CPU_BUSY_PERCENT = 90.0
PAUSE_SECONDS = 3600.0
HISTORY_SECONDS = STUCK_WINDOW_SECONDS + 60.0
# A slowdown must be seen on consecutive evaluations before an alert: one tick may show a single
# live crossing the threshold just before the others, which would misreport a shared uplink.
CONFIRM_TICKS = 2
REPAYING_MARGIN_SECONDS = 0.5


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

    def value(self) -> int:
        return (self.high << 32) | self.low


class CpuSampler:
    """System CPU busy percentage between two calls (Windows GetSystemTimes); None elsewhere."""

    def __init__(self) -> None:
        self.previous: tuple[int, int, int] | None = None

    def _read(self) -> tuple[int, int, int] | None:
        try:
            idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            return idle.value(), kernel.value(), user.value()
        except (AttributeError, OSError):
            return None

    def percent(self) -> float | None:
        current = self._read()
        previous, self.previous = self.previous, current
        if current is None or previous is None:
            return None
        idle = current[0] - previous[0]
        total = (current[1] - previous[1]) + (current[2] - previous[2])  # kernel time includes idle
        return None if total <= 0 else max(0.0, min(100.0, 100.0 * (1 - idle / total)))


def debt_at(history: list[tuple[float, float]], moment: float) -> float | None:
    """Debt recorded at or just before `moment` (None if history does not reach back that far)."""
    earlier = [debt for at, debt in history if at <= moment]
    return earlier[-1] if earlier else None


class SpeedGuardMixin:
    """Mixin of StreamManager; relies on its streams, settings, logging and termination helpers."""

    last_slow_reconnect_at: float = 0.0
    uplink_alerted: bool = False

    async def _speed_guard(self) -> None:
        cpu = CpuSampler()
        cpu.percent()
        while not self.closing:
            await asyncio.sleep(SPEED_GUARD_INTERVAL_SECONDS)
            try:
                await self._evaluate_speed(cpu.percent(), time.monotonic())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The guard must never become a reason for the engine to stop.
                logging.getLogger("streaming-engine").error("Speed guard error type=%s", type(exc).__name__)

    @staticmethod
    def _lag_debt(stream: RuntimeStream, now: float) -> float | None:
        if stream.status != "Live" or stream.process is None or stream.attempt_media_origin_at is None:
            return None
        media_seconds = max(0, stream.last_output_us - stream.attempt_media_origin_us) / 1_000_000
        return max(0.0, (now - stream.attempt_media_origin_at) - media_seconds)

    @staticmethod
    def _warmed(stream: RuntimeStream, now: float) -> bool:
        return stream.attempt_media_origin_at is not None and now - stream.attempt_media_origin_at >= WARMUP_SECONDS

    @staticmethod
    def _is_slow(stream: RuntimeStream, now: float) -> bool:
        """Behind real time and getting worse, or far behind and not being repaid (layer 1 failing)."""
        debt = stream.lag_debt_seconds
        earlier = debt_at(stream.debt_history, now - GROWTH_WINDOW_SECONDS)
        if debt < SLOW_DEBT_SECONDS or earlier is None:
            return False
        if debt - earlier >= SLOW_GROWTH_SECONDS:
            return True
        return debt >= RECONNECT_DEBT_SECONDS and debt > earlier - REPAYING_MARGIN_SECONDS

    @staticmethod
    def _is_stuck(stream: RuntimeStream, now: float) -> bool:
        """Behind for the whole window and never repaid: the debt stayed significant throughout and is at its peak."""
        if stream.lag_debt_seconds < RECONNECT_DEBT_SECONDS:
            return False
        if debt_at(stream.debt_history, now - STUCK_WINDOW_SECONDS) is None:
            return False
        window = [debt for at, debt in stream.debt_history if at >= now - STUCK_WINDOW_SECONDS]
        return min(window) >= SLOW_DEBT_SECONDS and stream.lag_debt_seconds >= max(window) - 1.0

    def _remaining_media_seconds(self, stream: RuntimeStream) -> float:
        if stream.config.once and stream.once_source:
            return (stream.once_source.duration_us - stream.once_source.position_us(stream.source_cursor_frame)) / 1_000_000
        if stream.config.playlist_once and stream.playlist_order:
            # What is left of this video plus every later video of the pass (unknown -> no limit).
            remaining_us = -stream.playlist_item_offset_us
            for index in stream.playlist_order[stream.playlist_position:]:
                entry = stream.playlist_media.get(stream.config.playlist[index])
                if entry is None:
                    return float("inf")
                remaining_us += round(entry[1].duration_seconds * 1_000_000)
            return remaining_us / 1_000_000
        if stream.session_target_media_us is None:
            return float("inf")
        return (stream.session_target_media_us - stream.session_media_sent_us - stream.slow_airtime_us) / 1_000_000

    def _reconnect_blocker(self, stream: RuntimeStream, now: float) -> str | None:
        if now < stream.slow_guard_paused_until:
            return "paused"
        if stream.slow_reconnects and now - stream.slow_reconnects[-1] < RECONNECT_COOLDOWN_SECONDS:
            return "cooldown"
        if self._remaining_media_seconds(stream) < MIN_REMAINING_SECONDS:
            return "near-end"
        if stream.hard_end_at is not None and (stream.hard_end_at - datetime.now()).total_seconds() < MIN_HARD_CAP_SECONDS:
            return "near-cap"
        if len([at for at in stream.slow_reconnects if now - at < 3600.0]) >= RECONNECT_BUDGET_PER_HOUR:
            return "budget"
        return None

    def _uplink_cause(self, flowing: list[RuntimeStream], slow: list[RuntimeStream]) -> str | None:
        if len(slow) >= 2 and len(slow) >= SATURATION_SHARE * len(flowing):
            return f"{len(slow)}/{len(flowing)} live trên máy cùng phát chậm"
        capacity = self.settings.upload_mbps if self.settings else None
        if slow and capacity and self.upload_kbps() > capacity * 1_000:
            return f"tổng upload ước tính {self.upload_kbps() / 1_000:.1f} Mbps vượt mức {capacity:g} Mbps đã khai báo"
        return None

    def _machine_cause(self, cpu_percent: float | None) -> str | None:
        if cpu_percent is not None and cpu_percent >= CPU_BUSY_PERCENT:
            return f"CPU máy đang ở {cpu_percent:.0f}%"
        if any("RAM" in key for key in self.resource_alerts):
            return "RAM máy đang thấp"
        return None

    async def _speed_log(self, message: str, kind: str, *, level: str = "WARN",
                         stream: RuntimeStream | None = None) -> None:
        await self._log(message, level=level, category="speed", kind=kind, stream=stream)

    async def _evaluate_speed(self, cpu_percent: float | None, now: float) -> None:
        mode = self.settings.speed_guard if self.settings else "auto"
        flowing: list[RuntimeStream] = []
        for stream in self.streams.values():
            debt = self._lag_debt(stream, now)
            if debt is None:
                continue
            stream.lag_debt_seconds = debt
            stream.debt_history.append((now, debt))
            stream.debt_history[:] = [(at, value) for at, value in stream.debt_history if now - at <= HISTORY_SECONDS]
            flowing.append(stream)
        if mode == "off" or not flowing:
            # Nothing live (or guard off): close any open episode without an all-clear message.
            for stream in flowing:
                stream.slow_alerted = False
            self.uplink_alerted = False
            return
        slow = [stream for stream in flowing if self._warmed(stream, now) and self._is_slow(stream, now)]
        for stream in flowing:
            stream.slow_ticks = stream.slow_ticks + 1 if stream in slow else 0
        uplink = self._uplink_cause(flowing, slow)
        machine = None if uplink else self._machine_cause(cpu_percent)

        if uplink and not self.uplink_alerted:
            self.uplink_alerted = True
            names = ", ".join(stream.config.name for stream in slow[:5]) + ("…" if len(slow) > 5 else "")
            await self._speed_log(
                f"Nhiều live phát chậm cùng lúc ({uplink} — {names}). Có thể do upload hoặc CPU của máy không đủ, hoặc "
                "video có bitrate cao hơn mức một kết nối tới YouTube gửi kịp. App không tự nối lại vì thường không "
                "giúp được. Hãy giảm bitrate video hoặc số live chạy cùng lúc.", "uplink")
            for stream in slow:
                stream.slow_alerted = True
                self._live_line(stream, "WARN", f"Phát chậm {stream.lag_debt_seconds:.0f} giây cùng lúc với live khác ({uplink}).")
        elif self.uplink_alerted and not slow and all(stream.lag_debt_seconds <= RECOVERED_DEBT_SECONDS for stream in flowing):
            # Same hysteresis as a single live: the all-clear waits until every live has caught up,
            # so one quiet evaluation in the middle of a congested period cannot flap the alert.
            self.uplink_alerted = False
            for stream in self.streams.values():
                if stream.slow_alerted:
                    self._live_line(stream, "INFO", "Đã hết phát chậm và bắt kịp thời gian thực.")
                stream.slow_alerted = False  # covered by the single all-clear below, also between two videos
            await self._speed_log("Các live đã hết phát chậm và bắt kịp thời gian thực.", "uplink_ok",
                                  level="INFO")

        for stream in flowing:
            # A live joining a shared slowdown is covered by that alert: no second, contradictory cause.
            if stream in slow and not uplink and not stream.slow_alerted and stream.slow_ticks >= CONFIRM_TICKS:
                stream.slow_alerted = True
                rate = f"{stream.current_rate:.2f}x, " if stream.current_rate is not None else ""
                if machine:
                    cause, action = f"máy đang quá tải ({machine})", "App không tự nối lại vì không giúp được; hãy giảm tải cho máy."
                else:
                    cause = "kết nối riêng của live này tới YouTube"
                    if mode != "auto":
                        action = "Chế độ chỉ cảnh báo đang bật nên app không tự nối lại."
                    elif self._reconnect_blocker(stream, now) in {"near-end", "near-cap", "paused", "budget"}:
                        # Never promise a reconnect that the limits rule out.
                        action = "App không tự nối lại lúc này (live sắp hết giờ hoặc đã nối lại nhiều lần); live vẫn tiếp tục."
                    else:
                        action = f"App sẽ tự nối lại nếu không cải thiện trong {STUCK_WINDOW_SECONDS / 60:g} phút."
                await self._speed_log(
                    f"{stream.config.name}: phát chậm ({rate}chậm {stream.lag_debt_seconds:.0f} giây so với thời gian thực). "
                    f"Có thể do {cause}. {action}", "slow", stream=stream)
            elif stream.slow_alerted and stream not in slow and stream.lag_debt_seconds <= RECOVERED_DEBT_SECONDS:
                stream.slow_alerted = False
                if not uplink and not self.uplink_alerted:
                    await self._speed_log(f"{stream.config.name}: tốc độ phát đã ổn định, đã bắt kịp thời gian thực.",
                                          "slow_recovered", level="INFO", stream=stream)

        if mode != "auto" or uplink or machine:
            return
        candidates = []
        for stream in slow:
            if stream.slow_ticks < CONFIRM_TICKS or not self._is_stuck(stream, now):
                continue
            blocker = self._reconnect_blocker(stream, now)
            if blocker == "budget":
                stream.slow_guard_paused_until = now + PAUSE_SECONDS
                await self._speed_log(
                    f"{stream.config.name}: đã tự nối lại {RECONNECT_BUDGET_PER_HOUR} lần trong 1 giờ mà vẫn phát chậm; "
                    "tạm ngừng tự xử lý 60 phút, live vẫn tiếp tục. Hãy kiểm tra đường truyền tới YouTube.",
                    "slow_exhausted", level="ERROR", stream=stream)
            elif blocker is None:
                candidates.append(stream)
        if not candidates or now - self.last_slow_reconnect_at < HOST_RECONNECT_SPACING_SECONDS:
            return
        await self._slow_reconnect(max(candidates, key=lambda item: item.lag_debt_seconds), now)

    async def _slow_reconnect(self, stream: RuntimeStream, now: float) -> None:
        process = stream.process
        if process is None or process.returncode is not None:
            return
        recent = [at for at in stream.slow_reconnects if now - at < BACKUP_WINDOW_SECONDS]
        backup_text = ""
        if len(recent) >= BACKUP_AFTER_RECONNECTS and stream.config.backup_ingest and not stream.ingest_backup_active:
            stream.ingest_backup_active = True
            backup_text = " Chuyển sang server dự phòng của YouTube vì nối lại trên server chính chưa cải thiện."
        stream.slow_reconnects.append(now)
        self.last_slow_reconnect_at = now
        stream.slow_reconnect_requested = True
        await self._speed_log(
            f"{stream.config.name}: tự nối lại vì phát chậm kéo dài (chậm {stream.lag_debt_seconds:.0f} giây, không "
            f"cải thiện trong {STUCK_WINDOW_SECONDS / 60:.0f} phút); phát tiếp đúng phần còn thiếu.{backup_text}",
            "slow_reconnect", stream=stream)
        await self._terminate_process(process)
