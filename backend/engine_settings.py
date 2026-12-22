"""Operator settings owned by the engine (not per-stream), stored atomically.

uploadMbps is the operator's declared, sustainable upload capacity of this
machine. The engine compares it with the bitrate it is about to send; it is a
warning threshold, never an admission block.

speedGuard controls slow-ingest protection: "auto" (default) diagnoses and reconnects an
isolated slow connection by itself, "warn" only reports, "off" does neither.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .atomic_store import backup_path_for, cleanup_stale_temps, json_document_is, write_json_atomic

SETTINGS_VERSION = 1
MAX_UPLOAD_MBPS = 100_000.0
AUDIO_KBPS = 128  # every session re-encodes audio to AAC 128 kbps
WARN_RATIO = 0.8  # warn before the link is saturated: RTMP needs headroom
SPEED_GUARD_MODES = ("auto", "warn", "off")


class SettingsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class EngineSettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup_path = backup_path_for(path)
        self.upload_mbps: float | None = None
        self.speed_guard = "auto"
        self.load()

    def load(self) -> None:
        cleanup_stale_temps(self.path)
        for candidate in (self.path, self.backup_path):
            if not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("version") == SETTINGS_VERSION:
                try:
                    self.upload_mbps = self._normalized(payload.get("uploadMbps"))
                except SettingsError:
                    self.upload_mbps = None
                mode = payload.get("speedGuard")
                self.speed_guard = mode if mode in SPEED_GUARD_MODES else "auto"
                return

    @staticmethod
    def _normalized(value: Any) -> float | None:
        if value in (None, ""):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise SettingsError("UPLOAD_MBPS_INVALID", "Băng thông upload phải là một số.") from exc
        if not math.isfinite(number) or not 1 <= number <= MAX_UPLOAD_MBPS:
            raise SettingsError("UPLOAD_MBPS_INVALID", "Băng thông upload phải từ 1 đến 100000 Mbps.")
        return round(number, 1)

    def view(self) -> dict[str, Any]:
        return {"uploadMbps": self.upload_mbps, "speedGuard": self.speed_guard}

    def update(self, params: dict[str, Any]) -> dict[str, Any]:
        upload = self._normalized(params.get("uploadMbps")) if "uploadMbps" in params else self.upload_mbps
        mode = params.get("speedGuard", self.speed_guard)
        if mode not in SPEED_GUARD_MODES:
            raise SettingsError("SPEED_GUARD_INVALID", "Chế độ bảo vệ tốc độ không hợp lệ.")
        write_json_atomic(self.path, {"version": SETTINGS_VERSION, "uploadMbps": upload, "speedGuard": mode},
                          backup_validator=self._is_valid)
        self.upload_mbps = upload
        self.speed_guard = mode
        return self.view()

    _is_valid = staticmethod(json_document_is(lambda payload: isinstance(payload, dict) and payload.get("version") == SETTINGS_VERSION))


def session_kbps(bitrate_kbps: int | float | None) -> int:
    """Upload used by one session: source video + re-encoded AAC audio (one ingest at a time)."""
    if not bitrate_kbps:
        return 0
    return int(bitrate_kbps) + AUDIO_KBPS
