"""Regression tests for data-file ACLs, credential masking and protocol hardening."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend import daemon as daemon_module
from backend.atomic_store import write_json_atomic
from backend.calibration_store import CalibrationStore
from backend.config_store import ConfigStore
from backend.daemon import EngineDaemon
from backend.downloads import ActiveDownload, DriveDownloadManager
from backend.drive_job_store import DriveJobStore
from backend.engine import StreamingEngine
from backend.file_security import (ADMINISTRATORS_SID, INTERACTIVE_SID, SYSTEM_SID, apply_sddl, current_user_sid,
                                   describe_dacl, harden_data_root, private_sddl, secure_existing_data_files,
                                   token_sddl)
from backend.manager import StreamManager
from backend.media import AudioStream, MediaInfo, VideoStream
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore
from backend.telegram import TelegramConfigStore, TelegramCredentials

WINDOWS = os.name == "nt"
BROAD_GROUPS = ("S-1-5-32-545", "S-1-1-0", "S-1-5-11", ";BU)", ";WD)", ";AU)")


def assert_private(test: unittest.TestCase, path: Path, *, interactive_read: bool = False) -> None:
    sddl = describe_dacl(path)
    test.assertTrue(sddl.startswith("D:P"), f"{path.name} inherits a parent DACL: {sddl}")
    for group in BROAD_GROUPS:
        test.assertNotIn(group, sddl, f"{path.name} is exposed to {group}: {sddl}")
    test.assertTrue("SY)" in sddl or SYSTEM_SID in sddl)
    test.assertTrue("BA)" in sddl or ADMINISTRATORS_SID in sddl)
    test.assertEqual(";IU)" in sddl or INTERACTIVE_SID in sddl, interactive_read)


def restore_owner_access(root: Path) -> None:
    """The test owns these objects, so it can always rewrite their DACL for cleanup."""
    sid = current_user_sid()
    for directory, names, files in os.walk(root, topdown=False):
        for name in files:
            apply_sddl(Path(directory, name), f"D:P(A;;FA;;;{sid})")
        for name in names:
            apply_sddl(Path(directory, name), f"D:P(A;OICI;FA;;;{sid})")
    apply_sddl(root, f"D:P(A;OICI;FA;;;{sid})")


def media() -> MediaInfo:
    return MediaInfo(VideoStream("h264", 1920, 1080, "yuv420p", "progressive", Fraction(30, 1), False, 0),
                     AudioStream("aac", 48_000, 2))


@unittest.skipUnless(WINDOWS, "Windows ACL contract")
class DataFileAclTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa acl ")
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        try:
            restore_owner_access(self.root)
        finally:
            self.temporary.cleanup()

    def test_every_store_writes_primary_and_backup_with_private_dacl(self) -> None:
        config = StreamConfig("ACL", "C:/video.mp4", "secret-stream-key", False, "14-11-2026 00:00:00", "01:00:00",
                              False, "Copy", "20M")
        stores = (
            (ConfigStore(self.root / "streams.json"), lambda store: store.save([config])),
            (SessionStore(self.root / "runtime-state.json"), lambda store: store.save({"uid": {"desired": "running"}})),
            (DriveJobStore(self.root / "drive-jobs.json"), lambda store: store.save({"job": {"stream": config.to_api()}})),
            (CalibrationStore(self.root / "duration-calibration.json", machine_fingerprint="fixture"),
             lambda store: store.mark_pending("secret-stream-key", requested_ms=1000, applied_compensation_ms=0, session_id="s")),
        )
        for store, save in stores:
            with self.subTest(store=type(store).__name__):
                save(store)
                save(store)  # second write produces the .bak copy
                assert_private(self, store.path)
                assert_private(self, store.backup_path)
                self.assertFalse(list(self.root.glob(f".{store.path.name}.*.tmp")))

    def test_telegram_settings_are_private_without_spawning_icacls(self) -> None:
        store = TelegramConfigStore(self.root / "telegram-settings.json")
        with patch("subprocess.run") as spawned:
            store.save(TelegramCredentials("123456:" + "A" * 35, "-1001234567", True))
        spawned.assert_not_called()
        assert_private(self, store.path)
        self.assertEqual(store.load().chat_id, "-1001234567")

    def test_token_is_interactive_readable_only_for_a_system_engine(self) -> None:
        self.assertNotIn(INTERACTIVE_SID, token_sddl(self.root, engine_is_system=False))
        self.assertIn(f"(A;;FR;;;{INTERACTIVE_SID})", token_sddl(self.root, engine_is_system=True))
        self.assertIn(current_user_sid(), private_sddl(self.root))

    def test_daemon_creates_protected_token_and_reprotects_existing_one(self) -> None:
        created = self.root / "created" / "engine.token"
        token = EngineDaemon._load_token(created)
        self.assertGreaterEqual(len(token), 32)
        assert_private(self, created)
        legacy = self.root / "engine.token"
        legacy.write_text("L" * 64, encoding="utf-8")
        apply_sddl(legacy, f"D:(A;;FA;;;{current_user_sid()})(A;;FR;;;S-1-5-32-545)")
        self.assertEqual(EngineDaemon._load_token(legacy), "L" * 64)
        assert_private(self, legacy)

    def test_existing_legacy_files_are_reprotected_at_startup(self) -> None:
        for name in ("streams.json", "drive-jobs.json.bak", "telegram-settings.json"):
            path = self.root / name
            path.write_text("{}", encoding="utf-8")
            apply_sddl(path, f"D:(A;;FA;;;{current_user_sid()})(A;;FA;;;S-1-5-32-545)")
        self.assertEqual(secure_existing_data_files(self.root), [])
        for name in ("streams.json", "drive-jobs.json.bak", "telegram-settings.json"):
            assert_private(self, self.root / name)

    def test_packaged_data_root_layout_removes_users_write(self) -> None:
        (self.root / "streams.json").write_text("[]", encoding="utf-8")
        (self.root / "engine.token").write_text("T" * 64, encoding="utf-8")
        with patch("backend.file_security.running_as_system", return_value=True):
            self.assertEqual(harden_data_root(self.root), [])
        root_sddl = describe_dacl(self.root)
        self.assertTrue(root_sddl.startswith("D:P"))
        self.assertIn("(A;;0x1200a9;;;IU)", root_sddl)  # list only, not inherited
        self.assertNotIn("BU", root_sddl)
        self.assertIn("(A;OICI;0x1301bf;;;IU)", describe_dacl(self.root / "videos"))
        self.assertIn("(A;OICI;0x1200a9;;;IU)", describe_dacl(self.root / "logs"))
        assert_private(self, self.root / "streams.json")
        assert_private(self, self.root / "engine.token", interactive_read=True)

    def test_atomic_write_failure_leaves_no_temporary_secret(self) -> None:
        target = self.root / "streams.json"
        with self.assertRaises(TypeError):
            write_json_atomic(target, {"key": object()})
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.iterdir()), [])


@unittest.skipUnless(WINDOWS, "DPAPI")
class StreamKeySealingTests(unittest.TestCase):
    KEY = "abcd-efgh-ijkl-mnop-qrst"

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def config(self) -> StreamConfig:
        return StreamConfig("Sealed", "C:/video.mp4", self.KEY, False, "14-11-2026 00:00:00", "01:00:00", False, "Copy", "20M")

    def test_legacy_plaintext_keys_are_sealed_in_primary_and_backup(self) -> None:
        path = self.root / "streams.json"
        legacy = [{**self.config().to_persisted(), "Name": name} for name in ("A", "B")]
        path.write_text(json.dumps(legacy), encoding="utf-8")
        (self.root / "streams.json.bak").write_text(json.dumps(legacy), encoding="utf-8")
        configs = ConfigStore(path).load()
        self.assertEqual([config.stream_key for config in configs], [self.KEY, self.KEY])
        for stored in (path, self.root / "streams.json.bak"):
            text = stored.read_text(encoding="utf-8")
            self.assertNotIn(self.KEY, text, stored.name)
            self.assertIn("StreamKeyProtected", text)

    def test_key_sealed_elsewhere_keeps_the_stream_but_requires_a_new_key(self) -> None:
        path = self.root / "streams.json"
        ConfigStore(path).save([self.config()])
        document = json.loads(path.read_text(encoding="utf-8"))
        document[0]["StreamKeyProtected"] = base64.b64encode(b"sealed on another machine").decode()
        path.write_text(json.dumps(document), encoding="utf-8")
        store = ConfigStore(path)
        configs = store.load()
        self.assertEqual((configs[0].name, configs[0].stream_key), ("Sealed", ""))
        self.assertEqual(store.unreadable_keys, ["Sealed"])

    def test_sealed_key_cannot_be_moved_into_another_purpose(self) -> None:
        from backend import secret_box
        sealed = secret_box.seal_stream_key(self.KEY)
        with self.assertRaises(secret_box.SecretBoxError):
            secret_box.unprotect(sealed, entropy=b"StreamNexa.Telegram.Settings.V1")

    def test_drive_journal_seals_keys_and_migrates_plaintext(self) -> None:
        path = self.root / "drive-jobs.json"
        job = {"stream": self.config().to_api(), "url": "https://drive.google.com/file/d/x/view", "status": "queued"}
        DriveJobStore(path).save({"job": job})
        self.assertNotIn(self.KEY, path.read_text(encoding="utf-8"))
        self.assertEqual(DriveJobStore(path).load()["job"]["stream"]["streamKey"], self.KEY)
        path.write_text(json.dumps({"version": 2, "jobs": {"legacy": job}}), encoding="utf-8")
        self.assertEqual(DriveJobStore(path).load()["legacy"]["stream"]["streamKey"], self.KEY)
        for stored in (path, self.root / "drive-jobs.json.bak"):
            self.assertNotIn(self.KEY, stored.read_text(encoding="utf-8"), stored.name)


class StreamKeyMaskingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.video = self.root / "video.mp4"
        self.video.write_bytes(b"fake")
        (self.root / "ffmpeg.exe").write_bytes(b"runtime")
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.emit = emit
        self.probe = patch("backend.manager.probe_media", new=AsyncMock(return_value=media()))
        self.probe.start()

    async def asyncTearDown(self) -> None:
        self.probe.stop()
        self.temporary.cleanup()

    def config(self, key: str = "abcd-efgh-ijkl-mnop") -> StreamConfig:
        start = format_start_at(datetime.now() + timedelta(minutes=5))
        return StreamConfig("Mask", str(self.video), key, False, start, "00:00:05", False, "Copy", "2500k")

    async def test_views_and_broadcasts_never_contain_the_stream_key(self) -> None:
        manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable), self.root / "logs", self.emit)
        await manager.initialize()
        try:
            added = await manager.add(self.config())
            self.assertEqual(added["streamKey"], "")
            self.assertTrue(added["streamKeyConfigured"])
            self.assertEqual(added["streamKeyHint"], "mnop")
            self.assertNotIn("abcd-efgh-ijkl-mnop", json.dumps(manager.snapshot()))
            self.assertNotIn("abcd-efgh-ijkl-mnop", json.dumps(self.events, default=str))
            # Persistence keeps the key sealed with DPAPI; only the engine opens it.
            stored = (self.root / "streams.json").read_text(encoding="utf-8")
            self.assertNotIn("abcd-efgh-ijkl-mnop", stored)
            self.assertNotIn('"StreamKey"', stored)
            self.assertEqual(ConfigStore(self.root / "streams.json").load()[0].stream_key, "abcd-efgh-ijkl-mnop")
            self.assertEqual(StreamConfig("x", "v", "short", False, "", "", False, "Copy", "20M").to_view()["streamKeyHint"], "")
        finally:
            await manager.close()

    async def test_blank_key_on_update_keeps_saved_key_and_new_key_replaces_it(self) -> None:
        manager = StreamManager(ConfigStore(self.root / "streams.json"), Path(sys.executable), self.root / "logs", self.emit)
        await manager.initialize()
        try:
            stream_id = (await manager.add(self.config()))["id"]
            await manager.update(stream_id, self.config(key=""))
            self.assertEqual(manager.streams[stream_id].config.stream_key, "abcd-efgh-ijkl-mnop")
            await manager.update(stream_id, self.config(key="replacement-key-0001"))
            self.assertEqual(manager.streams[stream_id].config.stream_key, "replacement-key-0001")
        finally:
            await manager.close()

    async def test_drive_replacement_with_blank_key_reuses_target_key(self) -> None:
        engine = StreamingEngine(self.root / "streams.json", self.root / "ffmpeg.exe", self.root / "logs", self.emit)
        await engine.initialize()
        try:
            stream_id = (await engine.manager.add(self.config()))["id"]
            payload = self.config(key="").to_api()
            payload["video"] = ""
            result = await engine.queue_drive_stream({"stream": payload, "url": "https://drive.google.com/open?id=abcdefghijk",
                                                      "clientId": "drive-mask-test", "targetId": stream_id})
            self.assertEqual(result["job"]["input"]["streamKey"], "")
            self.assertEqual(engine.drive_jobs["drive-mask-test"]["stream"]["streamKey"], "abcd-efgh-ijkl-mnop")
            await engine.cancel_drive_job("drive-mask-test")
        finally:
            await engine.close(preserve_sessions=True)


class ErrorClassificationTests(unittest.TestCase):
    def test_ffmpeg_words_containing_ram_or_start_are_not_misclassified(self) -> None:
        classify = StreamManager._classify_ffmpeg_error
        for tail, reason, expected in (
            (["Stream #0:0 -> #0:0 (copy)", "frame=  250 fps= 30"], "FFmpeg exit code 1", "FFMPEG_EXIT"),
            (["Error writing trailer of rtmps://a/***: Broken pipe"], "FFmpeg exit code 1", "FFMPEG_EXIT"),
            (["Last message repeated; restarting parameters"], "FFmpeg exit code 1", "FFMPEG_EXIT"),
            ([], "resource guard phát hiện RAM FFmpeg vượt ngưỡng an toàn", "MEMORY_PRESSURE"),
            (["Cannot allocate memory"], "FFmpeg exit code 1", "MEMORY_PRESSURE"),
            ([], "watchdog phát hiện treo", "FFMPEG_STALLED"),
            (["Connection to tcp://a.rtmps.youtube.com timed out"], "x", "NETWORK_TIMEOUT"),
            (["Error number -10054 occurred"], "x", "NETWORK_CONNECTION_RESET"),
            (["Server error: 403"], "x", "STREAM_AUTH_REJECTED"),
            (["No space left on device"], "x", "STORAGE_ERROR"),
            ([], "Không thể tạo tiến trình FFmpeg: [WinError 2]", "PROCESS_START_FAILED"),
        ):
            with self.subTest(expected=expected, tail=tail):
                self.assertEqual(classify(tail, reason), expected)


class DownloadPublishTests(unittest.TestCase):
    def test_completed_download_never_overwrites_a_file_that_appeared_meanwhile(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            video_dir = Path(temporary)
            manager = DriveDownloadManager(video_dir, AsyncMock())
            active = ActiveDownload(id="download-publish")
            active.destination = video_dir / "clip.mp4"
            partial = video_dir / "clip.mp4.download-publish.part"
            partial.write_bytes(b"downloaded")
            active.destination.write_bytes(b"operator copy")
            published = manager._publish(active, partial, "clip.mp4")
            self.assertEqual(published.name, "clip (2).mp4")
            self.assertEqual((video_dir / "clip.mp4").read_bytes(), b"operator copy")
            self.assertEqual(published.read_bytes(), b"downloaded")
            self.assertEqual(active.file_name, "clip (2).mp4")
            self.assertFalse(partial.exists())


class UnauthenticatedClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        args = argparse.Namespace(config=root / "streams.json", ffmpeg=Path(sys.executable), logs=root / "logs",
                                  token_file=root / "engine.token", host="127.0.0.1", port=0, allow_shutdown=False,
                                  heartbeat_file=root / "engine.heartbeat")
        self.daemon = EngineDaemon(args)
        self.run_task = asyncio.create_task(self.daemon.run())
        await asyncio.wait_for(self.daemon.started.wait(), timeout=5)
        self.port = self.daemon.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.daemon.stop_event.set()
        await asyncio.wait_for(self.run_task, timeout=10)
        self.temporary.cleanup()

    async def test_silent_connection_is_closed_after_hello_timeout(self) -> None:
        with patch.object(daemon_module, "HELLO_TIMEOUT_SECONDS", 0.2):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            self.assertEqual(await asyncio.wait_for(reader.read(), timeout=3), b"")
            writer.close()
        await asyncio.sleep(0.05)
        self.assertEqual(self.daemon.unauthenticated_clients, 0)

    async def test_pending_handshakes_are_bounded_and_counter_recovers(self) -> None:
        with patch.object(daemon_module, "MAX_UNAUTHENTICATED_CLIENTS", 2):
            held = [await asyncio.open_connection("127.0.0.1", self.port) for _ in range(2)]
            await asyncio.sleep(0.1)
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            self.assertEqual(await asyncio.wait_for(reader.read(), timeout=3), b"")
            writer.close()
            for _reader, held_writer in held:
                held_writer.close()
        await asyncio.sleep(0.1)
        self.assertEqual(self.daemon.unauthenticated_clients, 0)
        token = (Path(self.temporary.name) / "engine.token").read_text(encoding="utf-8")
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((json.dumps({"type": "hello", "token": token}) + "\n").encode())
        await writer.drain()
        ready = json.loads(await asyncio.wait_for(reader.readline(), timeout=3))
        self.assertEqual(ready["event"], "ready")
        state = json.loads(await asyncio.wait_for(reader.readline(), timeout=3))
        self.assertEqual(state["event"], "state")
        writer.close()


if __name__ == "__main__":
    unittest.main()
