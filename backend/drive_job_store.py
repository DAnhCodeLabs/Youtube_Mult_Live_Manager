from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import secret_box
from .atomic_store import backup_path_for, cleanup_stale_temps, json_document_is, write_json_atomic


DRIVE_JOURNAL_VERSION = 2


class DriveJobStore:
    """Atomic journal for Drive-to-stream workflows owned by the engine."""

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
                jobs = payload.get("jobs") if isinstance(payload, dict) else None
                if isinstance(jobs, dict):
                    opened = {str(key): self._open(value) for key, value in jobs.items() if isinstance(value, dict)}
                    if secret_box.available() and any(
                            str((job.get("stream") or {}).get("streamKey") or "") for job in jobs.values() if isinstance(job, dict)):
                        # Seal legacy plaintext keys in the journal and its backup.
                        self.save(opened)
                        self.save(opened)
                    return opened
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                continue
        return {}

    def save(self, jobs: dict[str, dict[str, Any]]) -> None:
        # The engine commits the workflow before replying, so closing the UI or
        # restarting the engine cannot lose a configuration waiting for download.
        # Jobs contain the target stream key: the file is written privately.
        sealed = {key: self._seal(job) for key, job in jobs.items()}
        write_json_atomic(self.path, {"version": DRIVE_JOURNAL_VERSION, "jobs": sealed},
                          backup_validator=self._is_valid)

    @staticmethod
    def _seal(job: dict[str, Any]) -> dict[str, Any]:
        stream = job.get("stream")
        if not isinstance(stream, dict) or not stream.get("streamKey") or not secret_box.available():
            return job
        sealed = {name: value for name, value in stream.items() if name != "streamKey"}
        sealed["streamKeyProtected"] = secret_box.seal_stream_key(str(stream["streamKey"]))
        return {**job, "stream": sealed}

    @staticmethod
    def _open(job: dict[str, Any]) -> dict[str, Any]:
        stream = job.get("stream")
        if not isinstance(stream, dict) or not isinstance(stream.get("streamKeyProtected"), str):
            return job
        opened = {name: value for name, value in stream.items() if name != "streamKeyProtected"}
        try:
            opened["streamKey"] = secret_box.open_stream_key(stream["streamKeyProtected"])
        except secret_box.SecretBoxError:
            opened["streamKey"] = ""  # unreadable on this machine: the job will fail validation clearly
        return {**job, "stream": opened}

    _is_valid = staticmethod(json_document_is(
        lambda payload: isinstance(payload, dict) and isinstance(payload.get("jobs"), dict)))
