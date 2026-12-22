from __future__ import annotations

import json
from pathlib import Path

from . import secret_box
from .atomic_store import backup_path_for, cleanup_stale_temps, write_json_atomic
from .models import StreamConfig

SEALED_KEY_FIELD = "StreamKeyProtected"


class ConfigError(RuntimeError):
    pass


class ConfigStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.backup_path = backup_path_for(path)
        # Names of streams whose sealed key could not be opened on this machine.
        self.unreadable_keys: list[str] = []

    def load(self) -> list[StreamConfig]:
        # Single-instance backend dọn đúng temp pattern của streams.json trước khi đọc, không chạm
        # config hay file backup.
        self._cleanup_stale_temps()
        errors: list[Exception] = []
        for candidate in (self.path, self.backup_path):
            if not candidate.exists():
                continue
            try:
                configs, plaintext, unreadable = self._read_document(candidate)
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                errors.append(exc)
                continue
            self.unreadable_keys = unreadable
            if plaintext and secret_box.available():
                # Legacy plaintext keys: seal them now. The second write also
                # replaces the .bak copy, so no plaintext key remains on disk.
                self.save(configs)
                self.save(configs)
            return configs
        if errors:
            raise ConfigError(f"Không thể đọc {self.path.name}: {errors[0]}") from errors[0]
        self.save([])
        return []

    def _cleanup_stale_temps(self) -> None:
        cleanup_stale_temps(self.path)

    @staticmethod
    def _read(path: Path) -> list[StreamConfig]:
        return ConfigStore._read_document(path)[0]

    @staticmethod
    def _read_document(path: Path) -> tuple[list[StreamConfig], bool, list[str]]:
        """Returns (configs, any plaintext key found, names whose sealed key cannot be opened)."""
        raw = path.read_text(encoding="utf-8-sig").strip()
        if not raw:
            return [], False, []
        data = json.loads(raw)
        if isinstance(data, dict):
            items = [data]
        elif isinstance(data, list):
            items = data
        else:
            raise TypeError("streams.json phải là object hoặc danh sách object")
        if any(not isinstance(item, dict) for item in items):
            raise TypeError("streams.json chứa phần tử không phải object")
        plaintext = any(str(item.get("StreamKey") or "") for item in items)
        unreadable: list[str] = []
        opened = []
        for item in items:
            sealed = item.get(SEALED_KEY_FIELD)
            if isinstance(sealed, str) and sealed:
                item = dict(item)
                try:
                    item["StreamKey"] = secret_box.open_stream_key(sealed)
                except secret_box.SecretBoxError:
                    # Copied from another machine or damaged: keep the stream, require a new key.
                    item["StreamKey"] = ""
                    unreadable.append(str(item.get("Name") or ""))
            opened.append(StreamConfig.from_persisted(item))
        return opened, plaintext, unreadable

    @staticmethod
    def _sealed(config: StreamConfig) -> dict:
        document = config.to_persisted()
        key = document.pop("StreamKey", "")
        if key and secret_box.available():
            document[SEALED_KEY_FIELD] = secret_box.seal_stream_key(key)
        elif key:
            document["StreamKey"] = key  # non-Windows development only
        return document

    def save(self, configs: list[StreamConfig]) -> None:
        # Helper chung ghi atomic và khóa DACL riêng tư cho cả primary lẫn .bak; không ghi đè backup
        # tốt bằng primary đã hỏng.
        write_json_atomic(self.path, [self._sealed(config) for config in configs],
                          backup_validator=self._is_valid)

    @classmethod
    def _is_valid(cls, path: Path) -> bool:
        try:
            cls._read(path)
            return True
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return False
