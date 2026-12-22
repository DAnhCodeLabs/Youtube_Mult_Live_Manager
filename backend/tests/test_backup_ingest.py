"""Ingest failover: switch to YouTube's backup ingest only when the current one is unreachable."""
from __future__ import annotations

import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from backend.config_store import ConfigStore
from backend.manager import INGEST_FAILOVER_AFTER, RTMP_BACKUP_SERVER, RTMP_SERVER, StreamManager
from backend.media import AudioStream, MediaInfo, VideoStream, build_ffmpeg_args, create_stream_plan
from backend.models import RuntimeStream, StreamConfig
from backend.notifications import ACTIONS, ERROR_LABELS


def media() -> MediaInfo:
    return MediaInfo(VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                     AudioStream("aac", 48_000, 2))


def config(*, failover: bool = True) -> StreamConfig:
    return StreamConfig("A", "v.mp4", "abcd-efgh", False, "14-11-2026 00:00:00", "01:00:00", False, "Copy", "20M",
                        backup_ingest=failover)


class IngestFailoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.logs: list[dict] = []

        async def emit(event: str, payload: dict) -> None:
            if event == "log":
                self.logs.append(payload)

        self.manager = StreamManager(ConfigStore(root / "streams.json"), Path(sys.executable), root / "logs", emit)

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    async def attempt(self, stream: RuntimeStream, *, sent_media: bool, error_class: str = "NETWORK_UNREACHABLE") -> None:
        stream.last_output_us = 2_000_000 if sent_media else -1
        stream.last_error_class = error_class
        await self.manager._track_ingest_failover(stream)

    def warnings(self) -> list[str]:
        return [entry["message"] for entry in self.logs if entry.get("level") == "WARN"]

    async def test_unreachable_primary_fails_over_and_alternates(self) -> None:
        stream = RuntimeStream(1, config())
        self.assertEqual(self.manager._ingest_base(stream), RTMP_SERVER)
        for _ in range(INGEST_FAILOVER_AFTER - 1):
            await self.attempt(stream, sent_media=False)
        self.assertFalse(stream.ingest_backup_active)  # one failed connection is not "unreachable"
        await self.attempt(stream, sent_media=False)
        self.assertTrue(stream.ingest_backup_active)
        self.assertEqual(self.manager._ingest_base(stream), RTMP_BACKUP_SERVER)
        self.assertIn("không kết nối được server chính YouTube", self.warnings()[-1])
        self.assertIn("chuyển sang server dự phòng", self.warnings()[-1])
        self.assertEqual(self.logs[-1]["category"], "operations")  # reaches Telegram
        for _ in range(INGEST_FAILOVER_AFTER):
            await self.attempt(stream, sent_media=False)
        self.assertFalse(stream.ingest_backup_active)  # backup unreachable too: back to the primary
        self.assertIn("chuyển sang server chính", self.warnings()[-1])

    async def test_mid_stream_drop_never_switches_and_resets_the_count(self) -> None:
        stream = RuntimeStream(1, config())
        await self.attempt(stream, sent_media=False)
        await self.attempt(stream, sent_media=True)  # reached YouTube, then dropped
        await self.attempt(stream, sent_media=False)
        self.assertFalse(stream.ingest_backup_active)
        for _ in range(5):
            await self.attempt(stream, sent_media=True)
        self.assertFalse(stream.ingest_backup_active)
        self.assertEqual(self.warnings(), [])

    async def test_failures_another_server_cannot_fix_never_switch(self) -> None:
        stream = RuntimeStream(1, config())
        for error_class in ("STREAM_AUTH_REJECTED", "SOURCE_FILE_ERROR", "MEMORY_PRESSURE", "STORAGE_ERROR", "PROCESS_START_FAILED"):
            for _ in range(INGEST_FAILOVER_AFTER + 1):
                await self.attempt(stream, sent_media=False, error_class=error_class)
        self.assertFalse(stream.ingest_backup_active)

    async def test_disabled_option_always_uses_the_primary(self) -> None:
        stream = RuntimeStream(1, config(failover=False))
        for _ in range(INGEST_FAILOVER_AFTER * 3):
            await self.attempt(stream, sent_media=False)
        self.assertFalse(stream.ingest_backup_active)
        stream.ingest_backup_active = True  # even if state were stale, the option gates the server
        self.assertEqual(self.manager._ingest_base(stream), RTMP_SERVER)

    async def test_a_new_session_starts_on_the_primary(self) -> None:
        stream = RuntimeStream(1, config())
        stream.ingest_backup_active, stream.ingest_connect_failures = True, 1
        self.manager._begin_session(stream)
        self.assertEqual((stream.ingest_backup_active, stream.ingest_connect_failures), (False, 0))
        self.assertEqual(stream.to_api()["ingestServer"], "primary")


class IngestConfigTests(unittest.TestCase):
    def test_one_flv_output_per_attempt(self) -> None:
        args = build_ffmpeg_args(media(), create_stream_plan(media()), video_path="v.mp4", duration="00:00:10",
                                 output_url="rtmps://b.rtmps.youtube.com/live2?backup=1/KEY")
        self.assertEqual(args[-1], "rtmps://b.rtmps.youtube.com/live2?backup=1/KEY")
        self.assertNotIn("tee", args)
        self.assertEqual(args[args.index("-f") + 1], "flv")

    def test_option_round_trips_and_legacy_files_default_off(self) -> None:
        enabled = config()
        self.assertIs(StreamConfig.from_persisted(enabled.to_persisted()).backup_ingest, True)
        self.assertIs(StreamConfig.from_api(enabled.to_api()).backup_ingest, True)
        self.assertIs(enabled.to_view()["backupIngest"], True)
        self.assertNotIn("BackupIngest", config(failover=False).to_persisted())
        self.assertIs(StreamConfig.from_persisted({"Name": "Old", "Video": "v", "StreamKey": "k"}).backup_ingest, False)

    def test_unreachable_ingest_is_named_and_actionable(self) -> None:
        for line in ("Connection to tcp://a.rtmps.youtube.com:443 failed: Error number -10061 occurred",
                     "Failed to resolve hostname a.rtmps.youtube.com"):
            self.assertEqual(StreamManager._classify_ffmpeg_error([line], "FFmpeg exit code 1"), "NETWORK_UNREACHABLE")
        self.assertIn("NETWORK_UNREACHABLE", ERROR_LABELS)
        self.assertIn("NETWORK_UNREACHABLE", ACTIONS)


if __name__ == "__main__":
    unittest.main()
