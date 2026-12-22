r"""Offline audit probes that assert observed defects in the unchanged source.

These are evidence for the review, not passing acceptance tests for a fix.
All data are synthetic and temporary. Subprocess/media/network work is mocked.
Run from repository root with .venv\Scripts\python.exe <this file>.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend.config_store import ConfigStore
from backend.daemon import EngineDaemon
from backend.downloads import ActiveDownload, DriveDownloadManager
from backend.engine import StreamingEngine
from backend.manager import BusinessError, StreamManager
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore
from streamnexa_tk.app import StreamNexaTkApp


async def discard(*_args, **_kwargs):
    return None


class AuditProbes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-bug-audit-")
        self.root = Path(self.temporary.name).resolve()
        assert self.root.is_relative_to(Path(tempfile.gettempdir()).resolve())
        self.video = self.root / "synthetic.mp4"
        self.video.write_bytes(b"synthetic; never sent to media tools")
        self.managers = []
        self.env_patch = patch.dict(os.environ, {"YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""})
        self.env_patch.start()

    async def asyncTearDown(self):
        for manager in self.managers:
            for stream in manager.streams.values():
                if stream.deadline_task:
                    stream.deadline_task.cancel()
            manager.process_job.close()
        self.env_patch.stop()
        self.temporary.cleanup()

    def config(self, name="Synthetic", **kwargs):
        values = dict(name=name, video=str(self.video), stream_key="AUDIT_FAKE_KEY", schedule=False,
                      start_at=format_start_at(datetime.now() + timedelta(minutes=10)),
                      duration="01:00:00", run247=True, mode="Copy", bitrate="20M")
        values.update(kwargs)
        return StreamConfig(**values)

    def manager(self):
        manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable),
                                self.root / "logs", discard, SessionStore(self.root / "runtime-state.json"))
        self.managers.append(manager)
        return manager

    def engine(self):
        engine = StreamingEngine(self.root / "streams.json", Path(sys.executable), self.root / "logs", discard)
        self.managers.append(engine.manager)
        return engine

    async def test_F01_missing_primary_ignores_backup_and_initialization_save_erases_it(self):
        store = ConfigStore(self.root / "streams.json")
        store.save([self.config("Backup")])
        store.save([self.config("Primary")])
        store.path.unlink()
        loaded = store.load()
        self.assertEqual(loaded, [])  # defect: valid backup exists
        store.save(loaded)  # initialize() performs this save
        self.assertEqual(json.loads(store.backup_path.read_text()), [])

    async def test_F02_failed_intent_commit_is_cached_and_next_start_reaches_spawn(self):
        manager = self.manager()
        stream = manager._append(self.config())
        spawn = AsyncMock(side_effect=OSError("synthetic spawn interception"))
        with patch.object(manager, "_prepare", AsyncMock(return_value=(None, None))), \
             patch("backend.manager.build_ffmpeg_args", return_value=[]), \
             patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")), \
             patch("backend.manager.ensure_storage_capacity", return_value=10**12), \
             patch("backend.manager.ensure_stream_capacity", return_value=(SimpleNamespace(available_bytes=10**12), 1)), \
             patch("backend.manager.asyncio.create_subprocess_exec", spawn):
            with self.assertRaises(BusinessError):
                await manager.start(stream.id)
            self.assertIn(stream.config.uid, manager.session_intents)
            self.assertFalse(manager.session_store.path.exists())
            with self.assertRaises(OSError):
                await manager.start(stream.id)
            self.assertEqual(spawn.await_count, 1)  # defect: reached spawn without any durable intent

    async def test_F03_failed_stop_commit_leaves_live_stream_marked_stop_requested(self):
        manager = self.manager()
        stream = manager._append(self.config())
        stream.status = "Live"
        manager._persist_intent(stream, "running")
        with patch.object(manager.session_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await manager.stop(stream.id)
        self.assertEqual(stream.status, "Live")
        self.assertTrue(stream.stop_requested)  # health/checkpoint paths now skip this stream
        self.assertNotIn(stream.config.uid, manager.session_intents)
        self.assertIn(stream.config.uid, manager.session_store.load())  # old running intent is still durable
        await manager.stop(stream.id)  # a second click skips _clear_intent because RAM was already mutated
        self.assertEqual(stream.status, "Stopped")
        self.assertIn(stream.config.uid, manager.session_store.load())  # defect: successful Stop can recover on restart

    async def test_F04_concurrent_starts_both_reach_spawn(self):
        manager = self.manager()
        stream = manager._append(self.config())
        gate = asyncio.Event()
        calls = 0

        async def intercepted_spawn(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                gate.set()
            await gate.wait()
            raise OSError("synthetic spawn interception")

        with patch.object(manager, "_prepare", AsyncMock(return_value=(None, None))), \
             patch("backend.manager.build_ffmpeg_args", return_value=[]), \
             patch("backend.manager.ensure_storage_capacity", return_value=10**12), \
             patch("backend.manager.ensure_stream_capacity", return_value=(SimpleNamespace(available_bytes=10**12), 1)), \
             patch("backend.manager.asyncio.create_subprocess_exec", side_effect=intercepted_spawn):
            await asyncio.wait_for(asyncio.gather(manager.start(stream.id), manager.start(stream.id), return_exceptions=True), 2)
        self.assertEqual(calls, 2)  # defect: both pass the process/status guards

    async def test_F05_delete_during_update_returns_success_for_removed_stream(self):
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
            await manager.delete(stream.id)
            release.set()
            result = await updating
        self.assertEqual(result["name"], "Changed")
        self.assertNotIn(stream.id, manager.streams)
        self.assertEqual(manager.store.load(), [])

    async def test_F06_cancel_during_drive_finalization_still_adds_stream(self):
        engine = self.engine()
        job_id = "audit-finalize-job"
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
            await entered.wait()
            self.assertEqual(engine.drive_jobs[job_id]["status"], "finalizing")
            await engine.cancel_drive_job(job_id)
            release.set()
            for _ in range(20):
                await asyncio.sleep(0)
                if engine.manager.streams:
                    break
            engine.closing = True
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(len(engine.manager.streams), 1)  # defect: cancellation already returned success

    async def test_F07_failed_drive_queue_commit_leaves_uncommitted_job_in_memory(self):
        engine = self.engine()
        job_id = "audit-failed-job"
        with patch.object(engine.drive_job_store, "save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                await engine.queue_drive_stream({"stream": self.config().to_api(),
                                                "url": "https://drive.google.com/file/d/abcdefghijk/view", "clientId": job_id})
        self.assertIn(job_id, engine.drive_jobs)
        self.assertEqual(engine.drive_job_store.load(), {})

    async def test_F08_glob_metacharacters_prevent_partial_cleanup(self):
        destination = self.root / "clip[1].mp4"
        partial = self.root / "clip[1].mp4.audit.part"
        partial.write_bytes(b"synthetic partial")
        DriveDownloadManager._cleanup_partial(destination)
        self.assertTrue(partial.exists())

    async def test_F09_unknown_length_download_bypasses_initial_disk_reserve(self):
        response = SimpleNamespace(headers={"Content-Type": "video/mp4", "Content-Disposition": 'attachment; filename="clip.mp4"'},
                                   raise_for_status=lambda: None, iter_content=lambda **_kw: iter([b"synthetic"]))
        session = SimpleNamespace(headers={}, get=lambda *_a, **_kw: response, close=lambda: None)
        manager = DriveDownloadManager(self.root / "videos", discard)
        with patch("backend.downloads.requests.Session", return_value=session), \
             patch("backend.downloads.shutil.disk_usage", return_value=SimpleNamespace(free=4 * 1024**3)):
            result = manager._download_direct(ActiveDownload(id="audit-unknown-size"), "https://drive.google.com/file/d/abcdefghijk/view")
        self.assertTrue(result.exists())  # defect: success despite reserve already breached

    async def test_F10_daemon_initializes_engine_before_exclusive_bind(self):
        daemon = object.__new__(EngineDaemon)
        daemon.args = argparse.Namespace(host="127.0.0.1", port=0)
        daemon._journal = Mock()
        daemon.heartbeat_worker = AsyncMock()
        daemon.telegram_worker = AsyncMock()
        daemon.engine = SimpleNamespace(initialize=AsyncMock(), close=AsyncMock())
        daemon.heartbeat_task = daemon.telegram_task = None
        daemon.stop_event = asyncio.Event()

        async def bind_in_use(*_args, **_kwargs):
            self.assertTrue(daemon.engine.initialize.await_count)
            raise OSError("synthetic port already in use")

        with patch("backend.daemon.asyncio.start_server", side_effect=bind_in_use):
            with self.assertRaises(OSError):
                await daemon.run()
        await asyncio.gather(daemon.heartbeat_task, daemon.telegram_task)
        self.assertEqual(daemon.engine.close.await_count, 0)  # initialization/recovery ran but cleanup did not

    async def test_F11_tk_ignores_download_progress(self):
        app = object.__new__(StreamNexaTkApp)
        app.jobs = [{"clientId": "audit-job", "status": "downloading", "downloadedBytes": 0}]
        app._render_dashboard = Mock()
        app._handle_event("download-progress", {"downloadId": "audit-job", "downloadedBytes": 50, "totalBytes": 100})
        self.assertEqual(app.jobs[0]["downloadedBytes"], 0)
        app._render_dashboard.assert_not_called()

    async def test_F12_request_invalid_drops_valid_correlation_id(self):
        class Reader:
            def __init__(self):
                self.lines = iter([b'{"id":7,"command":"start","params":{}}\n', b''])

            async def readline(self):
                return next(self.lines)

        messages = []

        class Writer:
            def get_extra_info(self, _key):
                return ("127.0.0.1", 0)

            def write(self, payload):
                messages.append(json.loads(payload))

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        # Authenticate synthetically; no token file is read or created.
        reader = Reader()
        reader.lines = iter([b'{"type":"hello","token":"AUDIT_FAKE_TOKEN"}\n',
                             b'{"id":7,"command":"start","params":{}}\n', b''])
        daemon = object.__new__(EngineDaemon)
        daemon.token = "AUDIT_FAKE_TOKEN"
        daemon.args = argparse.Namespace(allow_shutdown=False)
        daemon.clients = set()
        daemon.engine = SimpleNamespace(manager=SimpleNamespace(snapshot=lambda: []), drive_job_snapshot=lambda: [],
                                        execute=AsyncMock(side_effect=TypeError("synthetic parameter error")))
        await daemon.handle_client(reader, Writer())
        self.assertEqual(messages[-1]["error"]["code"], "REQUEST_INVALID")
        self.assertIsNone(messages[-1]["id"])

    async def test_F14_development_and_packaged_task_names_collide(self):
        from backend.taskctl import TASK_NAME

        development = (ROOT / "install-background-engine.ps1").read_text(encoding="utf-8-sig")
        task_name = re.search(r'\$taskName\s*=\s*"([^"]+)"', development)[1]
        self.assertEqual(task_name, TASK_NAME)
        self.assertIn("-Force", development)
        self.assertIn("Stop-ScheduledTask -TaskName $taskName", development)

    async def test_F15_artifact_source_leak_regex_misses_nonfinal_line(self):
        script = (ROOT / "build/test-artifact.ps1").read_text(encoding="utf-8-sig")
        pattern = re.search(r'\$asarList -match "([^"]+)"', script)[1]
        # .NET and Python share the relevant end-anchor behavior without (?m).
        self.assertIsNone(re.search(pattern, "/dist/leaked.ts\n/dist/index.js\n"))
        self.assertIsNotNone(re.search(pattern, "/dist/index.js\n/dist/leaked.ts\n"))

    async def test_F16_long_request_blocks_stop_on_same_client(self):
        entered, release = asyncio.Event(), asyncio.Event()
        executed = []

        async def execute(command, _params):
            executed.append(command)
            if command == "add":
                entered.set()
                await release.wait()

        class Reader:
            def __init__(self):
                self.lines = iter([b'{"type":"hello","token":"AUDIT_FAKE_TOKEN"}\n',
                                   b'{"id":1,"command":"add","params":{}}\n',
                                   b'{"id":2,"command":"stop","params":{"id":1}}\n', b''])

            async def readline(self):
                return next(self.lines)

        writer = SimpleNamespace(get_extra_info=lambda _key: ("127.0.0.1", 0), write=lambda _payload: None,
                                 drain=discard, close=lambda: None, wait_closed=discard)
        # SimpleNamespace is not hashable, while real StreamWriter is.
        class Writer:
            get_extra_info = staticmethod(writer.get_extra_info)
            write = staticmethod(writer.write)
            drain = staticmethod(discard)
            close = staticmethod(writer.close)
            wait_closed = staticmethod(discard)

        daemon = object.__new__(EngineDaemon)
        daemon.token = "AUDIT_FAKE_TOKEN"
        daemon.args = argparse.Namespace(allow_shutdown=False)
        daemon.clients = set()
        daemon.engine = SimpleNamespace(manager=SimpleNamespace(snapshot=lambda: []), drive_job_snapshot=lambda: [], execute=execute)
        handler = asyncio.create_task(daemon.handle_client(Reader(), Writer()))
        await entered.wait()
        await asyncio.sleep(0)
        self.assertEqual(executed, ["add"])  # Stop is already in the input but cannot execute
        release.set()
        await handler
        self.assertEqual(executed, ["add", "stop"])

    async def test_F17_terminal_launch_error_keeps_recoverable_intent(self):
        manager = self.manager()
        stream = manager._append(self.config())
        manager._persist_intent(stream, "armed", target_start=datetime.now() - timedelta(seconds=1))
        stream.config.video = str(self.root / "missing-synthetic.mp4")
        with self.assertRaises(BusinessError):
            await manager._launch(stream)
        self.assertEqual(stream.status, "Error")
        self.assertEqual(manager.session_store.load()[stream.config.uid]["desired"], "armed")

    async def test_F18_slow_activation_blocks_scheduler_from_servicing_later_streams(self):
        manager = self.manager()
        first = manager._append(self.config("First"))
        second = manager._append(self.config("Second"))
        first.status, first.target_start = "Waiting", datetime.now() - timedelta(seconds=1)
        second.status, second.target_start = "Waiting", datetime.now() + timedelta(days=1)
        entered, release = asyncio.Event(), asyncio.Event()
        activated = []

        async def activate(stream, _message):
            activated.append(stream.id)
            if stream is first:
                entered.set()
                await release.wait()

        with patch.object(manager, "_activate_due", side_effect=activate):
            scheduler = asyncio.create_task(manager._scheduler())
            try:
                await entered.wait()
                second.target_start = datetime.now() - timedelta(seconds=1)
                await asyncio.sleep(0.06)  # three nominal 20 ms ticks
                self.assertEqual(activated, [first.id])
                self.assertEqual(second.status, "Waiting")
                release.set()
                for _ in range(20):
                    await asyncio.sleep(0.01)
                    if second.id in activated:
                        break
                self.assertIn(second.id, activated)
            finally:
                manager.closing = True
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
