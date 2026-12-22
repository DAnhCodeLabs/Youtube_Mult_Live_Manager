from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
import os
import socket
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from backend.media import build_ffmpeg_args, create_stream_plan, probe_media
from backend.models import StreamConfig, ValidationError, format_start_at, validate_config
from backend.single_pass import SourceSnapshot, inspect_source, seek_point
from backend.config_store import ConfigStore
from backend.session_store import SessionStore
from backend.manager import StreamManager
from backend.engine import StreamingEngine

ROOT = Path(__file__).resolve().parents[2]


def config(video: str = "synthetic.mp4", playback: str = "once") -> StreamConfig:
    return StreamConfig("Single pass", video, "SYNTHETIC_KEY", False,
                        format_start_at(datetime.now() + timedelta(minutes=10)), "00:00:00", False,
                        "Copy", "20M", playback_mode=playback)


class PlaybackSchemaTests(unittest.TestCase):
    def test_legacy_config_round_trip_preserves_playback(self):
        for forever in (False, True):
            original = StreamConfig("Legacy", "synthetic.mp4", "FAKE", False, "01-12-2026 10:00:00", "01:00:00", forever, "Copy", "20M")
            old = original.to_persisted()
            old.pop("PlaybackMode", None); old.pop("RecoveryTimeoutSeconds", None)
            loaded = StreamConfig.from_persisted(old)
            self.assertEqual(loaded.playback_mode, "repeat_forever" if forever else "repeat_duration")
            self.assertEqual(loaded.run247, forever)
            self.assertEqual(StreamConfig.from_api(loaded.to_api()).to_api(), loaded.to_api())

    def test_once_does_not_require_user_duration_and_unknown_mode_is_rejected(self):
        stream = config()
        validate_config(stream, check_schedule_time=True, require_video=False)
        self.assertFalse(stream.run247)
        stream.playback_mode = "unexpected"
        with self.assertRaises(ValidationError):
            validate_config(stream, check_schedule_time=False, require_video=False)

    def test_snapshot_rejects_invalid_numbers_and_round_trips(self):
        snapshot = SourceSnapshot(100, 1000, 300, 30, 1, 0, 0)
        self.assertEqual(snapshot.duration_us, 10_000_000)
        self.assertEqual(SourceSnapshot.from_record(snapshot.to_record()), snapshot)
        with self.assertRaises(ValueError):
            SourceSnapshot.from_record({**snapshot.to_record(), "frame_count": -1})


class RealSinglePassMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="streamnexa-once-media-")
        self.root = Path(self.temp.name)
        self.video = self.root / "synthetic.mp4"
        subprocess.run([str(ROOT / "bin" / "ffmpeg.exe"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=4",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4", "-c:v", "libx264",
                        "-preset", "ultrafast", "-bf", "2", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", str(self.video)],
                       check=True, capture_output=True)
        self.media = await probe_media(ROOT / "bin" / "ffprobe.exe", self.video)
        self.source = await inspect_source(ROOT / "bin" / "ffprobe.exe", self.video, self.media)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_real_source_metadata_and_actual_keyframe_seek(self):
        self.assertEqual(self.source.frame_count, 100)
        self.assertEqual(self.source.duration_us, 4_000_000)
        frame, seconds = await seek_point(ROOT / "bin" / "ffprobe.exe", self.video, self.source, 63)
        self.assertLessEqual(frame, 63)
        self.assertGreater(frame, 0)
        self.assertAlmostEqual(seconds, frame / 25, places=3)

    async def test_real_ffmpeg_copy_reads_remaining_frames_once_to_eof(self):
        frame, seconds = await seek_point(ROOT / "bin" / "ffprobe.exe", self.video, self.source, 63)
        output = self.root / "output.flv"
        args = build_ffmpeg_args(self.media, create_stream_plan(self.media), video_path=str(self.video), duration=None,
                                 output_url=str(output), playback_mode="once", seek_seconds=seconds)
        self.assertEqual(args[args.index("-stream_loop") + 1], "0")
        self.assertNotIn("-t", args)
        process = await asyncio.create_subprocess_exec(str(ROOT / "bin" / "ffmpeg.exe"), *args,
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await asyncio.wait_for(process.communicate(), 12)
        self.assertEqual(process.returncode, 0, stderr.decode())
        frames = [int(line.split(b"=", 1)[1]) for line in stdout.splitlines() if line.startswith(b"frame=")]
        self.assertEqual(frames[-1], self.source.frame_count - frame)
        self.assertIn(b"progress=end", stdout)

    async def test_nonzero_pts_bframes_resume_keeps_the_correct_frame_range(self):
        shifted = self.root / "shifted.mp4"
        subprocess.run([str(ROOT / "bin" / "ffmpeg.exe"), "-v", "error", "-itsoffset", "5", "-i", str(self.video),
                        "-c", "copy", str(shifted)], check=True, capture_output=True)
        media = await probe_media(ROOT / "bin" / "ffprobe.exe", shifted)
        source = await inspect_source(ROOT / "bin" / "ffprobe.exe", shifted, media)
        self.assertGreater(source.video_start_us, 0)
        frame, seconds = await seek_point(ROOT / "bin" / "ffprobe.exe", shifted, source, 63)
        args = build_ffmpeg_args(media, create_stream_plan(media), video_path=str(shifted), duration=None,
                                output_url=str(self.root / "shifted.flv"), playback_mode="once", seek_seconds=seconds)
        process = await asyncio.create_subprocess_exec(str(ROOT / "bin" / "ffmpeg.exe"), *args,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        output, error = await asyncio.wait_for(process.communicate(), 12)
        self.assertEqual(process.returncode, 0, error.decode())
        frames = [int(line.partition(b"=")[2]) for line in output.splitlines() if line.startswith(b"frame=")]
        self.assertEqual(frames[-1], source.frame_count - frame)

    async def test_changed_source_cannot_resume_using_old_cursor(self):
        self.video.touch()
        from backend.media import MediaProbeError
        with self.assertRaises(MediaProbeError):
            await seek_point(ROOT / "bin" / "ffprobe.exe", self.video, self.source, 60)

    async def test_mismatched_audio_endpoint_is_rejected_before_activation(self):
        from backend.media import MediaProbeError
        mismatched = self.root / "short-audio.mp4"
        subprocess.run([str(ROOT / "bin" / "ffmpeg.exe"), "-v", "error", "-i", str(self.video), "-f", "lavfi", "-i",
                        "sine=sample_rate=48000:duration=2", "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
                        str(mismatched)], check=True, capture_output=True)
        media = await probe_media(ROOT / "bin" / "ffprobe.exe", mismatched)
        with self.assertRaises(MediaProbeError) as error:
            await inspect_source(ROOT / "bin" / "ffprobe.exe", mismatched, media)
        self.assertEqual(error.exception.code, "ONCE_TIMELINE_INVALID")

    async def test_expired_once_recovery_is_failed_not_completed_or_rearmed(self):
        async def emit(*_args): pass
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        try:
            await manager.initialize()
            item = await manager.add(config(str(self.video)))
            stream = manager.streams[item["id"]]
            stream.once_source = self.source
            stream.source_cursor_frame = 40
            stream.activation_id = "expired-activation"
            stream.hard_end_at = datetime.now() - timedelta(seconds=1)
            manager._persist_intent(stream, "running")
        finally:
            await manager.close(preserve_sessions=True)
        restored = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                 SessionStore(self.root / "runtime-state.json"))
        try:
            with patch("backend.manager.asyncio.create_subprocess_exec", side_effect=AssertionError("expired session must not spawn")):
                await restored.initialize()
                await restored.start(1, activation_id="expired-activation")
            self.assertEqual(restored.streams[1].status, "Error")
            self.assertEqual(restored.session_store.load()[stream.config.uid]["desired"], "failed")
        finally:
            await restored.close(preserve_sessions=True)

    async def test_early_clean_exit_is_error_and_terminal_activation_survives_restart(self):
        events = []
        async def emit(event, payload): events.append((event, payload))
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        try:
            await manager.initialize()
            item = await manager.add(config(str(self.video)))
            stream = manager.streams[item["id"]]
            stream.once_source = self.source
            stream.activation_id = "failed-activation"
            stream.attempt_video_frames = 30
            stream.attempt_progress_ended = True
            stream.status = "Live"
            stream.deadline_task = asyncio.current_task()
            await manager._finish_once(stream, 0, [])
            await asyncio.sleep(0)  # The deadline owner must not cancel itself before reporting failure.
            self.assertEqual(stream.status, "Error")
            self.assertEqual(manager.session_store.load()[stream.config.uid]["desired"], "failed")
            self.assertTrue(any(event == "lifecycle" and payload["type"] == "failed" for event, payload in events))
        finally:
            await manager.close(preserve_sessions=True)
        restored = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                 SessionStore(self.root / "runtime-state.json"))
        try:
            await restored.initialize()
            with patch("backend.manager.asyncio.create_subprocess_exec", side_effect=AssertionError("terminal activation must not spawn")):
                await restored.start(1, activation_id="failed-activation")
            self.assertEqual(restored.streams[1].status, "Error")
        finally:
            await restored.close(preserve_sessions=True)

    async def test_rtmp_receiver_outage_resumes_same_once_session_to_eof(self):
        source = self.root / "rtmp-source.mp4"
        subprocess.run([str(ROOT / "bin" / "ffmpeg.exe"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=12",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12", "-c:v", "libx264",
                        "-preset", "ultrafast", "-bf", "2", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
                       check=True, capture_output=True)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        base = f"rtmp://127.0.0.1:{port}/live"
        receivers = []
        def receiver():
            process = subprocess.Popen([str(ROOT / "bin" / "ffmpeg.exe"), "-v", "error", "-listen", "1", "-rw_timeout", "15000000",
                                        "-i", base + "/SYNTHETIC_KEY", "-f", "null", "-"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            receivers.append(process)
            return process
        async def emit(*_args): pass
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        with patch("backend.manager.RTMP_SERVER", base), patch("backend.manager.RETRY_DELAYS_SECONDS", (.3, .5, 1.0)):
            try:
                first = receiver()
                await asyncio.sleep(.35)
                await manager.initialize()
                item = await manager.add(config(str(source)))
                stream = manager.streams[item["id"]]
                await manager.start(stream.id)
                session = stream.session_id
                await self.wait_for(lambda: stream.source_cursor_frame >= 30)
                first.kill(); first.wait(timeout=5)
                await self.wait_for(lambda: stream.status == "Retrying")
                cursor = stream.source_cursor_frame
                self.assertGreater(cursor, 0)
                self.assertLess(cursor, stream.once_source.frame_count)
                receiver()
                await self.wait_for(lambda: stream.status == "Live" and stream.session_attempts >= 2)
                self.assertGreater(stream.attempt_source_frame, 0)
                self.assertLessEqual(stream.attempt_source_frame, cursor)
                self.assertEqual(stream.session_id, session)
                await self.wait_for(lambda: stream.status == "Ended", seconds=22)
                self.assertEqual(stream.source_cursor_frame, 300)
                self.assertEqual(manager.session_store.load()[stream.config.uid]["desired"], "completed")
            finally:
                await manager.close(preserve_sessions=False)
                for process in receivers:
                    if process.poll() is None: process.kill()
                    process.communicate(timeout=5)

    async def test_manager_reads_once_and_restores_completed_without_respawn(self):
        async def emit(*_args):
            pass
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        original_builder = build_ffmpeg_args
        calls = []

        def output_to_fixture(*args, **kwargs):
            calls.append(kwargs)
            kwargs["output_url"] = str(self.root / f"attempt-{len(calls)}.flv")
            return original_builder(*args, **kwargs)
        try:
            await manager.initialize()
            created = await manager.add(config(str(self.video)))
            stream = manager.streams[created["id"]]
            with patch("backend.manager.build_ffmpeg_args", side_effect=output_to_fixture):
                await manager.start(stream.id)
                await asyncio.wait_for(stream.watch_task, 12)
            self.assertEqual(stream.status, "Ended")
            self.assertEqual(stream.source_cursor_frame, 100)
            self.assertFalse(stream.calibration_eligible)
            self.assertEqual(len(calls), 1)
            self.assertEqual(manager.session_store.load()[stream.config.uid]["desired"], "completed")
        finally:
            await manager.close(preserve_sessions=True)
        restored = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                 SessionStore(self.root / "runtime-state.json"))
        try:
            with patch("backend.manager.asyncio.create_subprocess_exec", side_effect=AssertionError("completed session must not spawn")):
                await restored.initialize()
            self.assertEqual(restored.streams[1].status, "Ended")
            self.assertIsNone(restored.streams[1].process)
        finally:
            await restored.close(preserve_sessions=True)

    async def test_completion_store_failure_finalizes_without_replaying_source(self):
        async def emit(*_args):
            pass
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        try:
            await manager.initialize()
            item = await manager.add(config(str(self.video)))
            stream = manager.streams[item["id"]]
            stream.once_source = self.source
            stream.attempt_video_frames = 100
            stream.attempt_progress_ended = True
            stream.status = "Live"
            with patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")):
                await manager._finish_once(stream, 0, [])
            self.assertEqual(stream.status, "Finalizing")
            self.assertIsNone(stream.process)
            await manager._finalize_once(stream)
            self.assertEqual(stream.status, "Ended")
        finally:
            await manager.close(preserve_sessions=True)

    async def wait_for(self, predicate, seconds=12):
        deadline = asyncio.get_running_loop().time() + seconds
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("Single-pass transition timed out")
            await asyncio.sleep(.03)

    async def test_interrupted_engine_resumes_remaining_source_and_keeps_session(self):
        async def emit(*_args): pass
        calls = []
        def builder(*args, **kwargs):
            calls.append(dict(kwargs))
            kwargs["output_url"] = str(self.root / f"resume-{len(calls)}.flv")
            return build_ffmpeg_args(*args, **kwargs)
        manager = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                SessionStore(self.root / "runtime-state.json"))
        restored = None
        with patch("backend.manager.build_ffmpeg_args", side_effect=builder):
            try:
                await manager.initialize()
                created = await manager.add(config(str(self.video)))
                stream = manager.streams[created["id"]]
                await manager.start(stream.id)
                session_id = stream.session_id
                await self.wait_for(lambda: stream.source_cursor_frame >= 30)
                stream.process.kill()
                await asyncio.wait_for(stream.watch_task, 5)
                self.assertEqual(stream.status, "Retrying")
                cursor = manager.session_store.load()[stream.config.uid]["sourceCursorFrame"]
                self.assertGreater(cursor, 0)
                await manager.close(preserve_sessions=True)
                restored = StreamManager(ConfigStore(self.root / "streams.json"), ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit,
                                         SessionStore(self.root / "runtime-state.json"))
                await restored.initialize()
                recovered = restored.streams[1]
                self.assertEqual(recovered.session_id, session_id)
                self.assertGreater(calls[-1]["seek_seconds"], 0)
                self.assertGreater(recovered.attempt_source_frame, 0)
                self.assertLessEqual(recovered.attempt_source_frame, cursor)
                await asyncio.wait_for(recovered.watch_task, 10)
                self.assertEqual(recovered.status, "Ended")
                self.assertEqual(len(calls), 2)
            finally:
                if not manager.closing: await manager.close(preserve_sessions=True)
                if restored: await restored.close(preserve_sessions=True)

    async def make_engine(self):
        async def emit(*_args): pass
        with patch.dict(os.environ, {"YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""}):
            engine = StreamingEngine(self.root / "streams.json", ROOT / "bin" / "ffmpeg.exe", self.root / "logs", emit)
        await engine.initialize()
        return engine

    async def queued_job(self, engine):
        response = await engine.queue_drive_stream({"stream": config(str(self.video)).to_api(),
                    "url": "https://drive.google.com/file/d/abcdefghijk/view", "clientId": "synthetic-drive-job"})
        job_id = response["job"]["clientId"]
        job = engine.drive_jobs[job_id]
        # Fixture represents a previously accepted future schedule whose download is now late.
        job["beginAt"] = (datetime.now() - timedelta(seconds=1)).isoformat()
        job["stream"]["startAt"] = format_start_at(datetime.now() - timedelta(minutes=3))
        job["stream"]["schedule"] = True
        engine._save_drive_jobs()
        engine.drive_wakeup.set()
        return job_id

    async def test_explicit_save_and_activate_drive_commits_armed_intent_before_reply(self):
        engine = await self.make_engine()
        try:
            params = {"stream": config(str(self.video)).to_api(), "url": "https://drive.google.com/file/d/abcdefghijk/view",
                      "clientId": "atomic-queue-job", "activate": True, "activationId": "atomic-activation"}
            with patch.object(engine.drive_job_store, "save", side_effect=OSError("synthetic disk failure")):
                with self.assertRaises(OSError):
                    await engine.queue_drive_stream(params)
            self.assertNotIn(params["clientId"], engine.drive_jobs)
            first = await engine.queue_drive_stream(params)
            saved = engine.drive_job_store.load()[params["clientId"]]
            self.assertTrue(saved["armed"])
            self.assertTrue(first["job"]["armed"])
            self.assertEqual(saved["activationId"], params["activationId"])
            await engine.queue_drive_stream(params)
            self.assertEqual(len(engine.drive_jobs), 1)
            self.assertEqual(engine.drive_job_store.load()[params["clientId"]]["activationId"], params["activationId"])
            self.assertEqual(engine.manager.streams, {})
        finally:
            await engine.close(preserve_sessions=True)

    async def test_late_drive_download_armed_before_ready_plays_full_video(self):
        engine = await self.make_engine()
        release = asyncio.Event()
        from unittest.mock import AsyncMock
        async def download(_job_id):
            await release.wait()
            return self.video
        def builder(*args, **kwargs):
            kwargs["output_url"] = str(self.root / "late.flv")
            return build_ffmpeg_args(*args, **kwargs)
        try:
            with patch.object(engine.downloads, "start", AsyncMock()), patch.object(engine.downloads, "wait", side_effect=download), \
                 patch("backend.manager.build_ffmpeg_args", side_effect=builder):
                job_id = await self.queued_job(engine)
                await engine.execute("start", {"jobId": job_id, "activationId": "synthetic-activation"})
                self.assertTrue(engine.drive_job_store.load()[job_id]["armed"])
                release.set()
                await self.wait_for(lambda: len(engine.manager.streams) == 1 and engine.manager.streams[1].status == "Live")
                stream = engine.manager.streams[1]
                self.assertGreater(stream.session_started_at, stream.requested_start_at)
                self.assertGreater((stream.hard_end_at - stream.session_started_at).total_seconds(), 1700)
                await asyncio.wait_for(stream.watch_task, 12)
                self.assertEqual(stream.status, "Ended")
                self.assertEqual(stream.source_cursor_frame, 100)
        finally:
            await engine.close(preserve_sessions=True)

    async def test_stop_armed_drive_during_preflight_prevents_future_spawn(self):
        engine = await self.make_engine()
        entered, release = asyncio.Event(), asyncio.Event()
        original = engine.manager._prepare
        from unittest.mock import AsyncMock
        async def prepare(stream):
            entered.set()
            await release.wait()
            return await original(stream)
        try:
            with patch.object(engine.downloads, "start", AsyncMock()), patch.object(engine.downloads, "wait", AsyncMock(return_value=self.video)), \
                 patch.object(engine.manager, "_prepare", side_effect=prepare), \
                 patch("backend.manager.asyncio.create_subprocess_exec", wraps=asyncio.create_subprocess_exec) as subprocesses:
                job_id = await self.queued_job(engine)
                await engine.start_drive_job(job_id, "synthetic-activation")
                await asyncio.wait_for(entered.wait(), 4)
                await asyncio.wait_for(engine.stop_drive_job(job_id), 1)
                self.assertFalse(engine.drive_job_store.load()[job_id]["armed"])
                release.set()
                await self.wait_for(lambda: job_id not in engine.drive_jobs)
                self.assertEqual(engine.manager.streams[1].status, "Ready")
                self.assertIsNone(engine.manager.streams[1].process)
                self.assertFalse(any(call.args[0] == str(ROOT / "bin" / "ffmpeg.exe") for call in subprocesses.call_args_list))
        finally:
            release.set()
            await engine.close(preserve_sessions=True)

    async def test_ready_config_after_crash_handoff_arms_once_without_download(self):
        engine = await self.make_engine()
        from unittest.mock import AsyncMock
        try:
            stream_config = config(str(self.video))
            item = await engine.manager.add(stream_config)
            stream = engine.manager.streams[item["id"]]
            engine.drive_jobs["crash-job"] = {"status": "finalizing", "stream": stream.config.to_api(),
                    "resultUid": stream.config.uid, "downloadedPath": str(self.video), "armed": True,
                    "activationId": "crash-activation", "beginAt": datetime.now().isoformat()}
            engine._save_drive_jobs()
            engine._reset_drive_jobs()
            self.assertEqual(engine.drive_jobs["crash-job"]["status"], "handoff")
            with patch.object(engine.downloads, "start", AsyncMock(side_effect=AssertionError("must not download again"))), \
                 patch.object(engine.manager, "_launch", AsyncMock()) as launch:
                await engine._handoff_once_job("crash-job")
                launch.assert_awaited_once()
        finally:
            await engine.close(preserve_sessions=True)

    async def test_pending_update_of_existing_config_is_not_mistaken_for_committed_download(self):
        engine = await self.make_engine()
        try:
            stream_config = config(str(self.video))
            existing = await engine.manager.add(stream_config)
            await engine.queue_drive_stream({"stream": stream_config.to_api(), "targetId": existing["id"],
                    "url": "https://drive.google.com/file/d/abcdefghijk/view", "clientId": "pending-update-job"})
            engine._reset_drive_jobs()
            self.assertEqual(engine.drive_jobs["pending-update-job"]["status"], "queued")
            self.assertFalse(engine.drive_jobs["pending-update-job"].get("configCommitted"))
        finally:
            await engine.close(preserve_sessions=True)

    async def test_saved_drive_job_without_activation_does_not_start_when_late(self):
        engine = await self.make_engine()
        from unittest.mock import AsyncMock
        try:
            with patch.object(engine.downloads, "start", AsyncMock()), patch.object(engine.downloads, "wait", AsyncMock(return_value=self.video)), \
                 patch.object(engine.manager, "start", AsyncMock(side_effect=AssertionError("Save must not start"))):
                job_id = await self.queued_job(engine)
                await self.wait_for(lambda: job_id not in engine.drive_jobs)
                self.assertEqual(engine.manager.streams[1].status, "Ready")
        finally:
            await engine.close(preserve_sessions=True)

    async def test_failed_activated_job_write_cannot_create_second_session(self):
        engine = await self.make_engine()
        from unittest.mock import AsyncMock
        try:
            stream_config = config(str(self.video))
            created = await engine.manager.add(stream_config)
            stream = engine.manager.streams[created["id"]]
            engine.drive_jobs["handoff-job"] = {"status": "handoff", "stream": stream.config.to_api(),
                    "resultUid": stream.config.uid, "downloadedPath": str(self.video), "armed": True,
                    "activationId": "idempotent-activation", "configCommitted": True}
            engine._save_drive_jobs()
            real_save = engine.drive_job_store.save
            def fail_once(jobs):
                if jobs.get("handoff-job", {}).get("status") == "activated":
                    raise OSError("synthetic activated-marker failure")
                return real_save(jobs)
            # A scheduled future activation persists intent without spawning a child.
            stream.config.schedule = True
            engine.drive_jobs["handoff-job"]["stream"]["schedule"] = True
            with patch.object(engine.drive_job_store, "save", side_effect=fail_once):
                with self.assertRaises(OSError):
                    await engine._handoff_once_job("handoff-job")
            session = stream.session_id
            self.assertEqual(stream.status, "Waiting")
            await engine._handoff_once_job("handoff-job")
            self.assertEqual(stream.session_id, session)
            self.assertEqual(engine.drive_jobs["handoff-job"]["status"], "activated")
        finally:
            await engine.close(preserve_sessions=True)


if __name__ == "__main__":
    unittest.main()
