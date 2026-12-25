"""Engine-wide RAM and disk guard that runs independently of any client."""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

from .resource_guard import (
    DISK_EMERGENCY_BYTES,
    DISK_WARNING_BYTES,
    ENGINE_BREACH_SAMPLES,
    MEMORY_BREACH_SAMPLES,
    MIB,
    RESOURCE_SAMPLE_SECONDS,
    maintain_storage,
    process_memory,
    system_memory,
)


RESOURCE_TELEMETRY_SECONDS = 300.0


class ResourceMonitorMixin:
    """Mixin of StreamManager; relies on its state and helpers."""

    async def _set_resource_alert(self, key: str, active: bool, message: str, *, level: str = "WARN") -> None:
        if active:
            if key in self.resource_alerts:
                return
            self.resource_alerts.add(key)
            await self._log(message, level=level)
            return
        if key in self.resource_alerts:
            self.resource_alerts.remove(key)
            await self._log(f"Tài nguyên VPS đã trở lại mức an toàn: {key}.")

    async def _resource_monitor(self) -> None:
        while not self.closing:
            try:
                await self._resource_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Monitor không được trở thành nguyên nhân làm engine dừng.
                await self._log(
                    f"Resource monitor tạm thời không đọc được số liệu: {type(exc).__name__}.",
                    level="WARN",
                    category="technical",
                )
            await asyncio.sleep(RESOURCE_SAMPLE_SECONDS)

    async def _resource_tick(self) -> None:
        memory = system_memory()
        low_memory = memory.available_bytes < memory.reserve_bytes
        emergency_memory = memory.available_bytes < memory.emergency_bytes
        await self._set_resource_alert(
            "RAM thấp",
            low_memory,
            f"RAM VPS xuống thấp: còn {memory.available_bytes // MIB} MB; tạm chặn live mới để bảo vệ các live đang chạy.",
            level="ERROR" if emergency_memory else "WARN",
        )

        try:
            engine_sample = process_memory(os.getpid())
        except (OSError, ProcessLookupError):
            engine_sample = None
        if engine_sample is not None:
            if self.engine_memory_baseline is None:
                self.engine_memory_baseline = max(1, engine_sample.private_bytes)
            else:
                self.engine_memory_baseline = min(self.engine_memory_baseline, max(1, engine_sample.private_bytes))
            engine_limit = max(512 * MIB, self.engine_memory_baseline * 3)
            self.engine_memory_breaches = (
                self.engine_memory_breaches + 1
                if engine_sample.private_bytes > engine_limit
                else 0
            )
            await self._set_resource_alert(
                "RAM engine tăng bất thường",
                self.engine_memory_breaches >= ENGINE_BREACH_SAMPLES,
                f"Python engine dùng {engine_sample.private_bytes // MIB} MB RAM liên tục; supervisor sẽ controlled restart nếu xu hướng tiếp diễn.",
                level="ERROR",
            )

        live_ids: set[int] = set()
        ffmpeg_telemetry: list[dict[str, int]] = []
        for stream in list(self.streams.values()):
            process = stream.process
            if stream.status != "Live" or process is None or process.returncode is not None:
                self.ffmpeg_memory_state.pop(stream.id, None)
                continue
            live_ids.add(stream.id)
            try:
                sample = process_memory(process.pid)
            except (OSError, ProcessLookupError):
                continue
            ffmpeg_telemetry.append(
                {
                    "streamId": stream.id,
                    "pid": process.pid,
                    "workingSetMb": sample.working_set_bytes // MIB,
                    "privateMb": sample.private_bytes // MIB,
                    "handles": sample.handles or 0,
                    "sourceBitrateKbps": int(getattr(stream.prepared_media, "source_bitrate_kbps", 0) or 0),
                }
            )
            previous = self.ffmpeg_memory_state.get(stream.id)
            if previous is None or previous[0] != process.pid:
                state = (process.pid, max(1, sample.private_bytes), 0)
            else:
                _, baseline, breaches = previous
                baseline = min(baseline, max(1, sample.private_bytes))
                limit = max(baseline * 3, baseline + 512 * MIB)
                breaches = breaches + 1 if sample.private_bytes > limit else 0
                state = (process.pid, baseline, breaches)
            self.ffmpeg_memory_state[stream.id] = state
            if state[2] < MEMORY_BREACH_SAMPLES or stream.stop_requested:
                continue
            stream.resource_guard_triggered = True
            self.ffmpeg_memory_state.pop(stream.id, None)
            await self._log(
                f"{stream.config.name}: FFmpeg dùng {sample.private_bytes // MIB} MB RAM liên tục; "
                "đang controlled restart riêng luồng này.",
                level="ERROR",
                stream=stream,
            )
            await self._terminate_process(process)

        for stream_id in set(self.ffmpeg_memory_state) - live_ids:
            self.ffmpeg_memory_state.pop(stream_id, None)

        now = time.monotonic()
        if now - self.last_storage_maintenance >= 300:
            active_logs = [
                Path(stream.log_file)
                for stream in self.streams.values()
                if stream.log_file and (stream.live_log is not None or stream.status in {"Live", "Stopping"})
            ]
            result = await asyncio.to_thread(maintain_storage, self.data_root, active_logs)
            self.last_storage_maintenance = now
            if result.deleted_files:
                await self._log(
                    f"Đã dọn {result.deleted_files} file log/cache/temp cũ, giải phóng {result.deleted_bytes // MIB} MB.",
                    category="technical",
                )
            await self._set_resource_alert(
                "ổ C thấp",
                result.free_bytes < DISK_WARNING_BYTES,
                f"Ổ lưu dữ liệu StreamNexa chỉ còn {result.free_bytes // MIB} MB; "
                "đã chặn log kỹ thuật/download mới để bảo vệ livestream.",
                level="ERROR" if result.free_bytes < DISK_EMERGENCY_BYTES else "WARN",
            )
            if now - self.last_resource_telemetry >= RESOURCE_TELEMETRY_SECONDS:
                # Snapshot gọn 5 phút/lần vào operations.jsonl.
                await self.emit(
                    "telemetry",
                    {
                        "systemMemoryTotalMb": memory.total_bytes // MIB,
                        "systemMemoryAvailableMb": memory.available_bytes // MIB,
                        "engineWorkingSetMb": engine_sample.working_set_bytes // MIB if engine_sample else None,
                        "enginePrivateMb": engine_sample.private_bytes // MIB if engine_sample else None,
                        "engineHandles": engine_sample.handles if engine_sample else None,
                        "diskFreeMb": result.free_bytes // MIB,
                        "liveStreams": len(live_ids),
                        "totalSourceBitrateKbps": sum(item["sourceBitrateKbps"] for item in ffmpeg_telemetry),
                        "ffmpeg": ffmpeg_telemetry,
                    },
                )
                self.last_resource_telemetry = now
