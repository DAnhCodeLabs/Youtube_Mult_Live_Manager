from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.config_store import ConfigError, ConfigStore
from backend.models import StreamConfig
from backend.manager import StreamManager
import asyncio
import sys


class ConfigStoreTests(unittest.TestCase):
    def test_missing_primary_recovers_backup_without_overwriting_it_on_save(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory, "streams.json"))
            config = StreamConfig("Recovered", "fixture.mp4", "fake-key", False, "14-11-2026 00:00:00", "01:00:00", False, "Copy", "20M")
            store.save([config])
            store.save([config])
            expected = store.backup_path.read_bytes()
            store.path.unlink()
            recovered = store.load()
            self.assertEqual(recovered[0].uid, config.uid)
            store.save(recovered)
            self.assertEqual(store.backup_path.read_bytes(), expected)
            self.assertEqual(store.load()[0].name, "Recovered")

    def test_missing_primary_and_corrupt_backup_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory, "streams.json"))
            store.backup_path.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ConfigError):
                store.load()
            self.assertFalse(store.path.exists())
            self.assertEqual(store.backup_path.read_text(), "{corrupt")

    def test_round_trip_preserves_legacy_schema_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "streams.json")
            store = ConfigStore(path)
            first = StreamConfig("Live 1", "D:/video.mp4", "key", False, "22-08-2026 00:00:00", "01:00:00", False, "Copy", "2500k")
            store.save([first])
            second = StreamConfig("Live 2", "D:/video.mp4", "key", False, "22-08-2026 00:00:00", "01:00:00", False, "Encode", "6M")
            store.save([second])

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                list(raw[0]),
                ["Id", "Name", "Video", "Schedule", "StartAt", "Duration", "Run247", "Mode", "Bitrate", "StreamKeyProtected"],
            )
            self.assertEqual(len(raw[0]["Id"]), 32)
            self.assertEqual(store.load()[0].name, "Live 2")
            # Schema cũ vẫn đọc được nhưng mode được migrate về Copy-only.
            self.assertEqual(store.load()[0].mode, "Copy")
            self.assertEqual(raw[0]["Mode"], "Encode")
            self.assertTrue(store.backup_path.exists())
            self.assertFalse(any(path.parent.glob("*.tmp")))

    def test_single_object_from_old_config_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "streams.json")
            path.write_text('{"Name":"Legacy","Video":"x","StreamKey":"k"}', encoding="utf-8")
            streams = ConfigStore(path).load()
            self.assertEqual(len(streams), 1)
            self.assertEqual(streams[0].name, "Legacy")
            self.assertEqual(streams[0].mode, "Copy")

    def test_manager_persists_legacy_uid_before_accepting_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "streams.json"
            path.write_text('{"Name":"Legacy","Video":"x","StreamKey":"k"}', encoding="utf-8")

            async def scenario() -> None:
                async def emit(_event: str, _payload: dict) -> None:
                    return

                manager = StreamManager(ConfigStore(path), Path(sys.executable), root / "logs", emit)
                await manager.initialize()
                try:
                    first_uid = manager.streams[1].config.uid
                    persisted = json.loads(path.read_text(encoding="utf-8"))[0]
                    self.assertEqual(persisted["Id"], first_uid)
                    self.assertEqual(ConfigStore(path).load()[0].uid, first_uid)
                finally:
                    await manager.close()

            asyncio.run(scenario())

    def test_load_removes_only_stale_atomic_temp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "streams.json")
            store = ConfigStore(path)
            store.save([])
            stale = path.parent / ".streams.json.interrupted.tmp"
            unrelated = path.parent / ".other.json.interrupted.tmp"
            stale.write_text("partial", encoding="utf-8")
            unrelated.write_text("keep", encoding="utf-8")

            store.load()

            self.assertFalse(stale.exists())
            self.assertTrue(unrelated.exists())

    def test_malformed_list_item_does_not_silently_erase_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "streams.json")
            path.write_text('[{"Name":"Good"}, 42]', encoding="utf-8")
            with self.assertRaisesRegex(Exception, "phần tử không phải object"):
                ConfigStore(path).load()

    def test_save_does_not_overwrite_good_backup_with_corrupt_primary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "streams.json")
            store = ConfigStore(path)
            first = StreamConfig("Backup", "D:/video.mp4", "key", False, "22-08-2026 00:00:00", "01:00:00", False, "Copy", "2500k")
            second = StreamConfig("Primary", "D:/video.mp4", "key", False, "22-08-2026 00:00:00", "01:00:00", False, "Copy", "2500k")
            store.save([first])
            store.save([second])
            path.write_text("{corrupt", encoding="utf-8")
            recovered = store.load()
            store.save(recovered)
            path.write_text("{corrupt-again", encoding="utf-8")
            self.assertEqual(store.load()[0].name, "Backup")


if __name__ == "__main__":
    unittest.main()
