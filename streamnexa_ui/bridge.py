from __future__ import annotations

import queue
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from PySide2.QtCore import QObject, QTimer, Signal

from .client import EngineClient, EngineClientError


# One explicit capability surface; no UI command can request daemon shutdown.
UI_COMMANDS = {
    "inspect-video",
    "list", "add", "update", "delete", "start", "stop",
    "list-videos", "delete-video", "list-drive-jobs", "queue-drive-stream", "cancel-drive-job", "dismiss-drive-job",
    "batch-load", "batch-save", "batch-schedule",
    "drive-fetch-add", "drive-fetch-cancel", "drive-fetch-list",
    "telegram-status", "telegram-verify", "telegram-discover-chats", "telegram-save", "telegram-test",
    "telegram-set-enabled", "telegram-remove", "get-settings", "update-settings",
}
CONTROL_COMMANDS = {"stop", "list", "list-drive-jobs"}


class EventMailbox:
    """Bound log traffic and coalesce reconstructable snapshots before Qt's queue."""
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: deque[tuple[str, Any]] = deque(maxlen=512)
        self.latest: dict[str, tuple[str, Any]] = {}

    def post(self, event: str, payload: Any) -> None:
        if event == "download-progress":
            key = f"progress:{(payload or {}).get('downloadId', '')}"
        elif event in {"state", "drive-job-state", "drive-fetch-state", "batch-state", "ready", "backend-exit", "protocol-error"}:
            key = "connection" if event in {"ready", "backend-exit", "protocol-error"} else event
        else:
            key = ""
        with self.lock:
            if key:
                self.latest[key] = (event, payload)
            else:
                self.events.append((event, payload))

    def drain(self) -> list[tuple[str, Any]]:
        with self.lock:
            result = list(self.events) + list(self.latest.values())
            self.events.clear()
            self.latest.clear()
            return result


class EngineBridge(QObject):
    events = Signal(str, object)

    def __init__(self, client: EngineClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.client = client
        self.mailbox = EventMailbox()
        client.on_event = self.mailbox.post
        self.workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qt-request")
        self.controls = ThreadPoolExecutor(max_workers=2, thread_name_prefix="qt-control")
        self.completed: queue.SimpleQueue = queue.SimpleQueue()
        self.callbacks: dict[int, tuple[Callable | None, Callable | None]] = {}
        self.sequence = 0
        self.closed = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.drain)
        self.timer.start(50)

    def start(self) -> None:
        self.client.start()

    def request(self, command: str, params: dict | None = None, *, success: Callable | None = None,
                failure: Callable | None = None) -> bool:
        if self.closed:
            return False
        if command not in UI_COMMANDS:
            raise ValueError("Command outside UI capability surface")
        # Reserve UI-side capacity for Stop/List even during long preflight.
        limit = 32 if command in CONTROL_COMMANDS else 24
        if len(self.callbacks) >= limit:
            if failure:
                failure(EngineClientError("UI_BUSY", "Đang có nhiều yêu cầu. Vui lòng đợi rồi thử lại."))
            return False
        self.sequence += 1
        request_id = self.sequence
        self.callbacks[request_id] = success, failure

        def worker() -> None:
            try:
                result = self.client.request(command, params)
            except Exception as exc:
                self.completed.put((request_id, False, exc))
            else:
                self.completed.put((request_id, True, result))

        (self.controls if command in CONTROL_COMMANDS else self.workers).submit(worker)
        return True

    def flush(self, command: str, params: dict, timeout: float = 3.0) -> bool:
        """One last request while the app closes; `close` cancels whatever is still queued."""
        if self.closed or command not in UI_COMMANDS:
            return False
        try:
            self.client.request(command, params, timeout)
            return True
        except Exception:
            return False

    def drain(self) -> None:
        if self.closed:
            return
        for event, payload in self.mailbox.drain():
            self.events.emit(event, payload)
        while not self.completed.empty():
            request_id, ok, value = self.completed.get_nowait()
            callbacks = self.callbacks.pop(request_id, (None, None))
            callback = callbacks[0 if ok else 1]
            if callback:
                callback(value)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        self.client.close()
        self.callbacks.clear()
        self.workers.shutdown(wait=False, cancel_futures=True)
        self.controls.shutdown(wait=False, cancel_futures=True)
