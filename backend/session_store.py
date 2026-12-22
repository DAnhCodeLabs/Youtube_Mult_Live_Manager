from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .atomic_store import backup_path_for, cleanup_stale_temps, json_document_is, write_json_atomic


SESSION_JOURNAL_VERSION = 4


class SessionStore:
    """Durable desired-state journal; runtime process handles never enter it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup_path = backup_path_for(path)

    def load(self) -> dict[str, dict[str, Any]]:
        cleanup_stale_temps(self.path)
        for candidate in (self.path, self.backup_path):
            if not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
                sessions = payload.get("sessions") if isinstance(payload, dict) else None
                if isinstance(sessions, dict):
                    return {str(key): value for key, value in sessions.items() if isinstance(value, dict)}
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                continue
        return {}

    def save(self, sessions: dict[str, dict[str, Any]]) -> None:
        # Version 4: desired state/deadlines, media checkpoints, recovery
        # telemetry and single-pass source cursors. Older envelopes stay
        # readable because StreamManager parses every record defensively.
        write_json_atomic(self.path, {"version": SESSION_JOURNAL_VERSION, "sessions": sessions},
                          backup_validator=self._is_valid)

    _is_valid = staticmethod(json_document_is(
        lambda payload: isinstance(payload, dict) and isinstance(payload.get("sessions"), dict)))
