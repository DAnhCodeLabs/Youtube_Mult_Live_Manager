"""Real-network sessions for playlists and speed protection (loopback ingest, real FFmpeg).

The RtmpLab receiver accepts every reconnect and can throttle the uplink, so the engine's playlist
hand-overs, retries and slow-ingest reconnects are measured on what actually arrived.
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import manager as manager_module
from backend import speed_guard
from backend.config_store import ConfigStore
from backend.engine_settings import EngineSettingsStore
from backend.manager import StreamManager
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore
from backend.tests.rtmp_lab import FFMPEG, FFPROBE, NO_WINDOW, RtmpLab

KEY = "loopback-test-key-0002"
REPORT = bool(__import__("os").environ.get("STREAMNEXA_E2E_REPORT"))


def report(label: str, **values) -> None:
    if REPORT:
        print(f"\nE2E {label}: " + ", ".join(f"{key}={value}" for key, value in values.items()), file=sys.stderr)


def make_clip(path: Path, seconds: float, size: str = "640x360", frequency: int = 440, kbps: int = 1500) -> None:
    subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30",
                    "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000", "-t", str(seconds),
                    *(["-vf", "noise=alls=60:allf=t"] if kbps > 1500 else []),  # noise fills a real 8 Mbps
                    "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k", "-pix_fmt", "yuv420p", "-g", "30",
                    "-keyint_min", "30", "-sc_threshold", "0", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    str(path)], check=True, timeout=180, creationflags=NO_WINDOW)


@unittest.skipUnless(sys.platform == "win32" and FFMPEG.is_file() and FFPROBE.is_file(), "needs the project's FFmpeg on Windows")
class PlaylistAndSpeedLiveTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = tempfile.TemporaryDirectory(prefix="streamnexa-e2e-pl-")
        root = Path(cls.fixtures.name)
        cls.clips = {}
        for name, seconds, frequency in (("a3", 3, 330), ("b4", 4, 440), ("c5", 5, 550), ("long12", 12, 660)):
            cls.clips[name] = root / f"{name}.mp4"
            make_clip(cls.clips[name], seconds, frequency=frequency)
        # Slow-link lengths need a real bitrate: the relay's own buffers hold over a second of a 1.5 Mbps clip.
        for name, seconds in (("heavy5", 5), ("heavy12", 12)):
            cls.clips[name] = root / f"{name}.mp4"
            make_clip(cls.clips[name], seconds, kbps=8000)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fixtures.cleanup()

    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-e2e-pl-run-")
        self.root = Path(self.temporary.name)
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.manager = StreamManager(ConfigStore(self.root / "streams.json"), FFMPEG, self.root / "logs", emit,
                                     session_store=SessionStore(self.root / "runtime-state.json"))
        self.manager.settings = EngineSettingsStore(self.root / "engine-settings.json")
        self.labs: dict[int, RtmpLab] = {}
        lab_for = self.labs
        original = StreamManager._ingest_base

        def ingest_base(manager, stream):
            lab = lab_for.get(stream.id)
            return lab.url if lab else original(manager, stream)

        self.ingest_patch = patch.object(StreamManager, "_ingest_base", ingest_base)
        self.ingest_patch.start()
        await self.manager.initialize()

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        for lab in self.labs.values():
            await lab.close()
        self.ingest_patch.stop()
        self.temporary.cleanup()

    async def add(self, name: str, videos: list[Path], *, duration: str = "00:01:00", mode: str = "repeat_duration",
                  order: str = "sequential") -> int:
        paths = [str(video) for video in videos]
        key = f"{KEY}-{len(self.manager.streams)}"  # one YouTube key carries one live at a time
        config = StreamConfig(name, paths[0], key, False, format_start_at(datetime.now()), duration,
                              mode == "repeat_forever", "Copy", "20M", playback_mode=mode,
                              playlist=paths if len(paths) > 1 else [], playlist_order=order)
        stream_id = (await self.manager.add(config))["id"]
        self.labs[stream_id] = await RtmpLab(self.root, key, name=f"s{stream_id}").start()
        return stream_id

    async def wait_for(self, predicate, timeout: float, label: str) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                states = {stream.id: (stream.status, stream.session_media_sent_us) for stream in self.manager.streams.values()}
                self.fail(f"timeout waiting for {label}; {states}")
            await asyncio.sleep(0.1)

    def lifecycle(self, stream_id: int) -> list[str]:
        uid = self.manager.streams[stream_id].config.uid
        return [payload["type"] for event, payload in self.events if event == "lifecycle" and payload.get("streamUid") == uid]

    def speed_kinds(self) -> list[str]:
        return [payload.get("kind") for event, payload in self.events if event == "log" and payload.get("category") == "speed"]

    async def test_many_drops_and_an_outage_keep_single_pass_lengths(self) -> None:
        # On the old code every drop added its replay (and every failed reconnect one more keyframe interval).
        for label, videos in (("list", ["long12", "c5", "long12"]), ("one", ["long29"])):
            with self.subTest(label), patch.object(manager_module, "RETRY_DELAYS_SECONDS", (0.4,)):
                if label == "one":
                    self.clips["long29"] = self.root / "long29.mp4"
                    make_clip(self.clips["long29"], 29)
                stream_id = await self.add(label, [self.clips[name] for name in videos], mode="once")
                stream, lab = self.manager.streams[stream_id], self.labs[stream_id]
                await self.manager.start(stream_id)
                for number, point in enumerate((3.8, 7.9, 10.7, 14.6, 19.8, 23.7)):
                    await self.wait_for(lambda: stream.session_media_sent_us > point * 1e6 and stream.last_output_us > 1e6,
                                        40, f"drop {number}")
                    lab.refuse = number == 2
                    lab.drop_current = True
                    if lab.refuse:
                        await self.wait_for(lambda: stream.retry_streak >= 5, 20, "failed reconnects")
                        lab.refuse = False
                await self.wait_for(lambda: stream.status == "Ended", 60, "end")
                self.assertAlmostEqual(sum(await lab.parts()), 29.0, delta=3.0)

    async def test_video_deleted_during_the_live_is_skipped(self) -> None:
        gone = self.root / "gone" / "b4.mp4"
        gone.parent.mkdir()
        shutil.copy2(self.clips["b4"], gone)
        stream_id = await self.add("Deleted", [self.clips["a3"], gone, self.clips["c5"]], mode="once")
        stream = self.manager.streams[stream_id]
        await self.manager.start(stream_id)
        await self.wait_for(lambda: stream.session_media_sent_us > 0, 20, "first video on air")
        gone.unlink()
        await self.wait_for(lambda: stream.status in {"Ended", "Error"}, 60, "end of the list")
        self.assertEqual(stream.status, "Ended")
        parts = await self.labs[stream_id].parts()
        self.assertEqual(len(parts), 2, parts)
        for got, expected in zip(parts, (3.0, 5.0)):
            self.assertAlmostEqual(got, expected, delta=0.35, msg=f"parts={parts}")

    async def test_network_drop_after_an_audio_glitch_is_recovered(self) -> None:
        damaged = self.root / "glitch.mp4"
        subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y", "-i", str(self.clips["a3"]), "-c", "copy",
                        "-bsf:a", "noise=amount='if(eq(mod(n,90),45),1,0)'", str(damaged)],
                       check=True, timeout=60, creationflags=NO_WINDOW)
        stream_id = await self.add("Glitch", [damaged], mode="repeat_forever")
        stream = self.manager.streams[stream_id]
        await self.manager.start(stream_id)
        await self.wait_for(lambda: any("Invalid data found" in line for line in stream.stderr_tail)
                            and stream.session_media_sent_us > 4_000_000, 30, "a glitch FFmpeg played through")
        self.labs[stream_id].drop_current = True
        await self.wait_for(lambda: "recovered" in self.lifecycle(stream_id) or stream.status == "Error", 40, "recovery")
        self.assertEqual(stream.status, "Live")
        self.assertNotIn("failed", self.lifecycle(stream_id))

    async def test_playlist_single_pass_plays_each_video_once_in_order(self) -> None:
        stream_id = await self.add("Pass", [self.clips["a3"], self.clips["b4"], self.clips["c5"]], mode="once")
        stream = self.manager.streams[stream_id]
        await self.manager.start(stream_id)
        await self.wait_for(lambda: stream.status == "Ended", 60, "end of the list")
        parts = await self.labs[stream_id].parts()
        self.assertEqual(len(parts), 3, parts)
        for got, expected in zip(parts, (3.0, 4.0, 5.0)):
            self.assertAlmostEqual(got, expected, delta=0.35, msg=f"parts={parts}")
        kinds = self.lifecycle(stream_id)
        self.assertEqual(kinds.count("started"), 1)
        self.assertNotIn("retrying", kinds)
        self.assertNotIn("recovered", kinds)
        self.assertEqual(kinds[-1], "completed")
        self.assertEqual(stream.retry_count, 0)
        gaps = self.labs[stream_id].gaps()
        report("single-pass", parts=[round(p, 2) for p in parts], gaps=[round(g, 2) for g in gaps],
               extended=round(stream.playlist_gap_seconds, 2))
        self.assertTrue(all(gap < 3.0 for gap in gaps), f"hand-over gaps {gaps}")
        self.assertGreater(stream.playlist_gap_seconds, 0)

    async def test_timed_playlist_loops_the_list_and_stops_at_the_exact_duration(self) -> None:
        stream_id = await self.add("Loop", [self.clips["a3"], self.clips["b4"]], duration="00:00:12.000")
        stream = self.manager.streams[stream_id]
        await self.manager.start(stream_id)
        await self.wait_for(lambda: stream.status == "Ended", 60, "timed end")
        parts = await self.labs[stream_id].parts()
        report("timed-loop", parts=[round(p, 2) for p in parts], total=round(sum(parts), 2))
        self.assertAlmostEqual(sum(parts), 12.0, delta=0.5, msg=f"parts={parts}")
        # 3 + 4 + 3 + (2 of the 4 s video): the list loops in order and the last video is cut on time.
        self.assertEqual(len(parts), 4, parts)
        for got, expected in zip(parts, (3.0, 4.0, 3.0, 2.0)):
            self.assertAlmostEqual(got, expected, delta=0.4, msg=f"parts={parts}")
        self.assertFalse(stream.deadline_reached)

    async def test_hand_over_gaps_are_made_up_so_the_timed_live_lasts_its_duration(self) -> None:
        # Slow hand-overs (2.5 s each): the live still carries exactly its 12 s; it just ends later.
        stream_id = await self.add("Gaps", [self.clips["a3"], self.clips["b4"]], duration="00:00:12.000")
        stream = self.manager.streams[stream_id]
        original_launch = StreamManager._launch

        async def slow_hand_over(manager, target, **kwargs):
            if target.transition_pending == "next":
                await asyncio.sleep(2.5)
            return await original_launch(manager, target, **kwargs)

        with patch.object(StreamManager, "_launch", slow_hand_over):
            await self.manager.start(stream_id)
            await self.wait_for(lambda: stream.status == "Ended", 60, "end")
        parts = await self.labs[stream_id].parts()
        report("gaps-made-up", parts=[round(p, 2) for p in parts], gaps=round(stream.playlist_gap_seconds, 2))
        self.assertGreater(stream.playlist_gap_seconds, 5.0)
        self.assertAlmostEqual(sum(parts) - 0.08 * len(parts), 12.0, delta=0.5, msg=f"parts={parts}")
        self.assertFalse(stream.deadline_reached)
        self.assertEqual(self.lifecycle(stream_id)[-1], "completed")

    async def test_recovery_budget_still_stops_a_live_that_cannot_recover(self) -> None:
        # Last-resort breaker: with the budget shrunk to 4 s, gaps that exceed it end the live at its
        # hard end (it never runs open-ended), reported as degraded.
        stream_id = await self.add("Cap", [self.clips["a3"], self.clips["b4"]], duration="00:00:12.000")
        stream = self.manager.streams[stream_id]
        original_launch = StreamManager._launch

        async def slow_hand_over(manager, target, **kwargs):
            if target.transition_pending == "next":
                await asyncio.sleep(2.5)
            return await original_launch(manager, target, **kwargs)

        with patch.object(manager_module, "late_budget_seconds", lambda _config: 4.0), \
             patch.object(manager_module, "HARD_STOP_RESERVE_SECONDS", 1.0), \
             patch.object(StreamManager, "_launch", slow_hand_over):
            await self.manager.start(stream_id)
            await self.wait_for(lambda: stream.hard_end_at is not None, 20, "first launch")
            cap = stream.hard_end_at
            await self.wait_for(lambda: stream.status == "Ended", 60, "end at the hard end")
            ended = datetime.now()
        self.assertEqual(stream.hard_end_at, cap)
        self.assertLessEqual(ended, cap + timedelta(seconds=0.5))
        self.assertTrue(stream.deadline_reached)
        self.assertEqual(self.lifecycle(stream_id)[-1], "completed_degraded")

    async def test_long_network_loss_is_made_up_to_the_full_duration(self) -> None:
        # The network is gone for 70 s (longer than the old +50 s cap) in the middle of a 20 s timed
        # live; when it returns the live sends exactly the rest: 20 s in total on the receiver.
        stream_id = await self.add("Outage", [self.clips["long12"]], duration="00:00:20.000")
        stream = self.manager.streams[stream_id]
        lab = self.labs[stream_id]
        with patch.object(manager_module, "RETRY_DELAYS_SECONDS", (2.0, 2.0, 2.0, 5.0)):
            await self.manager.start(stream_id)
            await self.wait_for(lambda: stream.session_media_sent_us >= 8_000_000, 30, "8 s sent")
            lab.refuse = True
            lab.drop_current = True
            await asyncio.sleep(70)
            lab.refuse = False
            lab.drop_current = False
            await self.wait_for(lambda: stream.status == "Ended", 90, "end after the outage")
        parts = await lab.parts()
        received = sum(parts) - 0.08 * len(parts)
        report("long-outage", parts=[round(p, 2) for p in parts], received=round(received, 2))
        self.assertAlmostEqual(received, 20.0, delta=1.5, msg=f"parts={parts}")
        self.assertFalse(stream.deadline_reached)
        self.assertEqual(self.lifecycle(stream_id)[-1], "completed")

    async def test_keyframe_resolver_matches_the_gop(self) -> None:
        from backend.single_pass import keyframe_at_or_before_us
        clip = self.clips["long12"]  # 30 fps, keyframe every 30 frames = every 1 s
        self.assertEqual(await keyframe_at_or_before_us(FFPROBE, clip, 0), 0)
        for target_us, expected_us in ((2_500_000, 2_000_000), (7_000_000, 7_000_000), (7_999_000, 7_000_000)):
            got = await keyframe_at_or_before_us(FFPROBE, clip, target_us)
            self.assertAlmostEqual(got, expected_us, delta=40_000, msg=f"target {target_us}")
            self.assertLessEqual(got, target_us + 1_000)  # never after the target: replay, never skip

    async def test_drop_mid_video_resumes_that_video_not_the_list(self) -> None:
        stream_id = await self.add("Resume", [self.clips["long12"], self.clips["a3"]], mode="once")
        stream = self.manager.streams[stream_id]
        lab = self.labs[stream_id]
        with patch.object(manager_module, "RETRY_DELAYS_SECONDS", (0.5, 1.0)):
            await self.manager.start(stream_id)
            await self.wait_for(lambda: stream.playlist_item_offset_us >= 8_500_000, 30, "8.5 s into the first video")
            lab.drop_current = True
            await self.wait_for(lambda: stream.status == "Ended", 60, "end after the drop")
        parts = await lab.parts()
        report("drop-resume", parts=[round(p, 2) for p in parts])
        self.assertEqual(len(parts), 3, parts)
        # The resumed attempt rewinds at most a few seconds into the same video, then the second video plays.
        self.assertGreater(parts[0], 7.5)
        self.assertLess(parts[1], 12.0 - 2.0, msg=f"resumed from the start? parts={parts}")
        self.assertGreater(parts[1], 3.0, msg=f"parts={parts}")
        self.assertAlmostEqual(parts[2], 3.0, delta=0.35, msg=f"parts={parts}")
        self.assertGreaterEqual(parts[0] + parts[1], 12.0 - 0.5, msg=f"no content skipped: {parts}")
        self.assertLessEqual(parts[0] + parts[1], 12.0 + 3.5, msg=f"replay must stay a couple of seconds: {parts}")
        self.assertIn("retrying", self.lifecycle(stream_id))

    async def test_short_stall_is_caught_up_without_reconnecting(self) -> None:
        stream_id = await self.add("Stall", [self.clips["heavy5"]], duration="00:00:45.000")
        stream = self.manager.streams[stream_id]
        lab = self.labs[stream_id]
        started = time.monotonic()
        await self.manager.start(stream_id)
        await self.wait_for(lambda: stream.session_media_sent_us >= 6_000_000, 20, "6 s of media")
        lab.rate = 0
        await asyncio.sleep(8)
        lab.rate = None
        await self.wait_for(lambda: stream.status == "Ended", 90, "end")
        wall = time.monotonic() - started
        parts = await lab.parts()
        report("stall-catch-up", wall=round(wall, 2), delivered=round(parts[0], 2), attempts=stream.session_attempts)
        self.assertEqual(len(parts), 1, parts)
        # YouTube's length is the connected wall time, so that is what must match the entered 45 s.
        self.assertAlmostEqual(self.labs[stream_id].connected_seconds(), 45.0, delta=1.5)
        self.assertLess(wall, 45 + 3.0, f"wall={wall:.1f}s")
        self.assertEqual(stream.session_attempts, 1)
        # Without catch-up 8 s of content would be missing; the bounded catch-up repays part of it first.
        self.assertGreater(parts[0], 45 - 8 + 2.0)
        self.assertLessEqual(parts[0], 45.5)
        self.assertNotIn("slow_reconnect", self.speed_kinds())

    async def test_timed_live_on_a_slow_link_ends_on_time(self) -> None:
        # VPS log 2026-12-24: at 0.89x two one-hour lives became 1:01:16 and 1:01:17 on YouTube.
        single = await self.add("Slow one", [self.clips["heavy5"]], duration="00:00:30.000")
        several = await self.add("Slow list", [self.clips["heavy12"], self.clips["heavy12"]], duration="00:00:30.000")
        for stream_id in (single, several):
            self.labs[stream_id].rate = 850_000  # the clips need about 1 MB/s
            await self.manager.start(stream_id)
        await self.wait_for(lambda: all(self.manager.streams[i].status == "Ended" for i in (single, several)), 70, "end")
        for stream_id in (single, several):
            stream, lab = self.manager.streams[stream_id], self.labs[stream_id]
            sent = stream.session_media_sent_us / 1e6
            report("slow-timed", connected=round(lab.connected_seconds(), 2), sent=round(sent, 2))
            self.assertLess(sent, 27.0, "the link was not slow enough to prove anything")
            self.assertAlmostEqual(lab.connected_seconds(), 30.0, delta=2.0)
            self.assertAlmostEqual(stream.to_api()["mediaSentMs"] / 1_000, 30.0, delta=1.0)
            self.assertEqual(self.lifecycle(stream_id)[-1], "completed")
            self.assertNotIn("retrying", self.lifecycle(stream_id))

    async def test_shown_speed_follows_the_link_within_seconds(self) -> None:
        stream_id = await self.add("Watched", [self.clips["heavy5"]], duration="00:05:00.000")
        stream, lab = self.manager.streams[stream_id], self.labs[stream_id]
        shown = lambda: next(((item["speedNow"], item["lagNowMs"] / 1_000) for event, payload in reversed(self.events) if event == "state"
                              for item in payload["streams"] if item["id"] == stream_id), (None, 0))
        await self.manager.start(stream_id)
        await self.wait_for(lambda: shown()[0] is not None, 20, "first speed")
        await self.wait_for(lambda: 0.97 <= shown()[0] <= 1.03 and shown()[1] < 1, 12, "smooth")
        steady = []
        for _ in range(12):
            await asyncio.sleep(0.5)
            steady.append(shown()[0])
        self.assertTrue(all(0.95 <= speed <= 1.05 for speed in steady), steady)
        lab.rate = 600_000  # the clip needs about 1 MB/s
        started = time.monotonic()
        await self.wait_for(lambda: shown()[0] < 0.9, 12, "slow")
        slow_after = time.monotonic() - started
        lab.rate = 0  # the connection hangs: FFmpeg reports nothing at all
        await self.wait_for(lambda: shown()[0] < 0.1, 20, "stalled speed falls to zero")
        self.assertGreater(shown()[1], 5)
        lab.rate = None
        await self.wait_for(lambda: shown()[0] is not None and shown()[0] > 1.03, 20, "catching up")
        report("shown-speed", steady=(min(steady), max(steady)), slow_after=round(slow_after, 1))
        await self.manager.stop(stream_id)

    async def test_single_pass_on_a_slow_link_is_never_cut(self) -> None:
        stream_id = await self.add("Once slow", [self.clips["heavy12"]], mode="once")
        self.labs[stream_id].rate = 800_000
        await self.manager.start(stream_id)
        stream = self.manager.streams[stream_id]
        await self.wait_for(lambda: stream.status == "Ended", 60, "end")
        self.assertAlmostEqual(sum(await self.labs[stream_id].parts()), 12.0, delta=0.3)
        self.assertEqual(stream.slow_airtime_us, 0)

    async def _guard_fast(self):
        # Shrunk thresholds, but kept above the measurement noise of a healthy live: FFmpeg reports
        # progress every 2 s, so a perfectly fine live can read up to ~2 s of debt (2 s here once made
        # the healthy neighbour look slow and turned an isolated problem into an "uplink" diagnosis).
        # Production uses 15 s / 30 s, far above that noise.
        return patch.multiple(speed_guard, SPEED_GUARD_INTERVAL_SECONDS=1.0, WARMUP_SECONDS=4.0, SLOW_DEBT_SECONDS=3.5,
                              SLOW_GROWTH_SECONDS=1.5, GROWTH_WINDOW_SECONDS=4.0, RECONNECT_DEBT_SECONDS=5.0,
                              STUCK_WINDOW_SECONDS=6.0, MIN_REMAINING_SECONDS=5.0, MIN_HARD_CAP_SECONDS=5.0,
                              HOST_RECONNECT_SPACING_SECONDS=0.0, RECOVERED_DEBT_SECONDS=2.5)

    async def test_isolated_slow_link_is_reconnected_once_and_lasts_exactly(self) -> None:
        with await self._guard_fast():
            await self.manager.close()
            self.manager.closing = False
            await self.manager.initialize()
            slow_id = await self.add("Slow", [self.clips["heavy5"]], duration="00:00:40.000")
            fine_id = await self.add("Fine", [self.clips["b4"]], duration="00:00:40.000")
            # The first connection of "Slow" gets ~half the bitrate; the reconnect gets a clean link.
            self.labs[slow_id].rate = lambda index: 550_000 if index == 0 else None
            await self.manager.start(slow_id)
            await self.manager.start(fine_id)
            slow, fine = self.manager.streams[slow_id], self.manager.streams[fine_id]
            await self.wait_for(lambda: slow.status == "Ended" and fine.status == "Ended", 120, "both ended")
        slow_parts, fine_parts = await self.labs[slow_id].parts(), await self.labs[fine_id].parts()
        kinds = self.speed_kinds()
        report("isolated-slow", kinds=kinds, slow_parts=[round(p, 2) for p in slow_parts], fine=[round(p, 2) for p in fine_parts])
        self.assertIn("slow", kinds)
        self.assertEqual(kinds.count("slow_reconnect"), 1, kinds)
        self.assertIn("slow_recovered", kinds)
        self.assertNotIn("uplink", kinds)
        self.assertEqual(len(slow_parts), 2, slow_parts)
        # On air for exactly the entered time: the slow first connection counts in full, as on YouTube.
        self.assertAlmostEqual(self.labs[slow_id].connected_seconds(), 40.0, delta=1.5, msg=f"slow parts={slow_parts}")
        self.assertAlmostEqual((slow.session_media_sent_us + slow.slow_airtime_us) / 1e6, 40.0, delta=0.6)
        self.assertAlmostEqual(sum(slow_parts), slow.session_media_sent_us / 1e6, delta=1.0, msg=f"slow parts={slow_parts}")
        self.assertEqual(len(fine_parts), 1, fine_parts)
        self.assertAlmostEqual(fine_parts[0], 40.0, delta=0.5)
        self.assertEqual(slow.retry_count, 0)  # a speed reconnect is not a failure
        self.assertNotIn("retrying", self.lifecycle(slow_id))
        self.assertNotIn("recovered", self.lifecycle(slow_id))

    async def test_whole_uplink_slow_is_reported_once_and_never_reconnected(self) -> None:
        with await self._guard_fast():
            await self.manager.close()
            self.manager.closing = False
            await self.manager.initialize()
            first = await self.add("One", [self.clips["c5"]], duration="00:00:25.000")
            second = await self.add("Two", [self.clips["b4"]], duration="00:00:25.000")
            for stream_id in (first, second):
                self.labs[stream_id].rate = 110_000
            await self.manager.start(first)
            await self.manager.start(second)
            await self.wait_for(lambda: "uplink" in self.speed_kinds(), 40, "uplink diagnosis")
            for stream_id in (first, second):
                self.labs[stream_id].rate = None
            await self.wait_for(lambda: all(self.manager.streams[i].status == "Ended" for i in (first, second)), 120, "end")
        kinds = self.speed_kinds()
        report("uplink", kinds=kinds)
        self.assertEqual(kinds.count("uplink"), 1, kinds)
        self.assertLessEqual(kinds.count("uplink_ok"), 1, kinds)
        self.assertNotIn("slow_reconnect", kinds)
        for stream_id in (first, second):
            self.assertEqual(len(await self.labs[stream_id].parts()), 1)


if __name__ == "__main__":
    unittest.main()
