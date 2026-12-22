from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from fractions import Fraction
from unittest.mock import AsyncMock, patch

from backend.engine import StreamingEngine
from backend.manager import BusinessError
from backend.media import AudioStream, MediaInfo, VideoStream


class StreamingEngineDriveJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.video = self.root / "downloaded.mp4"
        self.video.write_bytes(b"video")
        (self.root / "ffmpeg.exe").write_bytes(b"runtime")
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.emit = emit
        self.engines: list[StreamingEngine] = []
        self.probe_patch = patch(
            "backend.manager.probe_media",
            new=AsyncMock(
                return_value=MediaInfo(
                    VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                    AudioStream("aac", 48_000, 2),
                )
            ),
        )
        self.probe_patch.start()

    async def asyncTearDown(self) -> None:
        for engine in reversed(self.engines):
            if not engine.closing:
                await engine.close(preserve_sessions=True)
        self.probe_patch.stop()
        self.temporary.cleanup()

    def create_engine(self) -> StreamingEngine:
        engine = StreamingEngine(
            self.root / "streams.json",
            self.root / "ffmpeg.exe",
            self.root / "logs",
            self.emit,
        )
        self.engines.append(engine)
        return engine

    @staticmethod
    def stream_input() -> dict:
        return {
            "name": "Drive durable",
            "video": "",
            "streamKey": "secret-key",
            "schedule": False,
            "startAt": "23-08-2026 23:59:00",
            "duration": "00:10:00.000",
            "run247": False,
            "mode": "Copy",
            "bitrate": "2500k",
        }

    async def wait_until(self, predicate, timeout: float = 2) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Condition did not become true before timeout")
            await asyncio.sleep(0.01)

    async def test_job_survives_engine_close_and_finishes_after_restart_without_ui(self) -> None:
        first = self.create_engine()
        await first.initialize()
        queued = await first.queue_drive_stream(
            {
                "stream": self.stream_input(),
                "url": "https://drive.google.com/file/d/abcdefghijk/view",
                "clientId": "drive-durable-test",
            }
        )
        self.assertEqual(queued["job"]["status"], "countdown")
        await first.close(preserve_sessions=True)

        second = self.create_engine()
        job = second.drive_jobs["drive-durable-test"]
        job["beginAt"] = (datetime.now() - timedelta(seconds=1)).isoformat()
        second._save_drive_jobs()
        second.downloads.start = AsyncMock(return_value={"downloadId": "drive-durable-test"})  # type: ignore[method-assign]
        second.downloads.wait = AsyncMock(return_value=self.video)  # type: ignore[method-assign]
        await second.initialize()
        await self.wait_until(lambda: len(second.manager.streams) == 1)

        runtime = second.manager.streams[1]
        self.assertEqual(runtime.config.video, str(self.video))
        self.assertEqual(runtime.status, "Ready")
        self.assertEqual(second.drive_jobs, {})

    async def test_cancelled_countdown_is_committed_and_not_recovered(self) -> None:
        engine = self.create_engine()
        await engine.initialize()
        await engine.queue_drive_stream(
            {
                "stream": self.stream_input(),
                "url": "https://drive.google.com/open?id=abcdefghijk",
                "clientId": "drive-cancel-test",
            }
        )
        await engine.cancel_drive_job("drive-cancel-test")
        self.assertEqual(engine.drive_jobs, {})
        self.assertEqual(engine.drive_job_store.load(), {})

    async def test_invalid_drive_job_is_rejected_before_journal_write(self) -> None:
        engine = self.create_engine()
        await engine.initialize()
        payload = self.stream_input()
        payload["streamKey"] = ""
        with self.assertRaises(BusinessError) as raised:
            await engine.queue_drive_stream(
                {"stream": payload, "url": "https://example.com/file.mp4", "clientId": "invalid-drive-job"}
            )
        self.assertEqual(raised.exception.code, "STREAM_KEY_REQUIRED")
        self.assertEqual(engine.drive_jobs, {})


if __name__ == "__main__":
    unittest.main()
