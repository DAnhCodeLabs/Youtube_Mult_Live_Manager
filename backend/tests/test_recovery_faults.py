"""Faults that must never end, freeze or spin a live: a missing playlist video, a harmless source
warning before a network drop, and a state file that cannot be written for a moment."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import manager as manager_module
from backend.config_store import ConfigStore
from backend.manager import StreamManager
from backend.media import AudioStream, MediaInfo, VideoStream
from backend.models import RuntimeStream, StreamConfig
from backend.session_store import SessionStore
from backend.single_pass import SourceSnapshot
from backend.stream_errors import is_permanent_ffmpeg_error

# Real FFmpeg 9.0.1 output.
AUDIO_GLITCH = [
    "[aac @ 000001b27c607280] channel element 3.7 is not allocated",
    "[aist#0:1/aac @ 000001b27c609600] [dec:aac @ 000001b27c616740] Error submitting packet to decoder: "
    "Invalid data found when processing input",
]
NETWORK_DROP = ["[out#0/flv @ 000001f0e9824580] Error writing trailer: Error number -10054 occurred"]
MISSING_INPUT = [
    "[in#0 @ 0000021cb98525c0] Error opening input: No such file or directory",
    "Error opening input file nofile.mp4.",
    "Error opening input files: No such file or directory",
]


class PermanentErrorTests(unittest.TestCase):
    def test_harmless_source_warning_does_not_condemn_a_network_drop(self) -> None:
        self.assertFalse(is_permanent_ffmpeg_error(AUDIO_GLITCH + NETWORK_DROP, media_sent=True))
        self.assertFalse(is_permanent_ffmpeg_error(AUDIO_GLITCH + NETWORK_DROP, media_sent=False))

    def test_a_blocked_or_garbled_ingest_is_not_a_source_error(self) -> None:
        for reason in ("Permission denied", "Invalid data found when processing input", "No such file or directory"):
            with self.subTest(reason=reason):
                lines = [f"[out#0/flv @ 0] Error opening output rtmps://host/live2/***: {reason}",
                         "Error opening output file rtmps://host/live2/***.", f"Error opening output files: {reason}"]
                self.assertFalse(is_permanent_ffmpeg_error(lines))
                self.assertFalse(is_permanent_ffmpeg_error(lines, strict_decode=True))

    def test_real_source_configuration_and_key_errors_stay_permanent(self) -> None:
        for lines in (MISSING_INPUT, ["Unknown encoder 'nope'"], ["Stream map '' matches no streams."],
                      ["[rtmps @ 0] Server error: 403 Forbidden"], ["Authentication failed"]):
            with self.subTest(lines=lines):
                self.assertTrue(is_permanent_ffmpeg_error(lines))

    def test_unreadable_source_stays_permanent_even_after_media_flowed(self) -> None:
        self.assertTrue(is_permanent_ffmpeg_error(
            ["[in#0/mov @ 0] Error during demuxing: Invalid data found when processing input"], media_sent=True))
        # A network folder that vanished is worth another try; the next open decides.
        self.assertFalse(is_permanent_ffmpeg_error(["[in#0/mov @ 0] Error during demuxing: I/O error"], media_sent=True))

    def test_single_pass_decode_error_is_the_cause_of_its_exit(self) -> None:
        # Single pass runs with -xerror: the first decode error ends FFmpeg, retrying replays it forever.
        self.assertTrue(is_permanent_ffmpeg_error(AUDIO_GLITCH, media_sent=True, strict_decode=True))


class RecoveryFaultTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-faults-")
        self.root = Path(self.temporary.name)
        self.videos = []
        for name in ("a", "b", "c"):
            folder = self.root / name
            folder.mkdir()
            path = folder / f"{name}.mp4"
            path.write_bytes(b"synthetic")
            self.videos.append(path)
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        media = MediaInfo(VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                          AudioStream("aac", 48_000, 2), duration_seconds=10)
        stat = self.videos[0].stat()
        snapshot = SourceSnapshot(stat.st_size, stat.st_mtime_ns, 300, 30, 1, 0, 0)
        self.patches = [
            patch("backend.manager.probe_media", new=AsyncMock(return_value=media)),
            patch("backend.manager.inspect_source", new=AsyncMock(return_value=snapshot)),
            patch("backend.manager.seek_point", new=AsyncMock(return_value=(0, 0.0))),
            # The stand-in for FFmpeg waits for `q`, like a live that keeps running.
            patch("backend.manager.build_ffmpeg_args", side_effect=self.fake_arguments),
        ]
        self.launched: list[str] = []
        for item in self.patches:
            item.start()
        self.manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable), self.root / "logs",
                                     emit, SessionStore(self.root / "runtime-state.json"))
        await self.manager.initialize()

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        for item in self.patches:
            item.stop()
        self.temporary.cleanup()

    def fake_arguments(self, *_args, video_path: str, **_kwargs) -> list[str]:
        self.launched.append(Path(video_path).name)
        return ["-c", "import sys; sys.stdin.readline()"]

    async def add(self, mode: str, *, playlist: bool = False) -> RuntimeStream:
        paths = [str(path) for path in self.videos]
        config = StreamConfig("Fault", paths[0], "abcd-1234", False, "01-01-2030 00:00:00", "00:00:10",
                              mode == "repeat_forever", "Copy", "20M", playback_mode=mode, playlist=paths if playlist else [])
        stream = self.manager.streams[(await self.manager.add(config))["id"]]
        self.manager._begin_session(stream)
        if stream.config.once:
            stream.once_source = stream.prepared_once_source
        if not stream.config.run247:
            self.manager._initialize_media_target(stream)
        self.manager._persist_intent(stream, "running")
        stream.session_started_at = datetime.now()
        return stream

    def exited(self, stream: RuntimeStream) -> SimpleNamespace:
        stream.process = SimpleNamespace(returncode=0, pid=1)
        stream.status = "Live"
        return stream.process

    async def wait_for(self, predicate, label: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"timeout waiting for {label}")
            await asyncio.sleep(0.02)

    def lifecycle(self) -> list[str]:
        return [payload["type"] for event, payload in self.events if event == "lifecycle"]

    def broken_store(self):
        return patch.object(self.manager.session_store, "save", side_effect=OSError(28, "No space left on device"))

    # ------------------------------------------------------------ missing playlist video
    async def hand_over(self, missing: list[int]) -> RuntimeStream:
        stream = await self.add("repeat_forever", playlist=True)
        self.manager._playlist_current_path(stream)
        for index in missing:
            self.videos[index].unlink()
            self.videos[index].parent.rmdir()
        stream.playlist_position, stream.status, stream.transition_pending = 1, "Live", "next"
        await self.wait_for(lambda: stream.process is not None or stream.status not in {"Live"}, "hand-over")
        return stream

    async def test_video_missing_elsewhere_in_the_list_does_not_end_the_live(self) -> None:
        stream = await self.hand_over([2])
        self.assertEqual((stream.status, self.launched), ("Live", ["b.mp4"]))
        self.assertIn(stream.config.uid, self.manager.session_intents)

    async def test_missing_next_video_is_skipped(self) -> None:
        stream = await self.hand_over([1])
        self.assertEqual((stream.status, self.launched, stream.playlist_position), ("Live", ["c.mp4"], 2))
        self.assertTrue(any("bỏ qua video b.mp4" in payload.get("message", "") for _event, payload in self.events))

    async def test_missing_folder_of_the_first_video_does_not_block_the_others(self) -> None:
        stream = await self.hand_over([0])
        self.assertEqual((stream.status, self.launched), ("Live", ["b.mp4"]))

    async def test_list_without_any_playable_video_ends_in_error(self) -> None:
        stream = await self.hand_over([0, 1, 2])
        self.assertEqual((stream.status, self.launched), ("Error", []))
        self.assertEqual(self.lifecycle(), ["failed"])

    # ------------------------------------------------- network drop after a source warning
    async def test_247_live_with_an_audio_glitch_survives_a_network_drop(self) -> None:
        stream = await self.add("repeat_forever")
        process = self.exited(stream)
        stream.last_output_us, stream.stderr_tail = 3_600_000_000, AUDIO_GLITCH + NETWORK_DROP
        await self.manager._finish_process(stream, process, 1)
        self.assertEqual((stream.status, stream.last_error_class), ("Retrying", "NETWORK_CONNECTION_RESET"))
        self.assertIn(stream.config.uid, self.manager.session_intents)

    # ----------------------------------------------------- state file briefly unwritable
    async def test_finished_live_completes_once_the_state_file_is_writable_again(self) -> None:
        for mode, playlist in (("repeat_duration", False), ("once", True)):
            with self.subTest(mode=mode), patch.object(manager_module, "ACTIVATION_RETRY_SECONDS", 0.2):
                self.events.clear()
                stream = await self.add(mode, playlist=playlist)
                process = self.exited(stream)
                stream.attempt_progress_ended = True
                if playlist:
                    self.manager._playlist_current_path(stream)
                    stream.playlist_position, stream.playlist_item_offset_us = 2, 10_000_000
                else:
                    stream.session_media_sent_us = stream.session_target_media_us
                with self.broken_store():
                    await self.manager._finish_process(stream, process, 0)
                    self.assertEqual((stream.status, stream.process), ("Finalizing", None))
                    await asyncio.sleep(0.5)
                    self.assertEqual(stream.status, "Finalizing")
                    self.assertNotIn("completed", self.lifecycle())
                await self.wait_for(lambda: stream.status == "Ended", "completion")
                self.assertEqual(self.lifecycle().count("completed"), 1)
                self.assertNotIn(stream.config.uid, self.manager.session_store.load())
                self.assertEqual(self.launched, [])

    async def test_permanent_failure_is_reported_once_the_state_file_is_writable_again(self) -> None:
        for mode in ("repeat_forever", "once"):
            with self.subTest(mode=mode), patch.object(manager_module, "ACTIVATION_RETRY_SECONDS", 0.2):
                self.events.clear()
                stream = await self.add(mode)
                process = self.exited(stream)
                stream.last_output_us, stream.stderr_tail = -1, list(MISSING_INPUT)
                with self.broken_store():
                    await self.manager._finish_process(stream, process, 1)
                    self.assertEqual(stream.status, "Finalizing")
                await self.wait_for(lambda: stream.status == "Error", "failure report")
                self.assertEqual(self.lifecycle(), ["failed"])
                self.assertEqual(self.launched, [])

    async def test_drop_while_the_state_file_is_unwritable_still_retries(self) -> None:
        stream = await self.add("repeat_forever")
        process = self.exited(stream)
        stream.last_output_us, stream.stderr_tail = 5_000_000, list(NETWORK_DROP)
        with self.broken_store():
            await self.manager._finish_process(stream, process, 1)
        self.assertEqual(stream.status, "Retrying")
        self.assertGreater(stream.retry_at_monotonic, time.monotonic())

    async def test_live_waiting_to_finalize_can_be_stopped_and_started_again(self) -> None:
        stream = await self.add("repeat_duration")
        process = self.exited(stream)
        stream.attempt_progress_ended, stream.session_media_sent_us = True, stream.session_target_media_us
        with self.broken_store():
            await self.manager._finish_process(stream, process, 0)
        self.manager.activation_not_before[stream.id] = time.monotonic() + 60
        await self.manager.stop(stream.id)
        self.assertEqual((stream.status, stream.pending_terminal), ("Stopped", None))

    async def test_unwritable_state_file_does_not_spin_the_scheduler(self) -> None:
        for status in ("Retrying", "Waiting"):
            with self.subTest(status=status), patch.object(manager_module, "ACTIVATION_RETRY_SECONDS", 0.5):
                stream = await self.add("once")
                with self.broken_store():
                    self.events.clear()
                    stream.retry_at_monotonic, stream.target_start = time.monotonic(), datetime.now()
                    stream.status = status
                    await asyncio.sleep(1.3)
                    errors = [payload for event, payload in self.events if event == "log" and payload["level"] == "ERROR"]
                    self.assertLessEqual(len(errors), 8)
                    self.assertGreaterEqual(len(errors), 2)  # it does keep trying
                self.launched.clear()
                await self.wait_for(lambda: stream.status == "Live", "launch after the disk recovered")
                await self.manager.stop(stream.id)
                await self.wait_for(lambda: stream.status == "Stopped", "stop")


if __name__ == "__main__":
    unittest.main()
