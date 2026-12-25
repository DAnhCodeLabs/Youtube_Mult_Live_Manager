from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import manager as manager_module
from backend.config_store import ConfigStore
from backend.manager import BusinessError, StreamManager
from backend.media import AudioStream, MediaInfo, MediaProbeError, VideoStream
from backend.models import StreamConfig, ValidationError, duration_seconds, format_start_at
from backend.resource_guard import MIB, ProcessMemory, ResourceCapacityError, SystemMemory


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.video = root / "video.mp4"
        self.video.write_bytes(b"fake")
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.manager = StreamManager(ConfigStore(root / "streams.json"), Path(sys.executable), root / "logs", emit)
        # Mock đúng biên ffprobe; test parser/planner độc lập nằm trong test_media.py, còn suite này
        # tiếp tục kiểm tra lifecycle.
        self.probe_patch = patch(
            "backend.manager.probe_media",
            new=AsyncMock(
                return_value=MediaInfo(
                    VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                    AudioStream("aac", 48_000, 2),
                )
            ),
        )
        self.probe_mock = self.probe_patch.start()
        await self.manager.initialize()

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.probe_patch.stop()
        self.temporary.cleanup()

    def config(self, *, schedule: bool = False, run247: bool = False, duration: str = "00:00:02") -> StreamConfig:
        target = datetime.now() + timedelta(minutes=5)
        return StreamConfig("Test", str(self.video), "secret-key", schedule, format_start_at(target), duration, run247, "Copy", "2500k")

    async def test_add_wait_stop_edit_delete_flow(self) -> None:
        stream = await self.manager.add(self.config(schedule=True))
        stream_id = stream["id"]
        self.assertEqual(self.manager.streams[stream_id].status, "Ready")
        await self.manager.start(stream_id)
        self.assertEqual(self.manager.streams[stream_id].status, "Waiting")
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "scheduled")
        self.assertTrue(lifecycle[-1]["sessionId"])

        with self.assertRaises(BusinessError):
            await self.manager.update(stream_id, self.config())
        await self.manager.stop(stream_id)
        self.assertEqual(self.manager.streams[stream_id].status, "Stopped")
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "cancelled")
        await self.manager.update(stream_id, self.config())
        self.assertEqual(self.manager.streams[stream_id].status, "Ready")
        await self.manager.delete(stream_id)
        self.assertNotIn(stream_id, self.manager.streams)

    async def test_add_rejects_incompatible_media_before_persisting_config(self) -> None:
        self.probe_mock.return_value = MediaInfo(
            VideoStream("hevc", 3840, 2160, "yuv420p10le", "progressive", Fraction(30, 1), False, 0),
            AudioStream("aac", 48_000, 2),
        )
        with self.assertRaises(BusinessError) as raised:
            await self.manager.add(self.config())
        self.assertEqual(raised.exception.code, "VIDEO_PIXEL_FORMAT_UNSUPPORTED")  # H.265 is accepted in 8-bit only
        self.assertEqual(self.manager.snapshot(), [])
        self.assertEqual(self.manager.store.load(), [])

    async def test_add_accepts_keyframe_advisory_and_logs_warning(self) -> None:
        self.probe_mock.return_value = MediaInfo(
            VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
            AudioStream("aac", 48_000, 2),
            duration_seconds=60,
            starts_with_keyframe=True,
            max_keyframe_interval_seconds=5.0,
            keyframe_check_complete=False,
        )
        result = await self.manager.add(self.config())
        self.assertEqual(result["status"], "Ready")
        warnings = [
            payload["message"]
            for event, payload in self.events
            if event == "log" and payload.get("level") == "WARN"
        ]
        self.assertTrue(any("Video vẫn được chấp nhận ở chế độ Copy" in item for item in warnings))

    async def test_encode_config_is_rejected_before_persisting(self) -> None:
        config = self.config()
        config.mode = "Encode"
        config.bitrate = "20M"
        with self.assertRaises(ValidationError) as raised:
            await self.manager.add(config)
        self.assertEqual(raised.exception.code, "MODE_INVALID")
        self.assertEqual(self.manager.store.load(), [])

    async def test_stop_ready_is_rejected_without_state_change(self) -> None:
        stream = await self.manager.add(self.config())
        with self.assertRaisesRegex(BusinessError, "hiện không chạy"):
            await self.manager.stop(stream["id"])
        self.assertEqual(self.manager.streams[stream["id"]].status, "Ready")

    async def test_log_event_contains_filter_metadata(self) -> None:
        await self.manager._log("diagnostic", level="WARN", category="technical")
        payload = next(payload for event, payload in reversed(self.events) if event == "log")
        self.assertEqual(payload["message"], "diagnostic")
        self.assertEqual(payload["level"], "WARN")
        self.assertEqual(payload["category"], "technical")
        self.assertRegex(payload["timestamp"], r"^\d{2}:\d{2}:\d{2}$")

    async def test_start_refuses_new_stream_when_ram_reserve_would_be_crossed(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        with patch(
            "backend.manager.ensure_stream_capacity",
            side_effect=ResourceCapacityError("RAM không đủ"),
        ):
            with self.assertRaises(BusinessError) as raised:
                await self.manager.start(stream["id"])
        self.assertEqual(raised.exception.code, "RESOURCE_INSUFFICIENT")
        self.assertEqual(self.manager.streams[stream["id"]].status, "Ready")
        self.assertIsNone(self.manager.streams[stream["id"]].process)

    async def test_start_refuses_new_stream_when_data_volume_reserve_is_exhausted(self) -> None:
        # Ổ dữ liệu thấp phải fail trước spawn và không làm sai trạng thái cấu hình đang Ready.
        stream = await self.manager.add(self.config(run247=True))
        with patch(
            "backend.manager.ensure_storage_capacity",
            side_effect=ResourceCapacityError("ổ C không đủ"),
        ):
            with self.assertRaises(BusinessError) as raised:
                await self.manager.start(stream["id"])
        self.assertEqual(raised.exception.code, "RESOURCE_INSUFFICIENT")
        self.assertEqual(self.manager.streams[stream["id"]].status, "Ready")
        self.assertIsNone(self.manager.streams[stream["id"]].process)

    async def test_sustained_ffmpeg_memory_growth_restarts_only_that_process(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            creationflags=flags,
        )
        runtime.process = process
        runtime.status = "Live"
        self.manager.ffmpeg_memory_state[runtime.id] = (process.pid, 1, 0)
        self.manager.last_storage_maintenance = time.monotonic()
        safe_memory = SystemMemory(total_bytes=8 * 1024 * MIB, available_bytes=6 * 1024 * MIB)
        samples = [
            ProcessMemory(64 * MIB, 64 * MIB, 50),
            ProcessMemory(700 * MIB, 700 * MIB, 50),
        ]
        with (
            patch("backend.resource_monitor.system_memory", return_value=safe_memory),
            patch("backend.resource_monitor.process_memory", side_effect=samples),
            patch("backend.resource_monitor.MEMORY_BREACH_SAMPLES", 1),
        ):
            await self.manager._resource_tick()

        self.assertTrue(runtime.resource_guard_triggered)
        self.assertIsNotNone(process.returncode)

    async def test_process_failure_transitions_to_error_for_timed_live(self) -> None:
        self.manager.ffmpeg_path = Path(__file__).resolve().parents[2] / "bin" / "ffmpeg.exe"
        stream = await self.manager.add(self.config())
        stream_id = stream["id"]
        await self.manager.start(stream_id)
        self.assertEqual(self.manager.streams[stream_id].status, "Live")
        await asyncio.wait_for(self.manager.streams[stream_id].watch_task, timeout=5)
        self.assertEqual(self.manager.streams[stream_id].status, "Error")

    async def test_unwritable_log_directory_fails_safe_before_ffmpeg_spawn(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        invalid_log_root = Path(self.temporary.name) / "not-a-directory"
        invalid_log_root.write_text("file", encoding="utf-8")
        self.manager.log_dir = invalid_log_root
        with self.assertRaises(BusinessError) as raised:
            await self.manager.start(runtime.id)
        self.assertEqual(raised.exception.code, "LOG_CREATE_FAILED")
        self.assertEqual(runtime.status, "Error")
        self.assertIsNone(runtime.process)

    async def test_failed_save_rolls_back_memory_state(self) -> None:
        original_save = self.manager.store.save

        def fail_save(_configs: list[StreamConfig]) -> None:
            raise OSError("disk full")

        self.manager.store.save = fail_save  # type: ignore[method-assign]
        try:
            with self.assertRaises(OSError):
                await self.manager.add(self.config())
            self.assertEqual(self.manager.snapshot(), [])
        finally:
            self.manager.store.save = original_save  # type: ignore[method-assign]

    async def test_terminate_uses_owned_process_handle(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            creationflags=flags,
        )
        await self.manager._terminate_process(process)
        self.assertIsNotNone(process.returncode)

    async def test_graceful_stop_sends_q_before_terminate(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; raise SystemExit(0 if sys.stdin.readline().strip() == 'q' else 3)",
            stdin=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        await self.manager._terminate_process(process)
        self.assertEqual(process.returncode, 0)

    async def test_progress_accumulates_media_clock_on_attempt_base(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        runtime.attempt_base_media_us = 30_000_000
        reader = asyncio.StreamReader()
        reader.feed_data(b"out_time_us=1000000\nout_time_us=2000000\nprogress=end\n")
        reader.feed_eof()
        await self.manager._consume_progress(runtime, SimpleNamespace(stdout=reader))  # type: ignore[arg-type]
        self.assertEqual(runtime.session_media_sent_us, 32_000_000)
        self.assertTrue(runtime.attempt_progress_ended)

    async def test_checkpoint_write_failure_is_fail_open_for_media_progress(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        runtime.status = "Live"
        self.manager.session_store = SimpleNamespace()
        reader = asyncio.StreamReader()
        reader.feed_data(b"out_time_us=6000000\nprogress=continue\n")
        reader.feed_eof()
        with patch.object(self.manager, "_persist_intent", side_effect=OSError("disk busy")):
            await self.manager._consume_progress(runtime, SimpleNamespace(stdout=reader))  # type: ignore[arg-type]
        self.assertEqual(runtime.session_media_sent_us, 6_000_000)
        self.assertTrue(runtime.checkpoint_warning_emitted)

    async def test_stop_live_transitions_through_stopping_to_stopped(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            creationflags=flags,
        )
        runtime.process = process
        runtime.status = "Live"
        runtime.watch_task = asyncio.create_task(self.manager._watch_process(runtime, process))

        await self.manager.stop(runtime.id)
        await asyncio.wait_for(runtime.watch_task, timeout=5)

        self.assertEqual(runtime.status, "Stopped")
        self.assertIsNone(runtime.process)
        emitted_statuses = [
            item["status"]
            for event, payload in self.events
            if event == "state"
            for item in payload["streams"]
            if item["id"] == runtime.id
        ]
        self.assertIn("Stopping", emitted_statuses)
        self.assertEqual(emitted_statuses[-1], "Stopped")

    async def test_timed_live_network_failure_retries_from_media_checkpoint(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        runtime.requested_media_us = 7_200_000_000
        runtime.session_target_media_us = 7_200_000_000
        runtime.session_media_sent_us = 15_000_000
        runtime.status = "Live"
        runtime.attempt_started_at = time.monotonic()
        runtime.stderr_tail = ["Connection reset by peer"]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "raise SystemExit(1)",
            creationflags=flags,
        )
        runtime.process = process
        await self.manager._watch_process(runtime, process)

        self.assertEqual(runtime.status, "Retrying")
        self.assertEqual(runtime.session_media_sent_us, 15_000_000)
        self.assertTrue(runtime.session_had_recovery)
        self.assertIsNotNone(runtime.retry_at)
        self.assertEqual(runtime.retry_count, 1)
        self.assertEqual(runtime.last_error_class, "NETWORK_CONNECTION_RESET")
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "retrying")
        self.assertEqual(lifecycle[-1]["retryCount"], 1)
        self.assertEqual(lifecycle[-1]["errorClass"], "NETWORK_CONNECTION_RESET")

    async def test_pacing_lines_are_aggregated_instead_of_flooding_ui(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        with patch("backend.stream_monitor.PACING_SUMMARY_SECONDS", 0):
            await self.manager._record_pacing(runtime, 5.25)
        technical = [
            payload for event, payload in self.events
            if event == "log" and payload.get("category") == "technical" and "pacing" in payload.get("message", "")
        ]
        self.assertEqual(len(technical), 1)
        self.assertIn("cao nhất 5.25s", technical[0]["message"])
        self.assertEqual(runtime.session_pacing_events, 1)
        self.assertEqual(runtime.session_pacing_lag_ge5, 1)

    async def test_retry_never_extends_absolute_deadline(self) -> None:
        stream = await self.manager.add(self.config(duration="00:10:00"))
        runtime = self.manager.streams[stream["id"]]
        deadline = datetime.now() + timedelta(minutes=10)
        runtime.planned_end_at = deadline
        runtime.status = "Live"
        runtime.attempt_started_at = time.monotonic() - 120
        await self.manager._schedule_retry(runtime, "test outage")
        self.assertEqual(runtime.planned_end_at, deadline)
        self.assertEqual(runtime.retry_count, 1)
        self.assertEqual(runtime.retry_streak, 1)
        if runtime.deadline_task:
            runtime.deadline_task.cancel()
            await asyncio.gather(runtime.deadline_task, return_exceptions=True)

    async def test_permanent_stream_auth_failure_does_not_retry(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        runtime.status = "Live"
        runtime.attempt_started_at = time.monotonic()
        runtime.stderr_tail = ["Server error: Authentication failed"]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "raise SystemExit(1)",
            creationflags=flags,
        )
        runtime.process = process
        await self.manager._watch_process(runtime, process)

        self.assertEqual(runtime.status, "Error")
        self.assertIsNone(runtime.retry_at)
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "failed")

    async def test_progress_watchdog_kills_stalled_process_and_queues_retry(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            creationflags=flags,
        )
        runtime.process = process
        runtime.status = "Live"
        runtime.attempt_started_at = time.monotonic()
        runtime.last_progress_at = time.monotonic() - 10
        with (
            patch("backend.stream_monitor.PROGRESS_STALL_SECONDS", 0.01),
            patch("backend.stream_monitor.HEALTH_CHECK_INTERVAL_SECONDS", 0.01),
        ):
            runtime.health_task = asyncio.create_task(self.manager._watch_health(runtime, process))
            runtime.watch_task = asyncio.create_task(self.manager._watch_process(runtime, process))
            await asyncio.wait_for(runtime.watch_task, timeout=2)

        self.assertTrue(runtime.watchdog_triggered)
        self.assertEqual(runtime.status, "Retrying")
        self.assertIsNotNone(process.returncode)

    async def test_stop_retrying_cancels_recovery_session(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        runtime.status = "Retrying"
        runtime.retry_at = datetime.now() + timedelta(seconds=30)
        runtime.planned_end_at = datetime.now() + timedelta(hours=1)
        runtime.planned_end_monotonic = time.monotonic() + 3600
        runtime.retry_count = 4

        await self.manager.stop(runtime.id)

        self.assertEqual(runtime.status, "Stopped")
        self.assertIsNone(runtime.retry_at)
        self.assertIsNone(runtime.planned_end_at)
        self.assertEqual(runtime.retry_count, 0)

    async def test_retry_launch_uses_remaining_media_target(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        runtime.requested_media_us = 120_000_000
        runtime.session_target_media_us = 120_000_000
        runtime.session_media_sent_us = 30_000_000
        runtime.planned_end_at = datetime.now() + timedelta(seconds=90)
        runtime.hard_end_at = runtime.planned_end_at + timedelta(seconds=50)
        with patch(
            "backend.manager.build_ffmpeg_args",
            return_value=["-c", "import time; time.sleep(30)"],
        ) as builder:
            await self.manager._launch(runtime)
            remaining = duration_seconds(builder.call_args.kwargs["duration"])
            self.assertIsNotNone(remaining)
            self.assertGreaterEqual(remaining, 89.9)  # type: ignore[operator]
            self.assertLessEqual(remaining, 90)  # type: ignore[operator]
            await self.manager.stop(runtime.id)
            await asyncio.wait_for(runtime.watch_task, timeout=2)

    async def test_progress_reaches_the_ui_while_a_live_runs(self) -> None:
        # A steady live has no status change: the UI must still get fresh "mediaSentMs" (it once
        # stayed at 00:00:00 until the end). States are throttled to one per 2 s across all lives.
        stream = await self.manager.add(self.config(duration="01:00:00"))
        runtime = self.manager.streams[stream["id"]]
        script = ("import time\n"
                  "for i in range(1, 9):\n"
                  "    print(f'out_time_us={i * 500000}', flush=True); print('progress=continue', flush=True); time.sleep(0.5)\n"
                  "time.sleep(30)\n")
        with patch("backend.manager.build_ffmpeg_args", return_value=["-c", script]):
            await self.manager._launch(runtime)
            await asyncio.sleep(4.6)
            states = [payload for event, payload in self.events if event == "state"]
            sent = [item["mediaSentMs"] for payload in states for item in payload["streams"] if item["id"] == runtime.id]
            await self.manager.stop(runtime.id)
            await asyncio.wait_for(runtime.watch_task, timeout=5)
        moving = sorted({value for value in sent if value})
        self.assertGreaterEqual(len(moving), 2, sent)  # the counter moved at least twice during the live
        self.assertLessEqual(len(moving), 4, sent)  # throttled: not one state per progress line

    async def test_launch_logs_are_readable_and_hand_overs_are_not_retries(self) -> None:
        stream = await self.manager.add(self.config(duration="00:10:00"))
        runtime = self.manager.streams[stream["id"]]
        script = "import time; print('out_time_us=500000', flush=True); print('progress=continue', flush=True); time.sleep(30)"
        with patch("backend.manager.build_ffmpeg_args", return_value=["-c", script]):
            await self.manager._launch(runtime)
            await asyncio.sleep(1.5)
            await self.manager.stop(runtime.id)
            await asyncio.wait_for(runtime.watch_task, timeout=5)
        messages = [payload["message"] for event, payload in self.events if event == "log"]
        timing = next(message for message in messages if "kết thúc dự kiến" in message)
        self.assertNotRegex(timing, r"\d{4}-\d{2}-\d{2}T")  # no ISO timestamps in the UI event feed
        self.assertRegex(timing, r"\d{2}:\d{2}:\d{2} \d{2}/\d{2}")
        self.assertTrue(any("đã lên sóng — phát đủ 00:10:00" in message for message in messages), messages)

    async def test_millisecond_deadline_stops_process_and_completes(self) -> None:
        stream = await self.manager.add(self.config(duration="00:00:00.150"))
        runtime = self.manager.streams[stream["id"]]
        started = time.monotonic()
        with patch(
            "backend.manager.build_ffmpeg_args",
            return_value=["-c", "print('out_time_us=150000', flush=True); print('progress=end', flush=True)"],
        ):
            await self.manager._launch(runtime)
            watch_task = runtime.watch_task
            if watch_task:
                await asyncio.wait_for(watch_task, timeout=2)
        elapsed = time.monotonic() - started
        self.assertEqual(runtime.status, "Ended")
        self.assertLess(elapsed, 2)
        self.assertGreaterEqual(runtime.session_media_sent_us, 150_000)
        self.assertIsNotNone(runtime.planned_end_at)
        self.assertIsNotNone(runtime.hard_end_at)
        # Hard end = planned end + the live's recovery budget (default 30 min): interruptions are made up.
        self.assertAlmostEqual((runtime.hard_end_at - runtime.planned_end_at).total_seconds(), 1800.0, places=3)  # type: ignore[operator]
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "completed")
        summaries = [payload for event, payload in self.events if event == "session_summary"]
        self.assertEqual(summaries[-1]["outcome"], "completed")
        self.assertGreaterEqual(summaries[-1]["mediaSentMs"], 150)

    async def test_hard_deadline_closes_degraded_session_without_retry(self) -> None:
        stream = await self.manager.add(self.config(duration="00:01:00.000"))
        runtime = self.manager.streams[stream["id"]]
        runtime.requested_media_us = 60_000_000
        runtime.session_target_media_us = 60_000_000
        runtime.planned_end_at = datetime.now()
        runtime.hard_end_at = datetime.now() + timedelta(seconds=0.20)
        with (
            patch("backend.manager.HARD_STOP_RESERVE_SECONDS", 0.10),
            patch("backend.manager.DEADLINE_GRACEFUL_STOP_SECONDS", 0.05),
            patch("backend.manager.DEADLINE_TERMINATE_STOP_SECONDS", 0.05),
            patch("backend.manager.build_ffmpeg_args", return_value=["-c", "import time; time.sleep(5)"]),
        ):
            await self.manager._launch(runtime)
            await asyncio.wait_for(runtime.watch_task, timeout=1.5)
        self.assertEqual(runtime.status, "Ended")
        self.assertTrue(runtime.deadline_reached)
        self.assertEqual(runtime.retry_count, 0)
        lifecycle = [payload for event, payload in self.events if event == "lifecycle"]
        self.assertEqual(lifecycle[-1]["type"], "completed_degraded")

    async def test_clean_exit_marker_does_not_complete_before_media_target(self) -> None:
        # Exit 0 sớm phải chuyển Retrying phần còn thiếu.
        stream = await self.manager.add(self.config(duration="00:00:01.000"))
        runtime = self.manager.streams[stream["id"]]
        runtime.requested_media_us = 1_000_000
        runtime.session_target_media_us = 1_000_000
        runtime.status = "Live"
        runtime.attempt_started_at = time.monotonic()
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('out_time_us=250000'); print('progress=end')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        runtime.process = process
        runtime.progress_task = asyncio.create_task(self.manager._consume_progress(runtime, process))
        runtime.log_task = asyncio.create_task(
            self.manager._consume_logs(runtime, process)
        )
        await self.manager._watch_process(runtime, process)
        self.assertTrue(runtime.attempt_progress_ended)
        self.assertEqual(runtime.session_media_sent_us, 250_000)
        self.assertEqual(runtime.status, "Retrying")

    async def test_new_session_must_persist_recovery_intent_before_spawn(self) -> None:
        # Không ghi được intent thì tuyệt đối không tạo process.
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        self.manager.session_store = SimpleNamespace()
        with patch.object(self.manager, "_persist_intent", side_effect=OSError("disk full")):
            with self.assertRaises(BusinessError) as raised:
                await self.manager.start(runtime.id)
        self.assertEqual(raised.exception.code, "SESSION_STATE_SAVE_FAILED")
        self.assertIsNone(runtime.process)
        self.assertEqual(runtime.status, "Ready")

    async def test_unprotected_ffmpeg_is_stopped_and_the_live_retried(self) -> None:
        # Found by a 60-minute soak: one momentary failure here ended a live for good.
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        script = ["-c", "import sys; raise SystemExit(0 if sys.stdin.readline().strip() == 'q' else 3)"]
        with patch("backend.manager.build_ffmpeg_args", return_value=script), \
             patch.object(manager_module, "JOB_EXIT_GRACE_SECONDS", 0.2), \
             patch.object(self.manager.process_job, "assign", side_effect=OSError("job unavailable")):
            with self.assertRaises(BusinessError) as raised:
                await self.manager._launch(runtime)
        self.assertEqual(raised.exception.code, "FFMPEG_JOB_FAILED")
        self.assertEqual(runtime.status, "Retrying")
        self.assertIsNone(runtime.process)  # nothing keeps running without protection
        emitted = [item["status"] for event, payload in self.events if event == "state"
                   for item in payload["streams"] if item["id"] == runtime.id]
        self.assertEqual(emitted[-1], "Retrying")

    async def test_ffmpeg_that_exits_before_protection_is_judged_like_any_exit(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        with patch("backend.manager.build_ffmpeg_args", return_value=["-c", "raise SystemExit(1)"]), \
             patch.object(manager_module, "JOB_EXIT_GRACE_SECONDS", 10), \
             patch.object(self.manager.process_job, "assign", side_effect=PermissionError(5, "exited")):
            await self.manager._launch(runtime)
            await asyncio.wait_for(runtime.watch_task, timeout=5)
        self.assertEqual(runtime.status, "Retrying")

    async def test_busy_machine_never_condemns_or_skips_a_video(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        for code, status in (("MEDIA_PROBE_TIMEOUT", "Retrying"), ("FFPROBE_START_FAILED", "Retrying"),
                             ("VIDEO_CODEC_UNSUPPORTED", "Error")):
            with self.subTest(code=code):
                runtime.status = "Retrying"
                with patch.object(self.manager, "_prepare", side_effect=MediaProbeError(code, "x")):
                    with self.assertRaises(BusinessError):
                        await self.manager._launch(runtime)
                self.assertEqual(runtime.status, status)
        runtime.config.playlist = [runtime.config.video] * 3
        runtime.playlist_order, runtime.playlist_position = [0, 1, 2], 1
        with patch.object(self.manager, "_prepare", side_effect=MediaProbeError("MEDIA_PROBE_TIMEOUT", "x")):
            with self.assertRaises(MediaProbeError):
                await self.manager._prepare_for_launch(runtime)
        self.assertEqual((runtime.playlist_position, runtime.playlist_skips), (1, 0))

    async def test_log_file_problem_only_ends_a_live_that_never_started(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        blocker = Path(self.temporary.name) / "blocked"
        blocker.write_text("file", encoding="utf-8")
        self.manager.log_dir = blocker
        runtime.session_started_at = datetime.now()
        with self.assertRaises(BusinessError):
            await self.manager._launch(runtime)
        self.assertEqual(runtime.status, "Retrying")

    async def test_finished_playlist_video_resets_the_retry_back_off(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        runtime.config.playlist = [runtime.config.video] * 3
        runtime.playlist_order, runtime.playlist_position = [0, 1, 2], 0
        runtime.retry_streak, runtime.status = 5, "Live"
        await self.manager._next_playlist_item(runtime)
        self.assertEqual((runtime.playlist_position, runtime.retry_streak), (1, 0))
        runtime.attempt_started_at = time.monotonic() - 8  # a short video, cut in the middle
        await self.manager._schedule_retry(runtime, "network")
        self.assertLess(runtime.retry_at_monotonic - time.monotonic(), 3.1)

    async def test_unexpected_error_in_a_hand_over_or_recovery_is_retried(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        runtime.status, runtime.transition_pending = "Live", "next"
        with patch.object(self.manager, "_launch", side_effect=RuntimeError("surprise")):
            with self.assertRaises(RuntimeError):
                await self.manager._activate_due(runtime, manager_module.TRANSITION_MESSAGES["next"])
            self.assertEqual(runtime.status, "Retrying")
            runtime.status = "Ready"
            await self.manager._recover_stream(runtime)
            self.assertEqual(runtime.status, "Retrying")

    async def test_lifecycle_reason_redacts_stream_key(self) -> None:
        stream = await self.manager.add(self.config(run247=True))
        runtime = self.manager.streams[stream["id"]]
        self.manager._begin_session(runtime)
        await self.manager._lifecycle(runtime, "failed", reason="rtmps://server/live/secret-key")
        payload = next(payload for event, payload in reversed(self.events) if event == "lifecycle")
        self.assertNotIn("secret-key", payload["reason"])
        self.assertIn("***", payload["reason"])

    async def test_ffmpeg_file_log_redacts_stream_key(self) -> None:
        stream = await self.manager.add(self.config())
        runtime = self.manager.streams[stream["id"]]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('rtmps://server/live/secret-key\\n')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        self.manager._open_live_log(runtime)
        await self.manager._consume_logs(runtime, process)
        await process.wait()
        content = Path(runtime.log_file).read_text(encoding="utf-8")
        self.manager._close_live_log(runtime)
        self.assertNotIn("secret-key", content)
        self.assertIn("***", content)

    async def test_schedule_preflights_once_and_reuses_unchanged_media(self) -> None:
        stream = await self.manager.add(self.config(schedule=True))
        runtime = self.manager.streams[stream["id"]]
        await self.manager.start(runtime.id)
        await self.manager._prepare(runtime)
        self.assertEqual(self.probe_mock.await_count, 1)
        self.assertEqual(runtime.status, "Waiting")

    async def test_late_schedule_grace_keeps_absolute_scheduled_deadline(self) -> None:
        config = self.config(schedule=True, duration="00:02:00.000")
        target = datetime.now().replace(microsecond=0) - timedelta(seconds=10)
        config.start_at = format_start_at(target)
        stream = await self.manager.add(config)
        runtime = self.manager.streams[stream["id"]]

        with patch.object(self.manager, "_launch", new=AsyncMock()) as launch:
            await self.manager.start(runtime.id)

        launch.assert_awaited_once_with(runtime, enforce_admission=True)
        self.assertEqual(runtime.session_target_media_us, 120_000_000)
        self.assertEqual(runtime.planned_end_at, target + timedelta(seconds=120))

    async def test_schedule_rejects_missing_ffmpeg_before_it_is_armed(self) -> None:
        stream = await self.manager.add(self.config(schedule=True))
        runtime = self.manager.streams[stream["id"]]
        self.manager.ffmpeg_path = Path(self.temporary.name) / "missing-ffmpeg.exe"
        with self.assertRaises(BusinessError) as raised:
            await self.manager.start(runtime.id)
        self.assertEqual(raised.exception.code, "FFMPEG_NOT_FOUND")
        self.assertEqual(runtime.status, "Error")

    async def test_existing_stream_log_is_sanitized_on_maintenance(self) -> None:
        self.manager.log_dir.mkdir(parents=True, exist_ok=True)
        old_log = self.manager.log_dir / "legacy.log"
        old_log.write_text("Output to rtmps://a.rtmps.youtube.com/live2/exposed-key\n", encoding="utf-8")
        self.manager._sanitize_existing_stream_logs()
        content = old_log.read_text(encoding="utf-8")
        self.assertNotIn("exposed-key", content)
        self.assertIn("***", content)


if __name__ == "__main__":
    unittest.main()
