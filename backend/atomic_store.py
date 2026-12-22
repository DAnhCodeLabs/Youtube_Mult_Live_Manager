"""Shared atomic JSON persistence used by every durable store.

A write goes to a protected temporary file in the same directory, is fsynced,
the previous valid primary is copied to `<name>.bak` (also protected), and the
temporary file atomically replaces the primary. Stores keep their own schema
validation; this module owns only the durability and file-permission contract.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from .file_security import secure_private_file


def backup_path_for(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".bak")


def cleanup_stale_temps(path: Path) -> None:
    """Remove temporaries left by a killed process (single-instance engine only)."""
    for candidate in path.parent.glob(f".{path.name}.*.tmp"):
        try:
            if candidate.is_file():
                candidate.unlink(missing_ok=True)
        except OSError:
            # Cleanup must never prevent startup; it is retried on the next load.
            continue


def write_json_atomic(
    path: Path,
    payload: Any,
    *,
    backup_validator: Callable[[Path], bool] | None = None,
    indent: int | None = 2,
    separators: tuple[str, str] | None = None,
    trailing_newline: bool = True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        # Protect before any secret byte is written; os.replace keeps this DACL.
        secure_private_file(temporary)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=indent, separators=separators)
            if trailing_newline:
                handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if backup_validator is not None and path.exists() and backup_validator(path):
            backup = backup_path_for(path)
            # copy2 does not copy the DACL; the backup holds the same secrets.
            shutil.copy2(path, backup)
            secure_private_file(backup)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def json_document_is(predicate: Callable[[Any], bool]) -> Callable[[Path], bool]:
    """Build a backup validator: never overwrite a good backup with a corrupt primary."""
    def validate(path: Path) -> bool:
        try:
            return bool(predicate(json.loads(path.read_text(encoding="utf-8-sig"))))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
    return validate
