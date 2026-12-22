"""Read-only display fields the Qt client renders (no new commands, no secrets)."""
from __future__ import annotations

import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.engine import StreamingEngine
from backend.media import AudioStream, MediaInfo, VideoStream, media_summary
from backend.models import RuntimeStream, StreamConfig


def media() -> MediaInfo:
    return MediaInfo(VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                     AudioStream("aac", 48_000, 2), duration_seconds=600.0, source_bitrate_kbps=14_567)


class MediaSummaryTests(unittest.TestCase):
    def test_summary_is_json_safe_and_secret_free(self) -> None:
        summary = media_summary(media())
        self.assertEqual(summary, {"videoCodec": "h264", "width": 1920, "height": 1080, "frameRate": 30.0,
                                   "pixelFormat": "yuv420p", "audioCodec": "aac", "sampleRate": 48000, "channels": 2,
                                   "bitrateKbps": 14567, "durationMs": 600000})
        json.dumps(summary)

    def test_stream_projection_includes_media_only_after_preflight(self) -> None:
        config = StreamConfig("Show", "C:/v.mp4", "secret-stream-key-0001", False, "14-11-2026 00:00:00", "01:00:00",
                              False, "Copy", "20M")
        stream = RuntimeStream(1, config)
        self.assertNotIn("media", stream.to_api())
        stream.prepared_media = media()
        projection = stream.to_api()
        self.assertEqual(projection["media"]["bitrateKbps"], 14567)
        self.assertNotIn("secret-stream-key-0001", json.dumps(projection))


class EngineDisplayFieldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "ffmpeg.exe").write_bytes(b"runtime")

        async def emit(_event: str, _payload: dict) -> None:
            return None

        self.engine = StreamingEngine(self.root / "streams.json", self.root / "ffmpeg.exe", self.root / "logs", emit)
        await self.engine.initialize()

    async def asyncTearDown(self) -> None:
        await self.engine.close(preserve_sessions=True)
        self.temporary.cleanup()

    async def test_list_videos_reports_disk_usage(self) -> None:
        result = await self.engine.execute("list-videos", {})
        self.assertIn("videos", result)
        self.assertGreater(result["disk"]["totalBytes"], 0)
        self.assertGreaterEqual(result["disk"]["totalBytes"], result["disk"]["freeBytes"])

    async def test_list_videos_survives_disk_query_failure(self) -> None:
        with patch("backend.engine.shutil.disk_usage", side_effect=OSError("offline volume")):
            result = await self.engine.execute("list-videos", {})
        self.assertNotIn("disk", result)
        self.assertIn("videos", result)

    async def test_inspect_video_returns_media_summary(self) -> None:
        video = self.root / "clip.mp4"
        video.write_bytes(b"fixture")
        snapshot = AsyncMock(return_value=type("S", (), {"duration_us": 600_000_000, "frame_count": 18_000})())
        with patch("backend.engine.probe_media", new=AsyncMock(return_value=media())), \
             patch("backend.engine.inspect_source", new=snapshot):
            result = await self.engine.execute("inspect-video", {"video": str(video)})
        self.assertEqual(result["durationMs"], 600_000)
        self.assertEqual(result["media"]["pixelFormat"], "yuv420p")
        self.assertEqual(result["media"]["bitrateKbps"], 14567)


if __name__ == "__main__":
    unittest.main()
