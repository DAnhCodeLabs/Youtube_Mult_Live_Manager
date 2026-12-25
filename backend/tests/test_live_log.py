"""One log file per live: content, continuity over videos, drops and engine restarts, and honest wording."""
from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend import live_log
from backend import manager as manager_module
from backend.config_store import ConfigStore
from backend.live_log import slug
from backend.manager import StreamManager
from backend.models import RuntimeStream, StreamConfig, format_start_at
from backend.notifications import format_operational_notification
from backend.resource_guard import STREAM_LOG_PATTERN, StoragePressureError, maintain_storage
from backend.session_store import SessionStore
from backend.tests.rtmp_lab import FFMPEG, FFPROBE, RtmpLab
from backend.tests.test_live_playlist_speed import make_clip

KEY = "loopback-test-key-log1"
LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| (INFO  |WARN  |ERROR |FFMPEG) \| \S")


class LiveLogUnitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable), self.root / "logs", emit)
        self.stream = self.add("4K - Lặp 45 phút")

    async def asyncTearDown(self) -> None:
        for stream in self.manager.streams.values():
            self.manager._close_live_log(stream)
        self.manager.process_job.close()
        self.temporary.cleanup()

    def add(self, name: str) -> RuntimeStream:
        number = len(self.manager.streams) + 1
        stream = RuntimeStream(number, StreamConfig(name, "D:/v/a.mp4", KEY, False, format_start_at(datetime.now()),
                                                    "00:45:00.000", False, "Copy", "20M"))
        self.manager.streams[number] = stream
        self.manager._begin_session(stream)
        return stream

    def text(self, stream: RuntimeStream | None = None) -> str:
        return Path((stream or self.stream).log_file).read_text(encoding="utf-8")

    def test_file_names_are_readable_and_match_the_retention_pattern(self) -> None:
        for name, expected in (("4K - Lặp 45 phút", "4K-Lap-45-phut"), ("Đêm đông / lò sưởi: 24/7", "Dem-dong-lo-suoi-24-7"),
                               ("雪", "live"), ("..", "live"), ("a" * 200, "a" * 60)):
            self.assertEqual(slug(name), expected)
            self.assertRegex(f"12_{slug(name)}_20261225_105200.log", STREAM_LOG_PATTERN)

    async def test_lines_written_before_the_file_exists_come_first(self) -> None:
        await self.manager._log("4K - Lặp 45 phút: đã lên lịch.", stream=self.stream)
        self.assertFalse((self.root / "logs").exists())  # an armed or cancelled live leaves no file
        self.assertTrue(self.manager._open_live_log(self.stream))
        await self.manager._log("4K - Lặp 45 phút: đã lên sóng.", stream=self.stream)
        lines = self.text().splitlines()
        self.assertIn("Cách phát   : Lặp đủ 00:45:00", lines)
        self.assertTrue(lines[-2].endswith("| đã lên lịch."))  # the name is in the header, not in every line
        self.assertTrue(lines[-1].endswith("| đã lên sóng."))
        self.assertTrue(all(LINE.match(line) for line in lines[-2:]))
        self.assertEqual([payload["message"] for _event, payload in self.events][0], "4K - Lặp 45 phút: đã lên lịch.")

    async def test_lives_with_similar_names_never_share_lines(self) -> None:
        other = self.add("4K - Lặp 45 phút")
        for stream, message in ((self.stream, "một"), (other, "hai")):
            self.manager._open_live_log(stream)
            await self.manager._log(f"{stream.config.name}: {message}", stream=stream)
        self.assertNotEqual(self.stream.log_file, other.log_file)
        self.assertNotIn("hai", self.text())
        self.assertNotIn("| một", self.text(other))

    async def test_key_and_ingest_address_never_reach_the_file(self) -> None:
        self.manager._open_live_log(self.stream)
        self.manager._live_line(self.stream, "FFMPEG", f"Error writing rtmps://a.rtmps.youtube.com/live2/{KEY}")
        self.manager._live_line(self.stream, "FFMPEG", "Output rtmps://a.rtmps.youtube.com/live2/another-key-9")
        self.manager._live_line(self.stream, "INFO", f"dòng\nxuống dòng {KEY}")
        self.assertNotIn(KEY, self.text())
        self.assertNotIn("another-key-9", self.text())
        self.assertIn("dòng xuống dòng ***", self.text())

    async def test_full_disk_stops_the_file_not_the_live_and_is_told_once(self) -> None:
        self.manager._open_live_log(self.stream)
        with patch.object(self.stream.live_log, "write", side_effect=StoragePressureError("ổ đầy")):
            for _ in range(3):
                await self.manager._log("4K - Lặp 45 phút: chuyển video.", stream=self.stream)
        warnings = [payload["message"] for _event, payload in self.events if payload.get("level") == "WARN"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertFalse(self.manager._open_live_log(self.stream))  # same file, no second header
        self.assertEqual(self.text().count("LIVE        :"), 1)
        self.assertEqual(self.text().count("chuyển video."), 3)  # the lines that waited are not lost

    async def test_statistics_every_five_minutes(self) -> None:
        self.manager._open_live_log(self.stream)
        self.stream.status, self.stream.session_target_media_us = "Live", 2_700_000_000
        media = 0.0
        for second in range(0, 902, 2):
            media += 1.0 if 100 <= second < 130 else 2.0  # half speed for 30 s
            self.stream.session_media_sent_us = round(media * 1_000_000)
            self.stream.record_pace(1_000.0 + second)
            self.manager._live_stats(self.stream, 1_000.0 + second)
        rows = [line for line in self.text().splitlines() if "tốc độ 5 phút qua" in line]
        self.assertEqual(len(rows), 3, rows)
        self.assertIn("0.95x (thấp nhất 0.50x, cao nhất 1.00x)", rows[0])
        self.assertIn("1.00x (thấp nhất 1.00x, cao nhất 1.00x)", rows[2])
        self.assertIn("/00:45:00", rows[0])

    async def test_stopping_reports_the_real_number_of_reconnects(self) -> None:
        # The manual stop used to reset the counter first, so its report always said 0.
        self.manager._open_live_log(self.stream)
        self.stream.session_started_at, self.stream.session_started_monotonic = datetime.now(), time.monotonic()
        self.stream.status, self.stream.retry_count, self.stream.session_retries = "Retrying", 3, 3
        self.stream.total_recovery_downtime_ms, self.stream.outage_started_monotonic = 4_000, time.monotonic() - 6
        await self.manager.stop(self.stream.id)
        summary = next(payload for event, payload in self.events if event == "session_summary")
        stopped = [payload for event, payload in self.events if event == "lifecycle"][-1]
        self.assertEqual((summary["retryCount"], stopped["retryCount"]), (3, 3))
        self.assertAlmostEqual(summary["totalDowntimeMs"], 10_000, delta=500)  # with the outage still going on
        self.assertRegex(self.text(), r"KẾT QUẢ     : DỪNG THEO YÊU CẦU")
        self.assertRegex(self.text(), r"Gián đoạn   : 3 lần thử lại, tổng (9,9|10,\d) giây")
        self.assertIsNone(self.stream.live_log)

    async def test_deviation_is_only_reported_for_a_finished_live(self) -> None:
        self.stream.requested_media_us = 2_700_000_000
        self.stream.planned_end_at = datetime.now() + timedelta(hours=1)
        await self.manager._lifecycle(self.stream, "scheduled")
        self.assertIsNone(self.events[-1][1]["wallDeviationMs"])  # it said minus one hour
        self.stream.session_started_monotonic = time.monotonic() - 2_702
        await self.manager._lifecycle(self.stream, "completed")
        self.assertAlmostEqual(self.events[-1][1]["wallDeviationMs"], 2_000, delta=200)

    async def test_start_that_fails_still_leaves_a_file_with_the_reason(self) -> None:
        self.manager._live_line(self.stream, "ERROR", "Không đọc được video.")
        await self.manager._lifecycle(self.stream, "failed", reason="Không đọc được video.")
        self.assertIn("KẾT QUẢ     : LỖI", self.text())
        self.assertIn("Chi tiết    : Không đọc được video.", self.text())
        self.assertNotIn("Đã phát", self.text())

    async def test_schedule_cancelled_while_starting_closes_its_file(self) -> None:
        self.manager._open_live_log(self.stream)
        self.stream.status = "Waiting"
        await self.manager.stop(self.stream.id)
        self.assertIsNone(self.stream.live_log)
        self.assertIn("KẾT QUẢ     : ĐÃ HỦY LỊCH", self.text())

    async def test_single_stall_is_reported_within_the_minute_it_happened(self) -> None:
        # Seen on the VPS: a 0.4 s stall at 13:02 was only logged at 13:12, when the video ended.
        class Process:
            returncode = None
        process = Process()
        self.stream.status, self.stream.process, self.stream.last_progress_at = "Live", process, time.monotonic()
        await self.manager._record_pacing(self.stream, 0.403)
        self.assertEqual(self.events, [])
        self.stream.pacing_window_started_at -= 61
        with patch("backend.stream_monitor.HEALTH_CHECK_INTERVAL_SECONDS", 0.01):
            task = asyncio.create_task(self.manager._watch_health(self.stream, process))
            await asyncio.sleep(0.1)
            process.returncode = 0
            await task
        messages = [payload["message"] for event, payload in self.events if event == "log"]
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("1 lần", messages[0])

    def test_shared_slowdown_is_not_announced_as_an_overloaded_uplink(self) -> None:
        note = format_operational_notification({"category": "speed", "kind": "uplink", "timestamp": "10:00:00", "level": "WARN",
                                                "message": "Nhiều live phát chậm cùng lúc (2/2 live). Có thể do upload. Hãy giảm bitrate."})
        self.assertNotIn("quá tải", note.text)

    def test_maintenance_removes_empty_logs_of_older_versions_only(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        for name, data in (("13_4K_-_24_7_20261225_115200.log", b""), ("13_4K_-_24_7_20261225_130200.log", b"x"),
                           ("2_active_20261225_130200.log", b""), ("notes.log", b"")):
            (logs / name).write_bytes(data)
        maintain_storage(self.root, [logs / "2_active_20261225_130200.log"])
        self.assertEqual(sorted(path.name for path in logs.iterdir()),
                         ["13_4K_-_24_7_20261225_130200.log", "2_active_20261225_130200.log", "notes.log"])


@unittest.skipUnless(sys.platform == "win32" and FFMPEG.is_file() and FFPROBE.is_file(), "needs the project's FFmpeg on Windows")
class LiveLogSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-livelog-")
        self.root = Path(self.temporary.name)
        self.clips = [self.root / name for name in ("a.mp4", "b.mp4", "c.mp4")]
        await asyncio.gather(*(asyncio.to_thread(make_clip, clip, 4) for clip in self.clips))
        self.events: list[tuple[str, dict]] = []
        self.lab = await RtmpLab(self.root, KEY, name="log").start()
        self.patches = [patch.object(StreamManager, "_ingest_base", lambda _manager, _stream: self.lab.url),
                        patch.object(manager_module, "RETRY_DELAYS_SECONDS", (0.4,)),
                        patch.object(live_log, "LIVE_STATS_SECONDS", 4.0)]
        for item in self.patches:
            item.start()
        self.manager = await self.make_manager()

    async def make_manager(self) -> StreamManager:
        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))
        manager = StreamManager(ConfigStore(self.root / "streams.json"), FFMPEG, self.root / "logs", emit,
                                session_store=SessionStore(self.root / "runtime-state.json"))
        await manager.initialize()
        return manager

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        await self.lab.close()
        for item in self.patches:
            item.stop()
        self.temporary.cleanup()

    async def wait_for(self, predicate, timeout: float, label: str) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline, f"timeout waiting for {label}")
            await asyncio.sleep(0.05)

    async def test_one_file_over_videos_a_drop_and_an_engine_restart(self) -> None:
        paths = [str(clip) for clip in self.clips]
        config = StreamConfig("Đêm đông 24 giây", paths[0], KEY, False, format_start_at(datetime.now()), "00:00:24", False,
                              "Copy", "20M", playlist=paths)
        await self.manager.start((await self.manager.add(config))["id"])
        stream = next(iter(self.manager.streams.values()))
        await self.wait_for(lambda: stream.hand_overs >= 1 and stream.session_media_sent_us > 5_000_000, 30, "second video")
        stream.process.kill()  # the connection is lost
        await self.wait_for(lambda: stream.session_retries == 1 and stream.session_media_sent_us > 9_000_000, 30, "recovery")
        await self.manager.close(preserve_sessions=True)
        self.manager = await self.make_manager()
        stream = next(iter(self.manager.streams.values()))
        await self.wait_for(lambda: stream.status == "Ended", 60, "end")
        logs = [path for path in (self.root / "logs").iterdir() if path.is_file()]
        self.assertEqual(len(logs), 1, [path.name for path in logs])
        self.assertTrue(logs[0].name.startswith("1_Dem-dong-24-giay_"), logs[0].name)
        text = logs[0].read_text(encoding="utf-8")
        if __import__("os").environ.get("STREAMNEXA_E2E_REPORT"):
            print("\n" + text)
        self.assertNotIn(KEY, text)
        self.assertEqual(text.count("LIVE        :"), 1)
        self.assertEqual(text.count("KẾT QUẢ     : HOÀN THÀNH"), 1)
        for expected in ("Danh sách   : 3 video, tổng 00:00:12", "đã lên sóng", "xong a.mp4; chuyển sang video 2/3: b.mp4",
                         "mất luồng", "đã phục hồi", "engine đang tắt", "đang tự khôi phục", "tốc độ", "00:00:24 cần phát",
                         "Gián đoạn   : 1 lần thử lại"):
            self.assertIn(expected, text)
        body = [line for line in text.splitlines() if re.match(r"\d{4}-", line)]
        self.assertTrue(all(LINE.match(line) for line in body), body)
        self.assertEqual([line[:19] for line in body], sorted(line[:19] for line in body))
        ending = re.findall(r"kết thúc dự kiến (\d\d:\d\d:\d\d)", text)[-1]
        finished = re.search(r"-> \d\d/\d\d/\d{4} (\d\d:\d\d:\d\d)", text)[1]
        gap = datetime.strptime(finished, "%H:%M:%S") - datetime.strptime(ending, "%H:%M:%S")
        self.assertLessEqual(abs(gap.total_seconds()), 5)  # the announced end takes the interruptions into account
        self.assertEqual(text.count("xong a.mp4"), sum("xong a.mp4" in str(payload.get("message")) for event, payload in self.events if event == "log"))

    async def test_session_that_expired_while_the_engine_was_off_is_reported(self) -> None:
        config = StreamConfig("Hết hạn", str(self.clips[0]), KEY, False, format_start_at(datetime.now()), "00:01:00", False, "Copy", "20M")
        await self.manager.add(config)
        uid = next(iter(self.manager.streams.values())).config.uid
        await self.manager.close(preserve_sessions=True)
        past = datetime.now() - timedelta(minutes=5)
        SessionStore(self.root / "runtime-state.json").save({uid: {
            "desired": "running", "plannedEnd": past.isoformat(), "hardEnd": past.isoformat(), "sessionId": "s1",
            "sessionStartedAt": (past - timedelta(minutes=2)).isoformat(), "requestedMediaUs": 60_000_000,
            "targetMediaUs": 60_000_000, "mediaSentUs": 20_000_000, "requestedStartAt": past.replace(microsecond=0).isoformat(),
            "logFile": "../../outside.log"}})
        self.events.clear()
        self.manager = await self.make_manager()
        stream = next(iter(self.manager.streams.values()))
        self.assertEqual(stream.status, "Ended")
        self.assertEqual([payload["type"] for event, payload in self.events if event == "lifecycle"], ["completed_degraded"])
        self.assertIsNotNone(stream.requested_start_at)
        self.assertEqual(Path(stream.log_file).parent, self.root / "logs")  # a damaged name never leaves the folder
        self.assertIn("Đã phát     : 00:00:20 / 00:01:00 cần phát", Path(stream.log_file).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
