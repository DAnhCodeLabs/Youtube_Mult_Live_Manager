"""Durable runtime intent: what must be running survives engine restarts (never process handles)."""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from . import playlist
from .models import RuntimeStream, duration_seconds
from .single_pass import SourceSnapshot
from .stream_errors import BusinessError


def _late_budget_seconds(config) -> float:
    """Single source of truth: read from the manager module at call time."""
    from . import manager
    return manager.late_budget_seconds(config)


class SessionRecoveryMixin:
    """Mixin of StreamManager; relies on its state and helpers."""

    def _persist_intent(
        self,
        stream: RuntimeStream,
        desired: str,
        *,
        target_start: datetime | None = None,
        planned_end: datetime | None = None,
    ) -> None:
        if not self.session_store:
            return
        candidate = dict(self.session_intents)
        candidate[stream.config.uid] = {
            "desired": desired,
            "sessionId": stream.session_id,
            "targetStart": target_start.isoformat() if target_start else None,
            "plannedEnd": planned_end.isoformat() if planned_end else None,
            "hardEnd": stream.hard_end_at.isoformat() if stream.hard_end_at else None,
            # Checkpoint media microsecond cho phép tiếp tục đúng phần còn thiếu mà không lưu stream
            # key hay process handle.
            "requestedMediaUs": stream.requested_media_us,
            "targetMediaUs": stream.session_target_media_us,
            "mediaSentUs": stream.session_media_sent_us,
            # Telemetry phục hồi cùng desired state; không chứa URL, video hay khóa luồng.
            "sessionStartedAt": stream.session_started_at.isoformat() if stream.session_started_at else None,
            "sessionAttempts": stream.session_attempts,
            "logFile": Path(stream.log_file).name if stream.log_file else None,
            "retryCount": stream.retry_count,
            "totalDowntimeMs": stream.total_recovery_downtime_ms,
            "lastErrorClass": stream.last_error_class or None,
            "outageStartedAt": stream.outage_started_at.isoformat() if stream.outage_started_at else None,
            "updatedAt": datetime.now().isoformat(),
            "playbackMode": stream.config.playback_mode,
            "sourceSnapshot": stream.once_source.to_record() if stream.once_source else None,
            "sourceCursorFrame": stream.source_cursor_frame,
            "replaySurplusUs": stream.replay_surplus_us,
            "slowAirtimeUs": stream.slow_airtime_us + stream.counted_lag_us(),
            "activationId": stream.activation_id,
            "requestedStartAt": stream.requested_start_at.isoformat() if stream.requested_start_at else None,
        }
        if stream.config.playlist:
            # Which video and how far into it: a restart resumes there instead of restarting the list.
            candidate[stream.config.uid].update({
                "playlistOrder": list(stream.playlist_order),
                "playlistPosition": stream.playlist_position,
                "playlistPass": stream.playlist_pass,
                "playlistOffsetUs": stream.playlist_item_offset_us,
            })
        self.session_store.save(candidate)
        self.session_intents = candidate

    def _clear_intent(self, stream: RuntimeStream) -> None:
        if not self.session_store or stream.config.uid not in self.session_intents:
            return
        candidate = dict(self.session_intents)
        candidate.pop(stream.config.uid)
        self.session_store.save(candidate)
        self.session_intents = candidate

    async def _restore_sessions(self) -> None:
        if not self.session_store or not self.session_intents:
            return
        now = datetime.now()
        recover: list[RuntimeStream] = []
        known_uids = {stream.config.uid for stream in self.streams.values()}
        stale_uids = set(self.session_intents) - known_uids
        upgraded_intents = False
        for uid in stale_uids:
            self.session_intents.pop(uid, None)
        for stream in self.streams.values():
            intent = self.session_intents.get(stream.config.uid)
            if intent and stream.config.once:
                try:
                    stream.once_source = SourceSnapshot.from_record(intent["sourceSnapshot"])
                    cursor = intent.get("sourceCursorFrame", 0)
                    if type(cursor) is not int or not 0 <= cursor <= stream.once_source.frame_count:
                        raise ValueError("Invalid source cursor")
                    if intent.get("desired") == "completed" and cursor != stream.once_source.frame_count:
                        raise ValueError("Completed source has an incomplete cursor")
                    stream.source_cursor_frame = cursor
                    stream.activation_id = str(intent.get("activationId") or "")
                    stream.requested_start_at = datetime.fromisoformat(intent["requestedStartAt"]) if intent.get("requestedStartAt") else None
                    if intent.get("desired") in {"completed", "stopped", "failed"}:
                        stream.session_id = str(intent.get("sessionId") or "")
                        stream.status = {"completed": "Ended", "stopped": "Stopped", "failed": "Error"}[intent["desired"]]
                        stream.last_error_class = str(intent.get("lastErrorClass") or "")[:64]
                        stream.once_eof_confirmed = intent["desired"] == "completed"
                        stream.requested_media_us = stream.once_source.duration_us
                        stream.session_target_media_us = stream.once_source.duration_us
                        continue
                except (KeyError, TypeError, ValueError):
                    self._clear_intent(stream)
                    stream.status = "Error"
                    continue
            if not intent or intent.get("desired") not in {"armed", "running"}:
                continue
            stream.session_id = str(intent.get("sessionId") or uuid.uuid4().hex)
            if not intent.get("sessionId"):
                intent["sessionId"] = stream.session_id
                upgraded_intents = True
            try:
                target = datetime.fromisoformat(intent["targetStart"]) if intent.get("targetStart") else None
                planned_end = datetime.fromisoformat(intent["plannedEnd"]) if intent.get("plannedEnd") else None
                hard_end = datetime.fromisoformat(intent["hardEnd"]) if intent.get("hardEnd") else None
            except (TypeError, ValueError):
                self._clear_intent(stream)
                continue
            target_media_value = intent.get("targetMediaUs")
            try:
                stream.requested_media_us = int(intent["requestedMediaUs"]) if intent.get("requestedMediaUs") else None
                stream.session_target_media_us = int(target_media_value) if target_media_value else None
                stream.session_media_sent_us = max(0, int(intent.get("mediaSentUs") or 0))
                stream.session_attempts = max(0, int(intent.get("sessionAttempts") or 0))
                stream.retry_count = max(0, int(intent.get("retryCount") or 0))
                stream.session_retries = stream.retry_count
                stream.total_recovery_downtime_ms = max(0, int(intent.get("totalDowntimeMs") or 0))
            except (TypeError, ValueError):
                self._clear_intent(stream)
                continue
            self._restore_live_log(stream, intent.get("logFile"))
            try:
                stream.requested_start_at = datetime.fromisoformat(intent["requestedStartAt"]) if intent.get("requestedStartAt") else None
            except (TypeError, ValueError):
                stream.requested_start_at = None
            surplus = intent.get("replaySurplusUs")
            stream.replay_surplus_us = surplus if type(surplus) is int else 0
            slow_airtime = intent.get("slowAirtimeUs")
            stream.slow_airtime_us = max(0, slow_airtime) if type(slow_airtime) is int else 0
            stream.last_error_class = str(intent.get("lastErrorClass") or "")[:64]
            if stream.config.playlist:
                self._restore_playlist_position(stream, intent)
            try:
                stream.outage_started_at = (
                    datetime.fromisoformat(str(intent["outageStartedAt"]))
                    if intent.get("outageStartedAt")
                    else None
                )
            except (TypeError, ValueError):
                stream.outage_started_at = None
            if stream.outage_started_at is None and intent.get("desired") == "running" and intent.get("sessionStartedAt"):
                # Off air since the last checkpoint (every ~2 s of media), not since the engine came back.
                try:
                    stream.outage_started_at = datetime.fromisoformat(str(intent["updatedAt"]))
                except (KeyError, TypeError, ValueError):
                    pass
            try:
                stream.session_started_at = (
                    datetime.fromisoformat(str(intent["sessionStartedAt"]))
                    if intent.get("sessionStartedAt")
                    else None
                )
            except (TypeError, ValueError):
                stream.session_started_at = None
            if stream.session_started_at is not None:
                elapsed = max(0.0, (now - stream.session_started_at).total_seconds())
                stream.session_started_monotonic = time.monotonic() - elapsed
            # plannedEnd là giờ kết thúc danh nghĩa; hardEnd = plannedEnd + quỹ phục hồi, bất biến qua
            # crash/retry (gián đoạn được phát bù trong quỹ này).
            if not stream.config.run247 and not stream.config.once and stream.session_target_media_us is None:
                configured_seconds = duration_seconds(stream.config.duration)
                if configured_seconds is None:
                    self._clear_intent(stream)
                    continue
                stream.requested_media_us = round(configured_seconds * 1_000_000)
                stream.session_target_media_us = stream.requested_media_us
                upgraded_intents = True
            stream.last_checkpoint_media_us = stream.session_media_sent_us
            if not stream.config.run247 and not stream.config.once and planned_end is None:
                anchor = target if intent.get("desired") == "armed" and target else now
                planned_end = anchor + timedelta(microseconds=stream.requested_media_us or 0)
                intent["plannedEnd"] = planned_end.isoformat()
                upgraded_intents = True
            if not stream.config.run247 and not stream.config.once and hard_end is None and planned_end is not None:
                hard_end = planned_end + timedelta(seconds=_late_budget_seconds(stream.config))
                intent["hardEnd"] = hard_end.isoformat()
                upgraded_intents = True
            stream.planned_end_at = None if stream.config.run247 else planned_end
            stream.hard_end_at = None if stream.config.run247 else hard_end
            if stream.hard_end_at is not None and stream.hard_end_at <= now:
                stream.status = "Error" if stream.config.once else "Ended"
                if stream.config.once:
                    stream.last_error_class = "ONCE_RECOVERY_EXHAUSTED"
                    self._persist_intent(stream, "failed", planned_end=stream.planned_end_at)
                else:
                    self._clear_intent(stream)
                # It ended while the engine was off: without this the operator would never be told.
                stream.log_resumed = True
                reason = "Đã quá thời hạn phục hồi trong lúc engine không chạy; live không được phát tiếp."
                await self._log(f"{stream.config.name}: {reason}", level="ERROR", category="lifecycle", stream=stream)
                await self._lifecycle(stream, "failed" if stream.config.once else "completed_degraded", reason=reason)
                continue
            if intent.get("desired") == "armed" and target and target > now:
                stream.status = "Waiting"
                stream.target_start = target
                continue
            recover.append(stream)
        if (stale_uids or upgraded_intents) and self.session_store:
            self.session_store.save(self.session_intents)
        if recover:
            await asyncio.gather(*(self._recover_stream(stream) for stream in recover), return_exceptions=True)

    @staticmethod
    def _restore_playlist_position(stream: RuntimeStream, intent: dict) -> None:
        count = len(stream.config.playlist)
        order = intent.get("playlistOrder")
        position = intent.get("playlistPosition")
        offset = intent.get("playlistOffsetUs")
        if not playlist.valid_order(order, count) or type(position) is not int or not 0 <= position < count:
            # The list was edited or the record is damaged: start the list over, never guess.
            stream.playlist_order, stream.playlist_position, stream.playlist_pass = [], 0, 0
            stream.playlist_item_offset_us = 0
            return
        stream.playlist_order = list(order)
        stream.playlist_position = position
        stream.playlist_pass = intent.get("playlistPass") if type(intent.get("playlistPass")) is int else 0
        stream.playlist_item_offset_us = offset if type(offset) is int and offset >= 0 else 0

    async def _recover_stream(self, stream: RuntimeStream) -> None:
        try:
            stream.recovering = True
            stream.log_resumed = True
            stream.session_had_recovery = True
            stream.last_error_class = "ENGINE_RESTART"
            if stream.outage_started_at is not None:
                outage_elapsed = max(0.0, (datetime.now() - stream.outage_started_at).total_seconds())
                stream.outage_started_monotonic = time.monotonic() - outage_elapsed
            else:
                stream.outage_started_monotonic = time.monotonic()
                stream.outage_started_at = datetime.now()
            await self._log(
                f"{stream.config.name}: đang tự khôi phục phiên live sau khi engine khởi động lại.",
                level="WARN",
                category="lifecycle",
                stream=stream,
            )
            await self._launch(stream)
        except BusinessError as exc:
            await self._log(f"{stream.config.name}: khôi phục thất bại: {exc}", level="ERROR", category="lifecycle", stream=stream)
        except Exception as exc:
            # Right after a reboot anything can be briefly unavailable; the live must not be forgotten.
            if stream.process is None and not self.closing:
                await self._schedule_retry(stream, f"Lỗi nội bộ khi khôi phục ({type(exc).__name__})")
                await self._emit_state()
