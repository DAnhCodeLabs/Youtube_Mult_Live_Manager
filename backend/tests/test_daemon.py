from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.daemon import ENGINE_CAPABILITIES, ENGINE_PROTOCOL_VERSION, EngineDaemon
from backend.notifications import TelegramNotification
from backend.telegram import TelegramFailure


class DaemonProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.args = argparse.Namespace(
            config=root / "streams.json",
            ffmpeg=Path(sys.executable),
            logs=root / "logs",
            token_file=root / "engine.token",
            host="127.0.0.1",
            port=0,
            allow_shutdown=False,
            heartbeat_file=root / "engine.heartbeat",
        )
        self.daemon = EngineDaemon(self.args)
        self.run_task = asyncio.create_task(self.daemon.run())
        ready = asyncio.create_task(self.daemon.started.wait())
        done, _ = await asyncio.wait((self.run_task, ready), timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if ready not in done:
            ready.cancel()
            await self.run_task
            self.fail("Daemon did not become ready")
        self.server = self.daemon.server
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.daemon.stop_event.set()
        await asyncio.wait_for(self.run_task, timeout=10)
        self.temporary.cleanup()

    async def connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection("127.0.0.1", self.port)

    @staticmethod
    async def send(writer: asyncio.StreamWriter, payload: dict) -> None:
        writer.write((json.dumps(payload) + "\n").encode())
        await writer.drain()

    @staticmethod
    async def receive(reader: asyncio.StreamReader) -> dict:
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        if not line:
            return {}
        return json.loads(line)

    async def test_rejects_wrong_token_and_closes_client(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": "x" * 64})
        response = await self.receive(reader)
        self.assertEqual(response["error"]["code"], "AUTH_FAILED")
        self.assertEqual(await self.receive(reader), {})
        writer.close()
        await writer.wait_closed()

    async def test_authenticated_client_can_disconnect_and_reattach_without_stopping_engine(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": self.daemon.token})
        ready = await self.receive(reader)
        self.assertEqual(ready["event"], "ready")
        self.assertEqual(ready["payload"]["protocolVersion"], ENGINE_PROTOCOL_VERSION)
        self.assertIn("telegram-settings-v1", ready["payload"]["capabilities"])
        self.assertIn("telegram-lifecycle-v1", ready["payload"]["capabilities"])
        self.assertIn("super-light-output-v3", ready["payload"]["capabilities"])
        self.assertIn("dual-clock-hard-cap-v2", ready["payload"]["capabilities"])
        self.assertEqual(set(ready["payload"]["capabilities"]), set(ENGINE_CAPABILITIES))
        self.assertEqual(len(ready["payload"]["sourceRevision"]), 64)
        self.assertFalse(ready["payload"]["allowShutdown"])
        self.assertEqual((await self.receive(reader))["event"], "state")
        self.assertEqual((await self.receive(reader))["event"], "drive-job-state")
        writer.close()
        await writer.wait_closed()

        reader2, writer2 = await self.connect()
        await self.send(writer2, {"type": "hello", "token": self.daemon.token})
        await self.receive(reader2)
        await self.receive(reader2)
        await self.receive(reader2)
        await self.send(writer2, {"id": 7, "command": "list", "params": {}})
        response = await self.receive(reader2)
        self.assertEqual(response, {"id": 7, "ok": True, "result": {"streams": []}})
        writer2.close()
        await writer2.wait_closed()

    async def test_internal_error_keeps_request_correlation_id(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": self.daemon.token})
        await self.receive(reader)
        await self.receive(reader)
        await self.receive(reader)
        with patch.object(self.daemon.engine, "execute", new=AsyncMock(side_effect=OSError("secret detail"))):
            await self.send(writer, {"id": 91, "command": "list", "params": {}})
            response = await self.receive(reader)
        self.assertEqual(response["id"], 91)
        self.assertEqual(response["error"]["code"], "INTERNAL_ERROR")
        self.assertNotIn("secret detail", response["error"]["message"])
        writer.close()
        await writer.wait_closed()

    async def test_slow_request_does_not_block_stop_on_same_connection(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": self.daemon.token})
        for _ in range(3):
            await self.receive(reader)
        entered, release = asyncio.Event(), asyncio.Event()

        async def execute(command, _params):
            if command == "add":
                entered.set()
                await release.wait()
                return {"saved": True}
            return {"stopped": True}

        with patch.object(self.daemon.engine, "execute", side_effect=execute):
            try:
                await self.send(writer, {"id": 91, "command": "add", "params": {}})
                await asyncio.wait_for(entered.wait(), 1)
                await self.send(writer, {"id": 92, "command": "stop", "params": {"id": 1}})
                stopped = await asyncio.wait_for(self.receive(reader), 1)
                self.assertEqual(stopped["id"], 92)
                self.assertEqual(stopped["result"], {"stopped": True})
                release.set()
                self.assertEqual((await self.receive(reader))["id"], 91)
            finally:
                release.set()
                writer.close()
                await writer.wait_closed()

    async def test_parameter_error_keeps_correlation_id_without_echoing_details(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": self.daemon.token})
        for _ in range(3):
            await self.receive(reader)
        with patch.object(self.daemon.engine, "execute", new=AsyncMock(side_effect=TypeError("synthetic secret detail"))):
            await self.send(writer, {"id": 93, "command": "start", "params": {}})
            response = await self.receive(reader)
        self.assertEqual(response["id"], 93)
        self.assertEqual(response["error"]["code"], "REQUEST_INVALID")
        self.assertNotIn("synthetic secret detail", response["error"]["message"])
        writer.close()
        await writer.wait_closed()

    async def test_second_daemon_cannot_read_token_or_initialize_same_data_root(self) -> None:
        second = EngineDaemon(self.args)
        with patch("backend.daemon.StreamingEngine") as constructing, patch.object(second, "_load_token") as token:
            with self.assertRaises(RuntimeError):
                await second.run()
            constructing.assert_not_called()
            token.assert_not_called()
        self.assertTrue(self.daemon.started.is_set())

    async def test_port_collision_fails_before_loading_business_state_and_releases_lock(self) -> None:
        from backend.instance_lock import EngineInstanceLock
        root = self.args.config.parent / "other-data-root"
        args = argparse.Namespace(**{**vars(self.args), "config": root / "streams.json", "logs": root / "logs",
                                     "token_file": root / "engine.token", "port": self.port})
        second = EngineDaemon(args)
        with patch("backend.daemon.StreamingEngine") as constructing, patch.object(second, "_load_token") as token:
            with self.assertRaises(OSError):
                await second.run()
            constructing.assert_not_called()
            token.assert_not_called()
        self.assertFalse(args.config.exists())
        lock = EngineInstanceLock(root)
        lock.acquire()
        lock.close()

    async def test_initialization_failure_preserves_corrupt_config_and_releases_lock(self) -> None:
        from backend.instance_lock import EngineInstanceLock
        root = self.args.config.parent / "corrupt-data-root"
        root.mkdir()
        args = argparse.Namespace(**{**vars(self.args), "config": root / "streams.json", "logs": root / "logs",
                                     "token_file": root / "engine.token", "port": 0, "heartbeat_file": root / "heartbeat"})
        args.config.write_bytes(b"{synthetic broken config")
        second = EngineDaemon(args)
        with self.assertRaises(Exception):
            await second.run()
        self.assertEqual(args.config.read_bytes(), b"{synthetic broken config")
        lock = EngineInstanceLock(root)
        lock.acquire()
        lock.close()

    async def test_authenticated_protocol_routes_telegram_commands(self) -> None:
        reader, writer = await self.connect()
        await self.send(writer, {"type": "hello", "token": self.daemon.token})
        await self.receive(reader)
        await self.receive(reader)
        await self.receive(reader)

        # Kiểm thử command thật ngay sau handshake v3.
        with patch.object(
            self.daemon.engine.telegram,
            "verify",
            new=AsyncMock(return_value={"id": "42", "username": "streamnexa_bot", "name": "StreamNexa"}),
        ):
            await self.send(writer, {"id": 92, "command": "telegram-verify", "params": {"token": "test"}})
            response = await self.receive(reader)
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["username"], "streamnexa_bot")
        writer.close()
        await writer.wait_closed()

    async def test_telegram_timeout_is_fail_open(self) -> None:
        notification = TelegramNotification("test-key", "test warning", 0, "failed")
        with patch.object(
            self.daemon.engine.telegram,
            "send_configured_or_raise",
            side_effect=TelegramFailure("TELEGRAM_TIMEOUT", "offline"),
        ):
            worker = asyncio.create_task(self.daemon.telegram_worker())
            self.daemon._queue_notification(notification)
            await asyncio.sleep(0.05)
            self.assertFalse(worker.done())
            self.assertIn("test-key", self.daemon.pending_notification_keys)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_lifecycle_notification_is_structured_deduplicated_and_secret_free(self) -> None:
        payload = {
            "type": "retrying",
            "streamUid": "stream-1",
            "sessionId": "session-1",
            "name": "Live nội bộ",
            "run247": True,
            "duration": "00:00:00",
            "retryCount": 1,
            "retryAt": "2026-08-25T12:00:05",
            "occurredAt": "2026-08-25T12:00:00",
            "reason": "FFmpeg exit code 1",
        }
        await self.daemon.emit("lifecycle", payload)
        await self.daemon.emit("lifecycle", payload)
        self.assertEqual(self.daemon.notification_queue.qsize(), 1)
        notification = self.daemon.notification_queue.get_nowait()
        self.assertEqual(notification.kind, "retrying")
        self.assertIn("<b>Mất kết nối · đang thử lại</b> · Live nội bộ", notification.text)
        self.assertNotIn("streamKey", notification.text)
        self.daemon.notification_queue.task_done()

    async def test_lifecycle_log_category_does_not_create_duplicate_alert(self) -> None:
        await self.daemon.emit(
            "log",
            {"timestamp": "12:00:00", "level": "ERROR", "category": "lifecycle", "message": "same transition"},
        )
        self.assertTrue(self.daemon.notification_queue.empty())

    async def test_engine_journal_persists_event_without_connected_ui(self) -> None:
        self.assertFalse(self.daemon.clients)
        await self.daemon.emit(
            "lifecycle",
            {
                "type": "recovered", "streamUid": "stream-1", "sessionId": "session-1",
                "name": "Live 1", "run247": True, "retryCount": 1, "downtimeMs": 3400,
            },
        )
        journal = self.args.logs / "operations.jsonl"
        self.assertTrue(journal.is_file())
        self.assertIn('"event":"lifecycle"', journal.read_text(encoding="utf-8"))

    async def test_heartbeat_is_written_atomically(self) -> None:
        worker = asyncio.create_task(self.daemon.heartbeat_worker())
        try:
            await asyncio.sleep(0.05)
            self.assertTrue(self.args.heartbeat_file.is_file())
            self.assertTrue(self.args.heartbeat_file.read_text(encoding="ascii").isdigit())
            self.assertFalse(self.args.heartbeat_file.with_suffix(".heartbeat.tmp").exists())
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_technical_burst_is_dropped_for_slow_client(self) -> None:
        class BufferedTransport:
            @staticmethod
            def get_write_buffer_size() -> int:
                return 300 * 1024

        class SlowWriter:
            transport = BufferedTransport()

            def __init__(self) -> None:
                self.writes = 0

            def write(self, _data: bytes) -> None:
                self.writes += 1

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

        writer = SlowWriter()
        self.daemon.clients.add(writer)  # type: ignore[arg-type]
        await self.daemon.broadcast(
            {"event": "log", "payload": {"category": "technical", "message": "burst"}}
        )
        self.assertEqual(writer.writes, 0)

        await self.daemon.broadcast(
            {"event": "state", "payload": {"streams": []}}
        )
        self.assertEqual(writer.writes, 1)


if __name__ == "__main__":
    unittest.main()
