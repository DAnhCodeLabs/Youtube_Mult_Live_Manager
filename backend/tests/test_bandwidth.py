from __future__ import annotations

import json
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from backend.config_store import ConfigStore
from backend.engine_settings import EngineSettingsStore, SettingsError, session_kbps
from backend.manager import StreamManager
from backend.media import AudioStream, MediaInfo, VideoStream
from backend.models import RuntimeStream, StreamConfig


def media(kbps: int) -> MediaInfo:
    return MediaInfo(VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                     AudioStream("aac", 48_000, 2), source_bitrate_kbps=kbps)


class EngineSettingsTests(unittest.TestCase):
    def test_capacity_is_validated_persisted_and_clearable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "engine-settings.json")
            store = EngineSettingsStore(path)
            self.assertEqual(store.view(), {"uploadMbps": None, "speedGuard": "auto"})
            self.assertEqual(store.update({"uploadMbps": "80.04"}), {"uploadMbps": 80.0, "speedGuard": "auto"})
            self.assertEqual(EngineSettingsStore(path).upload_mbps, 80.0)
            for bad in ("abc", 0, -5, 200_000, float("nan")):
                with self.assertRaises(SettingsError):
                    store.update({"uploadMbps": bad})
            self.assertEqual(EngineSettingsStore(path).upload_mbps, 80.0)  # a rejected value never persists
            store.update({"uploadMbps": None})
            self.assertIsNone(EngineSettingsStore(path).upload_mbps)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 1)

    def test_speed_guard_mode_is_validated_persisted_and_defaults_to_auto(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "engine-settings.json")
            store = EngineSettingsStore(path)
            self.assertEqual(store.speed_guard, "auto")
            store.update({"speedGuard": "warn"})
            self.assertEqual(EngineSettingsStore(path).speed_guard, "warn")
            with self.assertRaises(SettingsError):
                store.update({"speedGuard": "aggressive"})
            self.assertEqual(EngineSettingsStore(path).speed_guard, "warn")
            store.update({"uploadMbps": 50})  # changing the capacity keeps the mode
            self.assertEqual(EngineSettingsStore(path).speed_guard, "warn")
            path.write_text(json.dumps({"version": 1, "uploadMbps": "bad", "speedGuard": "?"}), encoding="utf-8")
            self.assertEqual((EngineSettingsStore(path).upload_mbps, EngineSettingsStore(path).speed_guard), (None, "auto"))

    def test_session_estimate_counts_audio_once(self) -> None:
        self.assertEqual(session_kbps(14_872), 15_000)
        self.assertEqual(session_kbps(0), 0)


class BandwidthWarningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.logs: list[dict] = []

        async def emit(event: str, payload: dict) -> None:
            if event == "log":
                self.logs.append(payload)

        self.manager = StreamManager(ConfigStore(root / "streams.json"), Path(sys.executable), root / "logs", emit)
        self.manager.settings = EngineSettingsStore(root / "engine-settings.json")

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    def stream(self, stream_id: int, status: str, kbps: int) -> RuntimeStream:
        config = StreamConfig(f"S{stream_id}", "v.mp4", "abcd-efgh", False, "14-11-2026 00:00:00", "01:00:00", False,
                              "Copy", "20M", backup_ingest=True)  # failover never doubles the upload
        stream = RuntimeStream(stream_id, config, status=status)
        stream.prepared_media = media(kbps)
        self.manager.streams[stream_id] = stream
        return stream

    def warnings(self) -> list[str]:
        return [entry["message"] for entry in self.logs if entry.get("level") == "WARN"]

    async def test_warns_only_above_the_declared_capacity_threshold(self) -> None:
        self.stream(1, "Live", 14_872)
        self.stream(3, "Retrying", 14_872)  # 30 Mbps already in use
        candidate = self.stream(2, "Ready", 14_872)  # +15 Mbps
        await self.manager._check_bandwidth(candidate, candidate.prepared_media)
        self.assertEqual(self.warnings(), [])  # nothing declared: never guess
        self.manager.settings.update({"uploadMbps": 100})
        await self.manager._check_bandwidth(candidate, candidate.prepared_media)
        self.assertEqual(self.warnings(), [])  # 45 / 100 Mbps
        self.manager.settings.update({"uploadMbps": 50})
        await self.manager._check_bandwidth(candidate, candidate.prepared_media)
        self.assertIn("45.0 Mbps gần chạm mức 50 Mbps", self.warnings()[-1])
        self.manager.settings.update({"uploadMbps": 40})
        await self.manager._check_bandwidth(candidate, candidate.prepared_media)
        self.assertIn("45.0 Mbps vượt mức 40 Mbps", self.warnings()[-1])
        self.assertEqual(self.logs[-1]["category"], "operations")  # reaches Telegram as an operational alert

    async def test_stopped_sessions_do_not_count(self) -> None:
        self.stream(1, "Stopped", 50_000)
        self.manager.settings.update({"uploadMbps": 20})
        candidate = self.stream(2, "Ready", 9_872)
        await self.manager._check_bandwidth(candidate, candidate.prepared_media)
        self.assertEqual(self.warnings(), [])


if __name__ == "__main__":
    unittest.main()
