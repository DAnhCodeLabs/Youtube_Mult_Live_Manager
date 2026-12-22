"""End-to-end sessions over a real network socket, without YouTube or a stream key.

A loopback RTMP receiver (the project's own ffmpeg.exe in listen mode) stands in
for YouTube ingest. Each test drives the real StreamManager: real ffprobe
preflight, real FFmpeg publish with -re pacing, real retries and deadlines; then
measures what the receiver actually got.
"""
from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from backend import manager as manager_module
from backend.config_store import ConfigStore
from backend.manager import StreamManager
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore

ROOT = Path(__file__).resolve().parents[2]
FFMPEG = ROOT / "bin" / "ffmpeg.exe"
FFPROBE = ROOT / "bin" / "ffprobe.exe"
FAKE_KEY = "loopback-test-key-0001"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def media_seconds(path: Path) -> float:
    if not path.is_file() or path.stat().st_size == 0:
        return 0.0
    result = subprocess.run([str(FFPROBE), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                            capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
    try:
        return float(result.stdout.strip() or 0)
    except ValueError:
        return 0.0


class RtmpReceiver:
    """One loopback RTMP publish point that records exactly what arrives."""

    def __init__(self, port: int, output: Path) -> None:
        self.output = output
        self.process = subprocess.Popen(
            [str(FFMPEG), "-hide_banner", "-loglevel", "error", "-listen", "1",
             "-i", f"rtmp://127.0.0.1:{port}/live/{FAKE_KEY}", "-c", "copy", "-f", "flv", "-y", str(output)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        # The listener accepts exactly one publisher, so it is never probed; FFmpeg
        # binds the port well within this delay on a loaded machine.
        time.sleep(1.0)

    def drop(self) -> None:
        """Ingest closes the connection (like a server-side drop) and keeps what it received."""
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b"q")
                self.process.stdin.flush()
            except OSError:
                pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.kill()

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)

    def finish(self, timeout: float = 15) -> float:
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
        return media_seconds(self.output)


@unittest.skipUnless(sys.platform == "win32" and FFMPEG.is_file() and FFPROBE.is_file(), "needs the project's FFmpeg on Windows")
class LoopbackLiveTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = tempfile.TemporaryDirectory(prefix="streamnexa-e2e-")
        cls.clip = Path(cls.fixtures.name) / "clip.mp4"
        # 4 s H.264 yuv420p CFR 30 fps (1 s GOP) + AAC: exactly the copy-only contract.
        subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4",
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "30", "-keyint_min", "30",
                        "-sc_threshold", "0", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(cls.clip)],
                       check=True, timeout=120, creationflags=NO_WINDOW)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fixtures.cleanup()

    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-e2e-run-")
        self.root = Path(self.temporary.name)
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.manager = StreamManager(ConfigStore(self.root / "streams.json"), FFMPEG, self.root / "logs", emit,
                                     session_store=SessionStore(self.root / "runtime-state.json"))
        self.port = free_port()
        self.manager.ingest_server = f"rtmp://127.0.0.1:{self.port}/live"
        await self.manager.initialize()
        self.receivers: list[RtmpReceiver] = []

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        for receiver in self.receivers:
            receiver.kill()
        self.temporary.cleanup()

    def receiver(self, name: str, port: int | None = None) -> RtmpReceiver:
        receiver = RtmpReceiver(port or self.port, self.root / name)
        self.receivers.append(receiver)
        return receiver

    async def add(self, duration: str, *, backup: bool = False) -> int:
        config = StreamConfig("E2E", str(self.clip), FAKE_KEY, False, format_start_at(datetime.now()), duration,
                              False, "Copy", "20M", backup_ingest=backup)
        return (await self.manager.add(config))["id"]

    async def wait_for(self, predicate, timeout: float, label: str) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                stream = next(iter(self.manager.streams.values()))
                self.fail(f"timeout waiting for {label}; status={stream.status} sent={stream.session_media_sent_us}")
            await asyncio.sleep(0.1)

    def lifecycle(self) -> list[str]:
        return [payload["type"] for event, payload in self.events if event == "lifecycle"]

    def assert_no_secret_in_logs(self) -> None:
        for path in (self.root / "logs").glob("*.log"):
            self.assertNotIn(FAKE_KEY, path.read_text(encoding="utf-8", errors="replace"))
        self.assertNotIn(FAKE_KEY, str([payload for event, payload in self.events if event in {"log", "lifecycle"}]))

    async def test_timed_session_stops_at_requested_media_duration(self) -> None:
        receiver = self.receiver("once.flv")
        stream_id = await self.add("00:00:06.000")
        started = time.monotonic()
        await self.manager.start(stream_id)
        stream = self.manager.streams[stream_id]
        await self.wait_for(lambda: stream.status == "Ended", 30, "completion")
        received = receiver.finish()
        self.assertGreaterEqual(stream.session_media_sent_us, 6_000_000)
        self.assertAlmostEqual(received, 6.0, delta=0.4, msg=f"receiver got {received:.3f}s")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.lifecycle()[-2:], ["started", "completed"])
        self.assertFalse(stream.deadline_reached)
        self.assert_no_secret_in_logs()

    async def test_outage_recovers_and_sends_only_the_missing_media(self) -> None:
        first = self.receiver("part1.flv")
        # Failover is on, but a drop after media flowed must retry the same ingest:
        # nothing listens on the backup address, so a wrong switch would never finish.
        self.manager.backup_ingest_server = f"rtmp://127.0.0.1:{free_port()}/live"
        stream_id = await self.add("00:00:12.000", backup=True)
        await self.manager.start(stream_id)
        stream = self.manager.streams[stream_id]
        await self.wait_for(lambda: stream.session_media_sent_us >= 4_000_000, 20, "4 s of media")
        first.drop()  # ingest drops the connection mid-session
        await self.wait_for(lambda: stream.status == "Retrying", 20, "retry")
        sent_before_outage = stream.session_media_sent_us
        second = self.receiver("part2.flv")  # ingest comes back on the same address
        await self.wait_for(lambda: stream.status == "Ended", 45, "completion after recovery")
        part1, part2 = media_seconds(first.output), second.finish()
        total = part1 + part2
        # Nothing is replayed: the second attempt carries only what was still missing.
        self.assertAlmostEqual(part2, 12.0 - sent_before_outage / 1_000_000, delta=0.6, msg=f"part2={part2:.3f}")
        self.assertGreater(total, 11.0, msg=f"received {part1:.3f}+{part2:.3f}")
        self.assertLess(total, 12.8, msg=f"received {part1:.3f}+{part2:.3f}")
        self.assertGreaterEqual(stream.session_media_sent_us, 12_000_000)
        self.assertGreaterEqual(stream.retry_count, 1)
        self.assertFalse(stream.ingest_backup_active)
        kinds = self.lifecycle()
        self.assertIn("retrying", kinds)
        self.assertEqual(kinds.count("started"), 1)
        self.assertLess(kinds.index("started"), kinds.index("retrying"))
        self.assertEqual(kinds.count("recovered"), 1)
        self.assertEqual(kinds[-1], "completed")
        self.assert_no_secret_in_logs()

    async def test_unreachable_primary_fails_over_to_backup_ingest(self) -> None:
        backup_port = free_port()
        self.manager.backup_ingest_server = f"rtmp://127.0.0.1:{backup_port}/live"
        backup = self.receiver("backup.flv", backup_port)  # nothing listens on the primary address
        with patch.object(manager_module, "RETRY_DELAYS_SECONDS", (0.3, 0.5, 1.0)):
            stream_id = await self.add("00:00:06.000", backup=True)
            await self.manager.start(stream_id)
            stream = self.manager.streams[stream_id]
            await self.wait_for(lambda: stream.status == "Ended", 45, "completion on the backup ingest")
        received = backup.finish()
        self.assertAlmostEqual(received, 6.0, delta=0.4, msg=f"backup got {received:.3f}s")
        self.assertTrue(stream.ingest_backup_active)
        self.assertEqual(stream.retry_count, manager_module.INGEST_FAILOVER_AFTER)
        # Attempts that never reached any ingest are neither "started" nor "recovered":
        # exactly one recovery is reported, when the backup actually accepts media.
        kinds = [kind for kind in self.lifecycle() if kind != "scheduled"]
        self.assertNotIn("started", kinds)
        self.assertEqual(kinds.count("recovered"), 1)
        self.assertEqual(kinds.count("retrying"), manager_module.INGEST_FAILOVER_AFTER)
        self.assertEqual(kinds[-1], "completed")
        warnings = [payload["message"] for event, payload in self.events if event == "log" and payload.get("level") == "WARN"]
        self.assertTrue(any("chuyển sang server dự phòng" in message for message in warnings), warnings)
        self.assert_no_secret_in_logs()

    async def test_hard_cap_ends_a_session_whose_ingest_never_returns(self) -> None:
        # The recovery budget (30 min in production) is the last-resort breaker; shrunk to 3 s here.
        with patch.object(manager_module, "late_budget_seconds", lambda _config: 3.0), \
             patch.object(manager_module, "HARD_STOP_RESERVE_SECONDS", 0.5):
            receiver = self.receiver("cap.flv")
            stream_id = await self.add("00:00:06.000")
            await self.manager.start(stream_id)
            stream = self.manager.streams[stream_id]
            started = time.monotonic()
            await self.wait_for(lambda: stream.session_media_sent_us >= 2_000_000, 20, "2 s of media")
            receiver.kill()  # ingest never comes back
            await self.wait_for(lambda: stream.status == "Ended", 30, "hard-cap completion")
            elapsed = time.monotonic() - started
        self.assertTrue(stream.deadline_reached)
        self.assertEqual(self.lifecycle()[-1], "completed_degraded")
        # Planned end (~6 s) + 3 s budget + process shutdown margin: never an open-ended session.
        self.assertLess(elapsed, 6 + 3 + 6)
        self.assertIsNone(stream.process)


if __name__ == "__main__":
    unittest.main()
