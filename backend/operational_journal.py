from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


# JSONL journal do daemon sở hữu, xoay vòng có giới hạn, chỉ ghi contract đã whitelist và tiếp tục
# hoạt động độc lập với renderer.
RTMP_SECRET_PATTERN = re.compile(r"(rtmps?://[^\s/]+(?:/[^\s/]+)*/)[^\s]+", re.IGNORECASE)
SENSITIVE_KEYS = {"token", "streamkey", "stream_key", "video", "path", "url"}
LIFECYCLE_FIELDS = {
    "type", "streamUid", "sessionId", "name", "status", "occurredAt",
    "scheduleAt", "plannedEndAt", "hardEndAt", "run247", "duration",
    "retryCount", "retryAt", "reason", "attempts", "downtimeMs",
    "totalDowntimeMs", "errorClass", "mediaSentMs", "mediaTargetMs",
    "wallElapsedMs", "wallDeviationMs", "pacingMaxLagMs", "pacingEvents",
    "playbackMode", "sourceDurationMs", "sourcePositionMs", "requestedStartAt",
}


def _redact_text(value: Any) -> str:
    return RTMP_SECRET_PATTERN.sub(r"\1***", str(value)).replace("\r", " ").replace("\n", " ")[:2_000]


def _safe_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in payload.items():
        if key.casefold() in SENSITIVE_KEYS:
            continue
        if value is None or isinstance(value, (bool, int, float)):
            result[key] = value
        elif isinstance(value, str):
            result[key] = _redact_text(value)
        elif isinstance(value, list):
            result[key] = [
                _safe_mapping(item) if isinstance(item, dict) else _redact_text(item)
                for item in value[:100]
            ]
        elif isinstance(value, dict):
            result[key] = _safe_mapping(value)
    return result


class OperationalJournal:
    def __init__(self, path: Path, *, max_bytes: int = 10 * 1024 * 1024, backups: int = 5) -> None:
        self.path = path.resolve()
        self.max_bytes = max_bytes
        self.backups = backups
        self.lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed(self, incoming_bytes: int) -> None:
        try:
            current_size = self.path.stat().st_size
        except OSError:
            current_size = 0
        if current_size + incoming_bytes <= self.max_bytes:
            return
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        oldest.unlink(missing_ok=True)
        for index in range(self.backups - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if source.exists():
                os.replace(source, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    @staticmethod
    def _payload_for(event: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if event == "log":
            # `kind` (machine-readable speed-protection state) is recorded only when present.
            return _safe_mapping({
                key: payload.get(key)
                for key in ("timestamp", "level", "category", "message", "kind")
                if key != "kind" or payload.get("kind")
            })
        if event == "lifecycle":
            return _safe_mapping({key: payload.get(key) for key in LIFECYCLE_FIELDS})
        if event in {"telemetry", "session_summary", "telegram_delivery", "engine"}:
            return _safe_mapping(payload)
        return None

    def append(self, event: str, payload: dict[str, Any]) -> bool:
        safe_payload = self._payload_for(event, payload)
        if safe_payload is None:
            return False
        record = {
            "recordedAt": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "event": event,
            "payload": safe_payload,
        }
        encoded = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.lock:
            self._rotate_if_needed(len(encoded))
            with self.path.open("ab", buffering=0) as handle:
                handle.write(encoded)
        return True
