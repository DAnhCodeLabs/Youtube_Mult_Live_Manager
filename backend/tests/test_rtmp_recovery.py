from __future__ import annotations

import asyncio
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.config_store import ConfigStore
from backend.manager import StreamManager
from backend.models import StreamConfig
from backend.session_store import SessionStore


class LocalRtmpRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_receiver_outage_retries_and_recovers_same_247_session(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        if not ffmpeg.is_file():
            self.skipTest("Bundled FFmpeg is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source = work / "chaos-source.mp4"
            generated = subprocess.run(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=550:sample_rate=48000",
                    "-t", "0.8", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-y", str(source),
                ],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            base_url = f"rtmp://127.0.0.1:{port}/live"
            output_url = f"{base_url}/chaos-key"
            receivers: list[subprocess.Popen[bytes]] = []

            def start_receiver() -> subprocess.Popen[bytes]:
                receiver = subprocess.Popen(
                    [
                        str(ffmpeg), "-hide_banner", "-loglevel", "warning",
                        "-listen", "1", "-rw_timeout", "12000000", "-i", output_url,
                        "-f", "null", "-",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                receivers.append(receiver)
                return receiver

            async def wait_until(predicate, timeout: float, message: str) -> None:
                deadline = asyncio.get_running_loop().time() + timeout
                while not predicate():
                    if asyncio.get_running_loop().time() >= deadline:
                        self.fail(message)
                    await asyncio.sleep(0.05)

            events: list[tuple[str, dict]] = []

            async def emit(event: str, payload: dict) -> None:
                events.append((event, payload))

            manager = StreamManager(
                ConfigStore(work / "streams.json"),
                ffmpeg,
                work / "logs",
                emit,
                SessionStore(work / "runtime-state.json"),
            )
            first_receiver = start_receiver()
            await asyncio.sleep(0.35)
            with (
                patch("backend.manager.RTMP_SERVER", base_url),
                # Production FFmpeg phát progress mỗi 2 giây; stall threshold
                # test phải lớn hơn chu kỳ này để không tạo false positive.
                patch("backend.stream_monitor.PROGRESS_STALL_SECONDS", 3.0),
                patch("backend.stream_monitor.HEALTH_CHECK_INTERVAL_SECONDS", 0.2),
                patch("backend.manager.RETRY_DELAYS_SECONDS", (0.3, 0.5, 1.0)),
            ):
                try:
                    await manager.initialize()
                    created = await manager.add(
                        StreamConfig(
                            "Chaos recovery", str(source), "chaos-key", False,
                            "23-08-2026 23:59:00", "00:10:00", True, "Copy", "2500k",
                        )
                    )
                    runtime = manager.streams[created["id"]]
                    await manager.start(runtime.id)
                    await wait_until(
                        lambda: runtime.status == "Live" and runtime.last_output_us >= 0,
                        10,
                        "Initial RTMP session did not publish progress",
                    )
                    first_receiver.kill()
                    first_receiver.wait(timeout=5)
                    await wait_until(
                        lambda: runtime.status == "Retrying",
                        10,
                        "Watchdog did not move dead RTMP session to Retrying",
                    )
                    second_receiver = start_receiver()
                    await asyncio.sleep(0.25)
                    await wait_until(
                        lambda: runtime.status == "Live" and runtime.process is not None,
                        8,
                        "RTMP session did not recover after ingest returned",
                    )
                    self.assertGreaterEqual(runtime.retry_count, 1)
                    self.assertIn(runtime.config.uid, manager.session_store.load())  # type: ignore[union-attr]
                    await manager.stop(runtime.id)
                    if runtime.watch_task:
                        await asyncio.wait_for(runtime.watch_task, timeout=5)
                    self.assertEqual(runtime.status, "Stopped")
                    self.assertNotIn(runtime.config.uid, manager.session_store.load())  # type: ignore[union-attr]
                    # Receiver chỉ là fixture; cleanup có giới hạn thời gian, còn assertion nghiệp
                    # vụ nằm phía trên.
                    try:
                        second_receiver.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        second_receiver.kill()
                        second_receiver.wait(timeout=5)
                finally:
                    await manager.close(preserve_sessions=False)
                    for receiver in receivers:
                        if receiver.poll() is None:
                            receiver.kill()
                        receiver.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
