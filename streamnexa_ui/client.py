from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


ENGINE_PROTOCOL_VERSION = 4
REQUIRED_CAPABILITIES = {
    "stream-control-v1",
    "drive-download-v1",
    "telegram-settings-v1",
    "telegram-lifecycle-v1",
    "super-light-output-v3",
    "dual-clock-hard-cap-v2",
    "media-clock-v1",
    "duration-calibration-v1",
    # A UI that edits playlists and the speed-guard mode must never talk to an engine without them.
    "playlist-v1",
    "speed-guard-v1",
    "drive-playlist-v1",
    "operational-journal-v1",
    "single-pass-playback-v1",
}
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
MEDIA_PREFLIGHT_REQUEST_TIMEOUT_SECONDS = 120.0
SINGLE_PASS_REQUEST_TIMEOUT_SECONDS = 300.0


def request_timeout_seconds(command: str, explicit_timeout: float | None = None, *, single_pass: bool = False) -> float:
    if explicit_timeout is not None:
        return explicit_timeout
    if command == "inspect-video" or (single_pass and command in {"add", "update", "start"}):
        return SINGLE_PASS_REQUEST_TIMEOUT_SECONDS
    if command in {"add", "update"}:
        return MEDIA_PREFLIGHT_REQUEST_TIMEOUT_SECONDS
    return DEFAULT_REQUEST_TIMEOUT_SECONDS


class EngineClientError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class _Pending:
    completed: threading.Event
    result: Any = None
    error: EngineClientError | None = None


class EngineClient:
    """Thread-safe NDJSON client; it never owns livestream business logic."""

    def __init__(
        self,
        token_file: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 39767,
        on_event: Callable[[str, Any], None] | None = None,
    ) -> None:
        self.token_file = token_file
        self.host = host
        self.port = port
        self.on_event = on_event or (lambda _event, _payload: None)
        self._socket: socket.socket | None = None
        self._reader = None
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 1
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._technical_window_started = time.monotonic()
        self._technical_forwarded = 0
        self._technical_dropped = 0

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._connection_loop, name="streamnexa-qt-engine", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._ready.clear()
        current = self._socket
        if current is not None:
            try:
                current.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            current.close()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._fail_pending(EngineClientError("CLIENT_CLOSED", "Giao diện đã đóng kết nối Engine."))

    def wait_ready(self, timeout: float = 20.0) -> bool:
        return self._ready.wait(timeout)

    def request(self, command: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        stream = (params or {}).get("stream") or {}
        once = stream.get("playbackMode") == "once" or (params or {}).get("playbackMode") == "once"
        effective_timeout = request_timeout_seconds(command, timeout, single_pass=once)
        if not self._ready.wait(min(effective_timeout, 3.0)):
            raise EngineClientError("BACKEND_UNAVAILABLE", "Python Engine chưa sẵn sàng.")
        with self._pending_lock:
            request_id = self._next_id
            self._next_id += 1
            pending = _Pending(threading.Event())
            self._pending[request_id] = pending
        try:
            self._send({"id": request_id, "command": command, "params": params or {}})
            if not pending.completed.wait(effective_timeout):
                raise EngineClientError("BACKEND_TIMEOUT", f"Engine không phản hồi lệnh {command}.")
            if pending.error:
                raise pending.error
            return pending.result
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def _read_token(self) -> str:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise EngineClientError("TOKEN_NOT_FOUND", "Chưa có khóa xác thực local Engine.") from exc
        if len(token) < 32:
            raise EngineClientError("TOKEN_INVALID", "Khóa xác thực local Engine không hợp lệ.")
        return token

    def _connect(self) -> None:
        token = self._read_token()
        connection = socket.create_connection((self.host, self.port), timeout=2.0)
        connection.settimeout(4.0)
        reader = connection.makefile("rb")
        connection.sendall((json.dumps({"type": "hello", "token": token}, separators=(",", ":")) + "\n").encode("utf-8"))
        line = reader.readline(MAX_MESSAGE_BYTES + 1)
        if not line or len(line) > MAX_MESSAGE_BYTES:
            connection.close()
            raise EngineClientError("BACKEND_PROTOCOL", "Engine không trả handshake hợp lệ.")
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            connection.close()
            raise EngineClientError("BACKEND_PROTOCOL", "Engine trả dữ liệu handshake không hợp lệ.") from exc
        if not isinstance(message, dict):
            reader.close()
            connection.close()
            raise EngineClientError("BACKEND_PROTOCOL", "Engine trả handshake sai cấu trúc.")
        if message.get("event") != "ready":
            connection.close()
            error = message.get("error") if isinstance(message, dict) else None
            raise EngineClientError(str((error or {}).get("code") or "AUTH_FAILED"), str((error or {}).get("message") or "Engine từ chối kết nối."))
        payload = message.get("payload") or {}
        capabilities = set(payload.get("capabilities") or [])
        if payload.get("protocolVersion") != ENGINE_PROTOCOL_VERSION or not REQUIRED_CAPABILITIES.issubset(capabilities):
            connection.close()
            raise EngineClientError("ENGINE_UPDATE_REQUIRED", "Engine đang chạy chưa hỗ trợ phiên bản giao diện này. Hãy dừng các live/lịch vào lúc bảo trì, cập nhật và khởi động lại engine, sau đó mở lại giao diện.")
        connection.settimeout(None)
        self._socket = connection
        self._reader = reader
        self._ready.set()
        self.on_event("ready", payload)

    def _connection_loop(self) -> None:
        delay = 0.5
        was_connected = False
        while not self._stop.is_set():
            try:
                self._connect()
                was_connected = True
                delay = 0.5
                self._receive_loop()
            except EngineClientError as exc:
                self.on_event("protocol-error", {"code": exc.code, "message": str(exc)})
                if exc.code == "ENGINE_UPDATE_REQUIRED":
                    return
            except (ConnectionError, OSError) as exc:
                if was_connected:
                    self.on_event("backend-exit", {"message": f"Mất kết nối Engine: {exc}"})
            finally:
                self._ready.clear()
                current = self._socket
                self._socket = None
                self._reader = None
                if current is not None:
                    try:
                        current.close()
                    except OSError:
                        pass
                self._fail_pending(EngineClientError("BACKEND_DISCONNECTED", "Mất kết nối với Python Engine."))
            if not self._stop.wait(delay):
                delay = min(delay * 1.8, 5.0)

    def _receive_loop(self) -> None:
        assert self._reader is not None
        while not self._stop.is_set():
            line = self._reader.readline(MAX_MESSAGE_BYTES + 1)
            if not line:
                raise ConnectionError("Engine đã đóng socket.")
            if len(line) > MAX_MESSAGE_BYTES:
                raise EngineClientError("BACKEND_PROTOCOL", "Engine trả một thông điệp vượt giới hạn an toàn.")
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.on_event("protocol-error", {"message": "Engine trả một dòng JSON không hợp lệ."})
                continue
            if not isinstance(message, dict):
                self.on_event("protocol-error", {"message": "Engine trả thông điệp sai cấu trúc."})
                continue
            if "event" in message:
                event = str(message["event"])
                payload = message.get("payload")
                if event == "log" and isinstance(payload, dict) and payload.get("category") == "technical":
                    if not self._allow_technical_event():
                        continue
                self.on_event(event, payload)
                continue
            request_id = message.get("id")
            if not isinstance(request_id, int):
                continue
            with self._pending_lock:
                pending = self._pending.get(request_id)
            if pending is None:
                continue
            if message.get("ok") is True:
                pending.result = message.get("result")
            else:
                error = message.get("error") or {}
                pending.error = EngineClientError(str(error.get("code") or "BACKEND_ERROR"), str(error.get("message") or "Engine từ chối yêu cầu."))
            pending.completed.set()

    def _allow_technical_event(self) -> bool:
        """Bound reconstructable FFmpeg log traffic before it reaches the UI mailbox."""
        now = time.monotonic()
        if now - self._technical_window_started >= 1.0:
            if self._technical_dropped:
                self.on_event(
                    "log",
                    {
                        "level": "WARN",
                        "category": "technical",
                        "message": f"Đã rút gọn {self._technical_dropped} dòng log kỹ thuật dồn dập để bảo vệ bộ nhớ giao diện.",
                    },
                )
            self._technical_window_started = now
            self._technical_forwarded = 0
            self._technical_dropped = 0
        if self._technical_forwarded >= 20:
            self._technical_dropped += 1
            return False
        self._technical_forwarded += 1
        return True

    def _send(self, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            current = self._socket
            if current is None:
                raise EngineClientError("BACKEND_UNAVAILABLE", "Python Engine chưa sẵn sàng.")
            try:
                current.sendall(encoded)
            except OSError as exc:
                raise EngineClientError("BACKEND_DISCONNECTED", "Không thể gửi yêu cầu tới Engine.") from exc

    def _fail_pending(self, error: EngineClientError) -> None:
        with self._pending_lock:
            pending_items = list(self._pending.values())
        for pending in pending_items:
            if pending.completed.is_set():
                continue
            pending.error = error
            pending.completed.set()

