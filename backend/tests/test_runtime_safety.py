from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.config_store import ConfigStore
from backend.engine import StreamingEngine
from backend.downloads import DownloadFailure
from backend.manager import BusinessError, StreamManager
from backend.media import MediaProbeError
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore


async def discard(*_args, **_kwargs):
    return None


class RuntimeSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-regression-")
        self.root = Path(self.temporary.name)
        self.video = self.root / "synthetic.mp4"
        self.video.write_bytes(b"synthetic fixture")
        self.managers: list[StreamManager] = []
        self.environment = patch.dict(os.environ, {"YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""})
        self.environment.start()

    async def asyncTearDown(self) -> None:
        for manager in self.managers:
            for stream in manager.streams.values():
                if stream.deadline_task:
                    stream.deadline_task.cancel()
                manager._close_live_log(stream)
            manager.process_job.close()
        self.environment.stop()
        self.temporary.cleanup()

    def config(self, name: str = "Synthetic") -> StreamConfig:
        return StreamConfig(name, str(self.video), "FAKE_AUDIT_KEY", False,
                            format_start_at(datetime.now() + timedelta(minutes=10)),
                            "01:00:00", True, "Copy", "20M")

    def manager(self) -> StreamManager:
        manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable), self.root / "logs",
                                discard, SessionStore(self.root / "runtime-state.json"))
        self.managers.append(manager)
        return manager

    def engine(self) -> StreamingEngine:
        engine = StreamingEngine(self.root / "streams.json", Path(sys.executable), self.root / "logs", discard)
        self.managers.append(engine.manager)
        return engine

    async def test_repeated_failed_start_never_reaches_spawn_or_caches_uncommitted_intent(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        spawn = AsyncMock(side_effect=AssertionError("must not spawn"))
        with patch.object(manager, "_prepare", AsyncMock(return_value=(None, None))), \
             patch("backend.manager.build_ffmpeg_args", return_value=[]), \
             patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")), \
             patch("backend.manager.ensure_storage_capacity", return_value=10**12), \
             patch("backend.manager.ensure_stream_capacity", return_value=(SimpleNamespace(available_bytes=10**12), 1)), \
             patch("backend.manager.asyncio.create_subprocess_exec", spawn):
            for _ in range(2):
                with self.assertRaises(BusinessError) as raised:
                    await manager.start(stream.id)
                self.assertEqual(raised.exception.code, "SESSION_STATE_SAVE_FAILED")
                self.assertEqual(manager.session_intents, {})
                self.assertEqual(stream.status, "Ready")
            spawn.assert_not_awaited()
        self.assertEqual(manager.session_store.load(), {})

    async def test_failed_stop_preserves_health_and_retry_commits_stop_durably(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        stream.status = "Live"
        manager._persist_intent(stream, "running")
        with patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await manager.stop(stream.id)
        self.assertEqual(stream.status, "Live")
        self.assertFalse(stream.stop_requested)
        self.assertIn(stream.config.uid, manager.session_intents)
        await manager.stop(stream.id)
        self.assertEqual(stream.status, "Stopped")
        self.assertEqual(manager.session_intents, {})
        self.assertEqual(manager.session_store.load(), {})

    async def test_terminal_source_failure_removes_armed_intent(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        manager._persist_intent(stream, "armed", target_start=datetime.now())
        stream.config.video = str(self.root / "missing.mp4")
        with self.assertRaises(BusinessError) as raised:
            await manager._launch(stream)
        self.assertEqual(raised.exception.code, "VIDEO_NOT_FOUND")
        self.assertEqual(stream.status, "Error")
        self.assertEqual(manager.session_store.load(), {})

    async def test_terminal_preflight_failure_removes_running_intent(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        manager._persist_intent(stream, "running")
        with patch.object(manager, "_prepare", AsyncMock(side_effect=MediaProbeError("VIDEO_CODEC_UNSUPPORTED", "synthetic"))):
            with self.assertRaises(BusinessError):
                await manager._launch(stream)
        self.assertEqual(stream.status, "Error")
        self.assertEqual(manager.session_store.load(), {})

    async def test_failed_permanent_error_commit_does_not_publish_terminal_state(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        stream.status = "Retrying"
        manager._persist_intent(stream, "running")
        with patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await manager._schedule_retry(stream, "synthetic permanent failure", permanent=True)
        self.assertEqual(stream.status, "Retrying")
        self.assertIn(stream.config.uid, manager.session_intents)
        await manager._schedule_retry(stream, "synthetic permanent failure", permanent=True)
        self.assertEqual(stream.status, "Error")
        self.assertEqual(manager.session_store.load(), {})

    async def test_failed_completion_commit_does_not_publish_ended_state(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        stream.status = "Live"
        manager._persist_intent(stream, "running")
        with patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await manager._complete_stream(stream)
        self.assertEqual(stream.status, "Live")
        self.assertIn(stream.config.uid, manager.session_intents)
        await manager._complete_stream(stream)
        self.assertEqual(stream.status, "Ended")
        self.assertEqual(manager.session_store.load(), {})

    async def test_failed_queue_commit_does_not_publish_or_schedule_job(self) -> None:
        engine = self.engine()
        with patch.object(engine.drive_job_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await engine.queue_drive_stream({"stream": self.config().to_api(),
                                                "url": "https://drive.google.com/file/d/abcdefghijk/view", "clientId": "failed-audit-job"})
        self.assertEqual(engine.drive_jobs, {})
        self.assertFalse(engine.drive_wakeup.is_set())
        self.assertEqual(engine.drive_job_store.load(), {})

    async def test_failed_cancel_and_dismiss_preserve_jobs_until_successful_commit(self) -> None:
        engine = self.engine()
        engine.drive_jobs = {"cancel-job": {"status": "queued"}, "dismiss-job": {"status": "error"}}
        engine._save_drive_jobs()
        before = engine.drive_job_store.load()
        with patch.object(engine.drive_job_store, "save", side_effect=OSError("synthetic disk failure")):
            for action, job_id in ((engine.cancel_drive_job, "cancel-job"), (engine.dismiss_drive_job, "dismiss-job")):
                with self.assertRaises(OSError):
                    await action(job_id)
                self.assertEqual(engine.drive_jobs, before)
        await engine.cancel_drive_job("cancel-job")
        await engine.dismiss_drive_job("dismiss-job")
        self.assertEqual(engine.drive_jobs, {})
        self.assertEqual(engine.drive_job_store.load(), {})

    async def test_concurrent_starts_only_one_reaches_spawn(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        entered, release = asyncio.Event(), asyncio.Event()

        async def spawn(*_args, **_kwargs):
            entered.set()
            await release.wait()
            raise OSError("synthetic intercepted spawn")

        with patch.object(manager, "_prepare", AsyncMock(return_value=(None, None))), \
             patch("backend.manager.build_ffmpeg_args", return_value=[]), \
             patch("backend.manager.ensure_storage_capacity", return_value=10**12), \
             patch("backend.manager.ensure_stream_capacity", return_value=(SimpleNamespace(available_bytes=10**12), 1)), \
             patch("backend.manager.asyncio.create_subprocess_exec", side_effect=spawn) as spawning:
            first = asyncio.create_task(manager.start(stream.id))
            await entered.wait()
            second = asyncio.create_task(manager.start(stream.id))
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 2)
            self.assertEqual(spawning.await_count, 1)
        self.assertEqual([error.code for error in results], ["FFMPEG_START_FAILED", "START_NOT_ALLOWED"])
        self.assertEqual(stream.retry_count, 1)

    async def test_delete_waits_for_update_and_never_invalidates_inflight_object(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        manager._save()
        entered, release = asyncio.Event(), asyncio.Event()

        async def preparing(_stream):
            entered.set()
            await release.wait()

        with patch.object(manager, "_prepare", side_effect=preparing):
            updating = asyncio.create_task(manager.update(stream.id, self.config("Changed")))
            await entered.wait()
            deleting = asyncio.create_task(manager.delete(stream.id))
            await asyncio.sleep(0)
            self.assertFalse(deleting.done())
            self.assertIn(stream.id, manager.streams)
            release.set()
            self.assertEqual((await updating)["name"], "Changed")
            await deleting
        self.assertNotIn(stream.id, manager.streams)
        self.assertEqual(manager.store.load(), [])

    async def test_other_stream_control_remains_available_during_slow_update(self) -> None:
        manager = self.manager()
        first = manager._append(self.config())
        second = manager._append(self.config("Other"))
        second.status = "Waiting"
        manager._persist_intent(second, "armed", target_start=datetime.now() + timedelta(minutes=1))
        entered, release = asyncio.Event(), asyncio.Event()

        async def preparing(_stream):
            entered.set()
            await release.wait()

        with patch.object(manager, "_prepare", side_effect=preparing):
            updating = asyncio.create_task(manager.update(first.id, self.config("Changed")))
            await entered.wait()
            await asyncio.wait_for(manager.stop(second.id), 0.5)
            self.assertEqual(second.status, "Stopped")
            release.set()
            await updating

    async def test_drive_finalization_rejects_cancel_without_reporting_false_success(self) -> None:
        engine = self.engine()
        job_id = "finalizing-audit-job"
        engine.drive_jobs[job_id] = {"status": "queued", "beginAt": (datetime.now() - timedelta(seconds=1)).isoformat(),
                                    "url": "https://drive.google.com/file/d/abcdefghijk/view", "stream": self.config().to_api()}
        engine._save_drive_jobs()
        engine.downloads.start = AsyncMock()
        engine.downloads.wait = AsyncMock(return_value=self.video)
        entered, release = asyncio.Event(), asyncio.Event()

        async def preparing(_stream):
            entered.set()
            await release.wait()

        with patch.object(engine.manager, "_prepare", side_effect=preparing):
            worker = asyncio.create_task(engine._drive_job_worker())
            try:
                await entered.wait()
                with self.assertRaises(BusinessError) as raised:
                    await engine.cancel_drive_job(job_id)
                self.assertEqual(raised.exception.code, "DRIVE_JOB_FINALIZING")
                self.assertEqual(engine.drive_job_store.load()[job_id]["status"], "finalizing")
                release.set()
                for _ in range(20):
                    await asyncio.sleep(0)
                    if job_id not in engine.drive_jobs:
                        break
                self.assertEqual(len(engine.manager.streams), 1)
                self.assertNotIn(job_id, engine.drive_jobs)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_slow_activation_does_not_block_later_schedule_or_duplicate_dispatch(self) -> None:
        manager = self.manager()
        first = manager._append(self.config("First"))
        second = manager._append(self.config("Second"))
        first.status, first.target_start = "Waiting", datetime.now() - timedelta(seconds=1)
        second.status, second.target_start = "Waiting", datetime.now() + timedelta(days=1)
        entered, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        activated = []

        async def activate(stream, _message):
            activated.append(stream.id)
            if stream is first:
                entered.set()
                await release.wait()
            else:
                second_entered.set()
            stream.status = "Live"

        with patch.object(manager, "_activate_due", side_effect=activate):
            scheduler = asyncio.create_task(manager._scheduler())
            try:
                await entered.wait()
                second.target_start = datetime.now() - timedelta(seconds=1)
                await asyncio.wait_for(second_entered.wait(), 0.5)
                self.assertFalse(release.is_set())
                self.assertEqual(activated.count(first.id), 1)
                release.set()
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)
                await asyncio.gather(*list(manager.activation_tasks.values()), return_exceptions=True)

    async def test_canceled_spawn_reaps_created_child_before_releasing_transition(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        entered, release = asyncio.Event(), asyncio.Event()
        child = SimpleNamespace(returncode=None)

        async def spawn(*_args, **_kwargs):
            entered.set()
            await release.wait()
            return child

        with patch.object(manager, "_prepare", AsyncMock(return_value=(None, None))), \
             patch("backend.manager.build_ffmpeg_args", return_value=[]), \
             patch("backend.manager.asyncio.create_subprocess_exec", side_effect=spawn), \
             patch.object(manager, "_terminate_process", AsyncMock()) as terminate:
            launching = asyncio.create_task(manager._launch(stream))
            await entered.wait()
            launching.cancel()
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await launching
            terminate.assert_awaited_once_with(child)
        self.assertEqual(manager.transition_owners, {})

    async def test_stop_cancels_slow_scheduled_preflight_before_waiting_for_transition(self) -> None:
        manager = self.manager()
        stream = manager._append(self.config())
        stream.status = "Waiting"
        stream.target_start = datetime.now() - timedelta(seconds=1)
        manager._persist_intent(stream, "armed", target_start=stream.target_start)
        entered = asyncio.Event()

        async def preparing(_stream):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(manager, "_prepare_media", side_effect=preparing):
            activation = asyncio.create_task(manager._activate_due(stream, "đã đến giờ lên lịch"))
            manager.activation_tasks[stream.id] = activation
            await entered.wait()
            await asyncio.wait_for(manager.stop(stream.id), 0.5)
        self.assertTrue(activation.cancelled())
        self.assertEqual(stream.status, "Stopped")
        self.assertEqual(manager.session_store.load(), {})
        self.assertEqual(manager.pending_video_paths, {})

    async def test_video_deletion_is_blocked_while_add_preflight_references_it(self) -> None:
        engine = self.engine()
        engine.downloads.video_dir.mkdir()
        video = engine.downloads.video_dir / "candidate.mp4"
        video.write_bytes(b"synthetic fixture")
        config = self.config()
        config.video = str(video)
        entered, release = asyncio.Event(), asyncio.Event()

        async def preparing(_stream):
            entered.set()
            await release.wait()

        with patch.object(engine.manager, "_prepare_media", side_effect=preparing):
            adding = asyncio.create_task(engine.manager.add(config))
            await entered.wait()
            try:
                assets = await engine.execute("list-videos", {})
                self.assertFalse(assets["videos"][0]["deletable"])
                with self.assertRaises(DownloadFailure) as raised:
                    await engine.execute("delete-video", {"path": str(video)})
                self.assertEqual(raised.exception.code, "VIDEO_IN_USE")
                self.assertTrue(video.exists())
            finally:
                release.set()
                await adding
        self.assertEqual(engine.manager.pending_video_paths, {})

    async def test_drive_worker_waits_for_durable_transition_before_starting_download(self) -> None:
        engine = self.engine()
        job_id = "retry-worker-job"
        engine.drive_jobs[job_id] = {"status": "queued", "beginAt": (datetime.now() - timedelta(seconds=1)).isoformat(),
                                    "url": "https://drive.google.com/file/d/abcdefghijk/view", "stream": self.config().to_api()}
        engine._save_drive_jobs()
        save = engine.drive_job_store.save
        attempted = asyncio.Event()
        writable = False

        def saving(candidate):
            if not writable:
                attempted.set()
                raise OSError("synthetic transient disk failure")
            save(candidate)

        engine.downloads.start = AsyncMock()
        engine.downloads.wait = AsyncMock(return_value=self.video)
        with patch.object(engine.drive_job_store, "save", side_effect=saving), \
             patch("backend.engine.DRIVE_STORE_RETRY_SECONDS", 0.01), \
             patch.object(engine.manager, "_prepare", AsyncMock()):
            worker = asyncio.create_task(engine._drive_job_worker())
            try:
                await attempted.wait()
                engine.downloads.start.assert_not_awaited()
                self.assertEqual(engine.drive_jobs[job_id]["status"], "queued")
                self.assertEqual(engine.drive_job_store.load()[job_id]["status"], "queued")
                writable = True
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    if job_id not in engine.drive_jobs:
                        break
                self.assertNotIn(job_id, engine.drive_jobs)
                engine.downloads.start.assert_awaited_once()
                self.assertEqual(len(engine.manager.streams), 1)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_restart_after_drive_config_commit_does_not_duplicate_configuration(self) -> None:
        engine = self.engine()
        config = self.config()
        engine.manager._append(config)
        engine.manager._save()
        engine.drive_jobs = {"committed-job": {"status": "finalizing", "resultUid": config.uid, "targetUid": None,
                                              "stream": config.to_api()}}
        engine._save_drive_jobs()
        restarted = self.engine()
        try:
            await restarted.initialize()
            self.assertEqual(len(restarted.manager.streams), 1)
            self.assertEqual(restarted.drive_jobs, {})
            self.assertEqual(restarted.drive_job_store.load(), {})
        finally:
            await restarted.close(preserve_sessions=True)

    async def test_failed_drive_removal_after_config_commit_retries_without_second_add(self) -> None:
        engine = self.engine()
        job_id = "remove-worker-job"
        engine.drive_jobs[job_id] = {"status": "queued", "beginAt": (datetime.now() - timedelta(seconds=1)).isoformat(),
                                    "url": "https://drive.google.com/file/d/abcdefghijk/view", "stream": self.config().to_api()}
        engine._save_drive_jobs()
        save = engine.drive_job_store.save
        attempted = asyncio.Event()
        writable = False

        def saving(candidate):
            if job_id not in candidate and not writable:
                attempted.set()
                raise OSError("synthetic removal failure")
            save(candidate)

        engine.downloads.start = AsyncMock()
        engine.downloads.wait = AsyncMock(return_value=self.video)
        with patch.object(engine.drive_job_store, "save", side_effect=saving), \
             patch("backend.engine.DRIVE_STORE_RETRY_SECONDS", 0.01), \
             patch.object(engine.manager, "_prepare", AsyncMock()):
            worker = asyncio.create_task(engine._drive_job_worker())
            try:
                await asyncio.wait_for(attempted.wait(), 1)
                self.assertEqual(len(engine.manager.streams), 1)
                self.assertEqual(engine.drive_jobs[job_id]["status"], "finalizing")
                writable = True
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    if job_id not in engine.drive_jobs:
                        break
                self.assertNotIn(job_id, engine.drive_jobs)
                self.assertEqual(len(engine.manager.streams), 1)
                engine.downloads.start.assert_awaited_once()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
