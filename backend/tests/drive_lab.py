"""Loopback stand-in for Google Drive's download endpoint (real HTTP, real files).

Each file id is served according to its spec: a normal file, a sign-in page (not shared), a
non-video name, a throttled body, or a number of failures (HTTP 503 / dropped body) before success.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse


@dataclass
class DriveFile:
    path: Path | None = None
    name: str = "video.mp4"
    mode: str = "ok"            # ok | html | drop
    rate: int = 0               # bytes per second; 0 = unthrottled
    fail_first: int = 0         # this many requests answer HTTP 503 first
    requests: int = 0
    range_requests: int = 0     # link checks (Range: bytes=0-0)
    body_bytes: int = 0         # bytes of full downloads only
    active: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


class DriveLab:
    def __init__(self) -> None:
        self.files: dict[str, DriveFile] = {}
        self.peak_active = 0
        self._active = 0
        self._lock = threading.Lock()
        lab = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 - http.server naming
                query = parse_qs(urlparse(self.path).query)
                spec = lab.files.get((query.get("id") or [""])[0])
                if spec is None:
                    self.send_error(404)
                    return
                with spec.lock:
                    spec.requests += 1
                    failing = spec.requests <= spec.fail_first
                if failing:
                    self.send_error(503)
                    return
                if spec.mode == "html":
                    body = b"<html><body>Sign in</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                data = spec.path.read_bytes() if spec.path else b"not a video"
                if self.headers.get("Range") == "bytes=0-0":
                    with spec.lock:
                        spec.range_requests += 1
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(spec.name)}")
                    self.send_header("Content-Range", f"bytes 0-0/{len(data)}")
                    self.send_header("Content-Length", "1")
                    self.end_headers()
                    self.wfile.write(data[:1])
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(spec.name)}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with lab._lock:
                    lab._active += 1
                    lab.peak_active = max(lab.peak_active, lab._active)
                try:
                    chunk = 64 * 1024
                    started = time.monotonic()
                    for offset in range(0, len(data), chunk):
                        if spec.mode == "drop" and offset >= len(data) // 2:
                            spec.mode = "ok"  # drop once, then serve normally
                            return
                        self.wfile.write(data[offset:offset + chunk])
                        spec.body_bytes += min(chunk, len(data) - offset)
                        if spec.rate:
                            ahead = (offset + chunk) / spec.rate - (time.monotonic() - started)
                            if ahead > 0:
                                time.sleep(ahead)
                except (ConnectionError, OSError):
                    return
                finally:
                    with lab._lock:
                        lab._active -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, name="drive-lab", daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/download"

    def add(self, file_id: str, **spec) -> str:
        self.files[file_id] = DriveFile(**spec)
        return f"https://drive.google.com/file/d/{file_id}/view?usp=sharing"

    def __enter__(self) -> "DriveLab":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()
