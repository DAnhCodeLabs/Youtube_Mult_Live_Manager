from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.downloads import DownloadFailure
from backend.engine import StreamingEngine
from backend.file_security import secure_existing_data_files, secure_token_file
from backend.instance_lock import EngineInstanceLock
from backend.manager import BusinessError
from backend.models import ValidationError
from backend.notifications import TelegramNotification, format_lifecycle_notification, format_operational_notification
from backend.operational_journal import OperationalJournal
from backend.telegram import TelegramFailure


logger = logging.getLogger("streaming-engine")
CLIENT_WRITE_TIMEOUT_SECONDS = 0.5
CLIENT_TECHNICAL_BACKLOG_BYTES = 256 * 1024
HEARTBEAT_INTERVAL_SECONDS = 10.0
ENGINE_PROTOCOL_VERSION = 4
ENGINE_CAPABILITIES = (
    "stream-control-v1",
    "drive-download-v1",
    "telegram-settings-v1",
    "resource-guard-v1",
    "telegram-lifecycle-v1",
    # v3 xác nhận đúng lõi Siêu Nhẹ: video copy, audio AAC chuẩn hóa và pacing -re; UI không thể nối
    # nhầm daemon dev cũ.
    "super-light-output-v3",
    "dual-clock-hard-cap-v2",
    "media-clock-v1",
    "duration-calibration-v1",
    "engine-settings-v1",
    "ingest-failover-v1",
    "operational-journal-v1",
    "single-pass-playback-v1",
    "playlist-v1",
    "speed-guard-v1",
    "drive-playlist-v1",
)
TELEGRAM_QUEUE_LIMIT = 512
TELEGRAM_MIN_SEND_INTERVAL_SECONDS = 1.05
TELEGRAM_RETRY_DELAYS_SECONDS = (5.0, 15.0, 30.0, 60.0, 120.0)
TELEGRAM_TRANSIENT_ERRORS = {
    "TELEGRAM_TIMEOUT",
    "TELEGRAM_NETWORK_ERROR",
    "TELEGRAM_RATE_LIMIT",
    "TELEGRAM_SERVER_ERROR",
    "TELEGRAM_RESPONSE_INVALID",
}
MAX_CLIENT_REQUESTS = 32
MAX_ENGINE_REQUESTS = 128
CONTROL_COMMANDS = {"stop", "list", "list-drive-jobs"}
# A local process must authenticate promptly; idle unauthenticated sockets
# cannot accumulate and exhaust the loopback listener.
HELLO_TIMEOUT_SECONDS = 10.0
MAX_UNAUTHENTICATED_CLIENTS = 16


def backend_source_revision() -> str:
    """Fingerprint code loaded by a source-mode daemon at process start."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).resolve().parent.glob("*.py"), key=lambda item: item.name):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


SOURCE_REVISION = backend_source_revision()


def configure_daemon_log(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_dir / "engine-daemon.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)


class EngineDaemon:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.clients: set[asyncio.StreamWriter] = set()
        # Data stores and token are not opened until the data-root lock and TCP
        # bind have both succeeded in run(). A losing launcher has no side effects.
        self.token = ""
        # Daemon luôn ghi operational journal trước broadcast, kể cả lúc UI/RDP đã đóng.
        self.journal: OperationalJournal | None = None
        self.engine: StreamingEngine | None = None
        self.instance_lock = EngineInstanceLock(args.config.parent)
        self.server: asyncio.Server | None = None
        self.started = asyncio.Event()
        self.request_tasks: set[asyncio.Task[None]] = set()
        self.client_tasks: set[asyncio.Task[Any]] = set()
        self.notification_queue: asyncio.Queue[TelegramNotification] = asyncio.Queue(maxsize=TELEGRAM_QUEUE_LIMIT)
        self.pending_notification_keys: set[str] = set()
        self.delivered_notification_keys: dict[str, float] = {}
        self.telegram_retry_tasks: set[asyncio.Task[None]] = set()
        self.last_telegram_attempt_at = 0.0
        self.telegram_task: asyncio.Task[None] | None = None
        self.heartbeat_task: asyncio.Task[None] | None = None
        self.stop_event = asyncio.Event()
        self.unauthenticated_clients = 0

    def _journal(self, event: str, payload: dict[str, Any]) -> None:
        try:
            if self.journal is not None:
                self.journal.append(event, payload)
        except Exception as exc:
            # Audit I/O không được lan ngược vào scheduler hoặc FFmpeg.
            logger.warning("Operational journal write failed type=%s", type(exc).__name__)

    @staticmethod
    def _load_token(path: Path) -> str:
        # Tạo atomic với DACL bảo vệ trước khi ghi bí mật; token cũ được siết lại quyền mỗi lần
        # engine khởi động (fail-open).
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if len(token) >= 32:
                secure_token_file(path)
                return token
        token = secrets.token_urlsafe(48)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            secure_token_file(temporary)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(token)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return token

    async def emit(self, event: str, payload: dict[str, Any]) -> None:
        self._journal(event, payload)
        await self.broadcast({"event": event, "payload": payload})
        try:
            notification = (
                format_lifecycle_notification(payload)
                if event == "lifecycle"
                else format_operational_notification(payload) if event == "log" else None
            )
            if notification:
                self._queue_notification(notification)
        except Exception as exc:
            # Formatter fail-open; payload lỗi không được phép tác động scheduler/state machine
            # livestream.
            logger.warning("Telegram notification formatting isolated error type=%s", type(exc).__name__)

    def _queue_notification(self, notification: TelegramNotification, *, retry: bool = False) -> bool:
        if not retry and (
            notification.key in self.pending_notification_keys
            or notification.key in self.delivered_notification_keys
        ):
            return False
        if self.notification_queue.full():
            if notification.priority != 0:
                logger.warning("Telegram notification queue full; dropped kind=%s", notification.kind)
                if retry:
                    self.pending_notification_keys.discard(notification.key)
                return False
            try:
                evicted = self.notification_queue.get_nowait()
                self.notification_queue.task_done()
                self.pending_notification_keys.discard(evicted.key)
                logger.warning("Telegram notification queue full; evicted kind=%s for critical event", evicted.kind)
            except asyncio.QueueEmpty:
                pass
        try:
            self.notification_queue.put_nowait(notification)
            self.pending_notification_keys.add(notification.key)
            self._journal(
                "telegram_delivery",
                {"status": "queued", "kind": notification.kind, "key": notification.key, "attempt": notification.attempt},
            )
            return True
        except asyncio.QueueFull:
            logger.warning("Telegram notification queue remained full; dropped kind=%s", notification.kind)
            if retry:
                self.pending_notification_keys.discard(notification.key)
            return False

    async def _requeue_notification(self, notification: TelegramNotification, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            self._queue_notification(notification, retry=True)
        except asyncio.CancelledError:
            raise

    async def broadcast(self, message: dict[str, Any]) -> None:
        encoded = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        pending: list[asyncio.StreamWriter] = []
        payload = message.get("payload")
        technical = (
            message.get("event") == "log"
            and isinstance(payload, dict)
            and payload.get("category") == "technical"
        )
        for writer in tuple(self.clients):
            try:
                # Bỏ log kỹ thuật có thể tái tạo khi client chậm; sự kiện nghiệp vụ vẫn được gửi với
                # timeout cứng.
                transport = writer.transport
                if technical and transport is not None and transport.get_write_buffer_size() >= CLIENT_TECHNICAL_BACKLOG_BYTES:
                    continue
                writer.write(encoded)
                pending.append(writer)
            except (ConnectionError, OSError):
                self.clients.discard(writer)
                writer.close()
        # Enqueue each event to every client before yielding. Concurrent emits
        # therefore retain the same order on all clients; slow drains run in
        # parallel and never multiply the domain-operation timeout by N clients.
        async def flush(writer: asyncio.StreamWriter) -> None:
            try:
                await asyncio.wait_for(writer.drain(), timeout=CLIENT_WRITE_TIMEOUT_SECONDS)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                self.clients.discard(writer)
                writer.close()
        if pending:
            await asyncio.gather(*(flush(writer) for writer in pending))

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if not peer or peer[0] not in {"127.0.0.1", "::1"}:
            writer.close()
            return
        if self.unauthenticated_clients >= MAX_UNAUTHENTICATED_CLIENTS:
            writer.close()
            return
        self.unauthenticated_clients += 1
        authenticated = False
        task = asyncio.current_task()
        self.client_tasks.add(task)
        requests: set[asyncio.Task[None]] = set()
        try:
            while True:
                if authenticated:
                    line = await reader.readline()
                else:
                    line = await asyncio.wait_for(reader.readline(), timeout=HELLO_TIMEOUT_SECONDS)
                if not line:
                    break
                request: dict[str, Any] = {}
                try:
                    request = json.loads(line)
                    if not isinstance(request, dict):
                        raise ValueError("Request không phải object")
                    if not authenticated:
                        if request.get("type") != "hello" or not secrets.compare_digest(str(request.get("token") or ""), self.token):
                            await self._write(writer, {"id": None, "ok": False, "error": {"code": "AUTH_FAILED", "message": "Không thể xác thực local streaming engine."}})
                            return
                        authenticated = True
                        self.unauthenticated_clients -= 1
                        self.clients.add(writer)
                        # Handshake fail-fast theo protocol và capability, ngăn UI mới âm thầm dùng
                        # backend cũ.
                        await self._write(
                            writer,
                            {
                                "event": "ready",
                                "payload": {
                                    "version": ENGINE_PROTOCOL_VERSION,
                                    "protocolVersion": ENGINE_PROTOCOL_VERSION,
                                    "persistent": True,
                                    "capabilities": list(ENGINE_CAPABILITIES),
                                    "sourceRevision": SOURCE_REVISION,
                                    "allowShutdown": bool(self.args.allow_shutdown),
                                },
                            },
                        )
                        await self._write(writer, {"event": "state", "payload": {"streams": self.engine.manager.snapshot()}})
                        await self._write(writer, {"event": "drive-job-state", "payload": {"jobs": self.engine.drive_job_snapshot()}})
                        continue
                    request_id = request.get("id")
                    command = request.get("command")
                    params = request.get("params") or {}
                    if not isinstance(request_id, int) or not isinstance(command, str) or not isinstance(params, dict):
                        raise BusinessError("REQUEST_INVALID", "Request thiếu id, command hoặc params hợp lệ.")
                    if command == "shutdown-engine" and self.args.allow_shutdown:
                        if self.request_tasks:
                            raise BusinessError("ENGINE_BUSY", "Engine đang xử lý yêu cầu; hãy chờ hoàn tất trước khi khởi động lại.")
                        await self._write(writer, {"id": request_id, "ok": True, "result": None})
                        self.stop_event.set()
                        return
                    reserve = 8 if command in CONTROL_COMMANDS else 0
                    if len(requests) >= MAX_CLIENT_REQUESTS + reserve or len(self.request_tasks) >= MAX_ENGINE_REQUESTS + reserve:
                        raise BusinessError("ENGINE_BUSY", "Engine đang xử lý nhiều yêu cầu; vui lòng thử lại.")
                    pending = asyncio.create_task(self._execute_request(writer, request_id, command, params), name=f"request-{request_id}")
                    requests.add(pending)
                    self.request_tasks.add(pending)
                    pending.add_done_callback(requests.discard)
                    pending.add_done_callback(self.request_tasks.discard)
                except (BusinessError, ValidationError, DownloadFailure, TelegramFailure) as exc:
                    await self._write(writer, {"id": request.get("id") if isinstance(request, dict) else None, "ok": False, "error": {"code": exc.code, "message": str(exc)}})
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    correlation_id = request.get("id") if isinstance(request, dict) else None
                    await self._write(writer, {"id": correlation_id if type(correlation_id) is int else None, "ok": False, "error": {"code": "REQUEST_INVALID", "message": "Request không hợp lệ."}})
                except Exception as exc:
                    logger.error("Unhandled daemon request error type=%s", type(exc).__name__)
                    # Giữ correlation id hợp lệ để UI nhận INTERNAL_ERROR ngay; chi tiết chỉ nằm
                    # trong daemon log.
                    correlation_id = request.get("id") if isinstance(request, dict) else None
                    await self._write(writer, {"id": correlation_id, "ok": False, "error": {"code": "INTERNAL_ERROR", "message": "Streaming engine gặp lỗi nội bộ."}})
        except (ConnectionError, OSError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            if not authenticated:
                self.unauthenticated_clients -= 1
            self.client_tasks.discard(task)
            self.clients.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _execute_request(self, writer: asyncio.StreamWriter, request_id: int, command: str, params: dict[str, Any]) -> None:
        try:
            result = await self.engine.execute(command, params)
            response = {"id": request_id, "ok": True, "result": result}
        except (BusinessError, ValidationError, DownloadFailure, TelegramFailure) as exc:
            response = {"id": request_id, "ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except (TypeError, ValueError):
            response = {"id": request_id, "ok": False, "error": {"code": "REQUEST_INVALID", "message": "Tham số yêu cầu không hợp lệ."}}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Unhandled daemon request error type=%s", type(exc).__name__)
            response = {"id": request_id, "ok": False, "error": {"code": "INTERNAL_ERROR", "message": "Streaming engine gặp lỗi nội bộ."}}
        try:
            await self._write(writer, response)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            pass

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        writer.write((json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        await asyncio.wait_for(writer.drain(), timeout=CLIENT_WRITE_TIMEOUT_SECONDS)

    async def telegram_worker(self) -> None:
        while True:
            notification = await self.notification_queue.get()
            try:
                wait_for_rate_limit = (
                    self.last_telegram_attempt_at
                    + TELEGRAM_MIN_SEND_INTERVAL_SECONDS
                    - time.monotonic()
                )
                if wait_for_rate_limit > 0:
                    await asyncio.sleep(wait_for_rate_limit)
                self.last_telegram_attempt_at = time.monotonic()
                self._journal(
                    "telegram_delivery",
                    {"status": "sending", "kind": notification.kind, "key": notification.key, "attempt": notification.attempt},
                )
                # Lỗi tạm thời được retry có giới hạn, lỗi cấu hình dừng ngay; mọi I/O vẫn nằm ngoài
                # luồng FFmpeg.
                await asyncio.to_thread(self.engine.telegram.send_configured_or_raise, notification.text)
            except TelegramFailure as exc:
                if exc.code in TELEGRAM_TRANSIENT_ERRORS and notification.attempt < len(TELEGRAM_RETRY_DELAYS_SECONDS):
                    delay = exc.retry_after or TELEGRAM_RETRY_DELAYS_SECONDS[notification.attempt]
                    notification.attempt += 1
                    task = asyncio.create_task(
                        self._requeue_notification(notification, delay),
                        name=f"telegram-retry-{notification.attempt}",
                    )
                    self.telegram_retry_tasks.add(task)
                    task.add_done_callback(self.telegram_retry_tasks.discard)
                    self._journal(
                        "telegram_delivery",
                        {
                            "status": "retrying", "kind": notification.kind, "key": notification.key,
                            "attempt": notification.attempt, "code": exc.code, "delaySeconds": delay,
                        },
                    )
                    logger.warning(
                        "Telegram delivery retry scheduled kind=%s attempt=%s code=%s delay=%.1fs",
                        notification.kind,
                        notification.attempt,
                        exc.code,
                        delay,
                    )
                else:
                    self.pending_notification_keys.discard(notification.key)
                    self._journal(
                        "telegram_delivery",
                        {"status": "dropped", "kind": notification.kind, "key": notification.key, "attempt": notification.attempt, "code": exc.code},
                    )
                    logger.warning("Telegram delivery dropped kind=%s code=%s", notification.kind, exc.code)
            except Exception as exc:
                self.pending_notification_keys.discard(notification.key)
                self._journal(
                    "telegram_delivery",
                    {"status": "dropped", "kind": notification.kind, "key": notification.key, "attempt": notification.attempt, "code": type(exc).__name__},
                )
                logger.warning("Telegram delivery isolated unexpected error type=%s", type(exc).__name__)
            else:
                self.pending_notification_keys.discard(notification.key)
                self.delivered_notification_keys[notification.key] = time.monotonic()
                self._journal(
                    "telegram_delivery",
                    {"status": "delivered", "kind": notification.kind, "key": notification.key, "attempt": notification.attempt},
                )
                while len(self.delivered_notification_keys) > 2_000:
                    self.delivered_notification_keys.pop(next(iter(self.delivered_notification_keys)))
            finally:
                self.notification_queue.task_done()

    async def heartbeat_worker(self) -> None:
        heartbeat_file = getattr(self.args, "heartbeat_file", None)
        if heartbeat_file is None:
            return
        path = Path(heartbeat_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        while True:
            # Heartbeat atomic chứng minh event loop thực sự còn chạy. File cố định nên không làm
            # tăng dung lượng ổ C.
            temporary.write_text(str(int(asyncio.get_running_loop().time() * 1000)), encoding="ascii")
            os.replace(temporary, path)
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def run(self) -> None:
        self.instance_lock.acquire()
        try:
            self.server = await asyncio.start_server(self.handle_client, self.args.host, self.args.port,
                                                     limit=256 * 1024, start_serving=False)
            self.token = self._load_token(self.args.token_file)
            insecure = await asyncio.to_thread(secure_existing_data_files, self.args.config.parent)
            if insecure:
                logger.warning("Could not apply private ACL to data files: %s", ", ".join(insecure))
            self.journal = OperationalJournal(self.args.logs / "operations.jsonl")
            self.engine = StreamingEngine(self.args.config, self.args.ffmpeg, self.args.logs, self.emit)
            logger.info("Streaming engine starting on %s:%s", self.args.host, self.args.port)
            self._journal("engine", {"status": "starting", "host": self.args.host, "port": self.args.port})
            self.heartbeat_task = asyncio.create_task(self.heartbeat_worker(), name="engine-heartbeat")
            await self.engine.initialize()
            self.telegram_task = asyncio.create_task(self.telegram_worker(), name="telegram-notifier")
            await self.server.start_serving()
            self.started.set()
            await self.stop_event.wait()
        finally:
            if self.server:
                self.server.close()
                await self.server.wait_closed()
            for writer in tuple(self.clients):
                writer.close()
            pending = list(self.request_tasks | self.client_tasks)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if self.telegram_task:
                self.telegram_task.cancel()
                await asyncio.gather(self.telegram_task, return_exceptions=True)
            for task in tuple(self.telegram_retry_tasks):
                task.cancel()
            if self.telegram_retry_tasks:
                await asyncio.gather(*self.telegram_retry_tasks, return_exceptions=True)
            if self.heartbeat_task:
                self.heartbeat_task.cancel()
                await asyncio.gather(self.heartbeat_task, return_exceptions=True)
            try:
                if self.engine is not None:
                    await self.engine.close(preserve_sessions=True)
                logger.info("Streaming engine stopped; active intents preserved")
                self._journal("engine", {"status": "stopped", "activeIntentsPreserved": True})
            finally:
                self.instance_lock.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Persistent StreamNexa streaming engine")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ffmpeg", type=Path, required=True)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=39765)
    parser.add_argument("--heartbeat-file", type=Path)
    parser.add_argument("--allow-shutdown", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    configure_daemon_log(args.logs)
    try:
        raise SystemExit(asyncio.run(EngineDaemon(args).run()))
    except Exception:
        logger.exception("Streaming engine terminated unexpectedly")
        raise
    except KeyboardInterrupt:
        raise SystemExit(0)
