"""Loopback stand-in for a YouTube ingest that survives reconnects and can throttle the uplink.

Each publisher connection gets its own FFmpeg RTMP listener (on a private port) recording exactly
what arrives, so a session that reconnects (playlist hand-over, retry, speed reconnect) is recorded
as consecutive parts. Bytes from the publisher pass through a relay that can pause or rate-limit
them, which makes FFmpeg's TCP writes block exactly as on a congested uplink. No YouTube, no key.
"""
from __future__ import annotations

import asyncio
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
FFMPEG = ROOT / "bin" / "ffmpeg.exe"
FFPROBE = ROOT / "bin" / "ffprobe.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHUNK = 16 * 1024
SOCKET_BUFFER = 64 * 1024
# RTMP handshake, connect and metadata stay below this; more than this is audio and video.
SETUP_BYTES = 16 * 1024


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def media_seconds(path: Path) -> float:
    if not path.is_file() or path.stat().st_size == 0:
        return 0.0
    result = subprocess.run([str(FFPROBE), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                            capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    try:
        return float(result.stdout.strip() or 0)
    except ValueError:
        return 0.0


@dataclass
class Connection:
    index: int
    output: Path
    opened_at: float
    closed_at: float | None = None
    process: subprocess.Popen | None = None
    bytes_in: int = 0
    media_at: float | None = None  # first audio/video from the publisher
    tasks: list[asyncio.Task] = field(default_factory=list)


class RtmpLab:
    def __init__(self, root: Path, key: str, name: str = "lab") -> None:
        self.root, self.key, self.name = root, key, name
        self.port = free_port()
        self.server: asyncio.base_events.Server | None = None
        self.connections: list[Connection] = []
        # Bytes per second allowed from the publisher; None = unlimited, 0 = paused.
        # A callable receives the connection index so a reconnect can get a different link.
        self.rate: float | None | Callable[[int], float | None] = None
        self.drop_current = False
        # Network down: new connections are refused (closed at once) while this is True.
        self.refuse = False

    @property
    def url(self) -> str:
        return f"rtmp://127.0.0.1:{self.port}/live"

    async def start(self) -> "RtmpLab":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        return self

    def _rate_for(self, index: int) -> float | None:
        return self.rate(index) if callable(self.rate) else self.rate

    async def _handle(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        if self.refuse:
            client_writer.close()
            return
        sock = client_writer.get_extra_info("socket")
        if sock is not None:
            # Small receive window: a throttled relay pushes back on FFmpeg within a second.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER)
        index = len(self.connections)
        connection = Connection(index, self.root / f"{self.name}-part{index}.flv", time.monotonic())
        self.connections.append(connection)
        internal = free_port()
        connection.process = subprocess.Popen(
            [str(FFMPEG), "-hide_banner", "-loglevel", "error", "-listen", "1", "-i",
             f"rtmp://127.0.0.1:{internal}/live/{self.key}", "-c", "copy", "-f", "flv", "-y", str(connection.output)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        upstream = None
        for _ in range(200):
            try:
                upstream = await asyncio.open_connection("127.0.0.1", internal)
                break
            except OSError:
                await asyncio.sleep(0.05)
        if upstream is None:
            client_writer.close()
            connection.closed_at = time.monotonic()
            return
        server_reader, server_writer = upstream

        async def publisher_to_receiver() -> None:
            free_at = 0.0
            while True:
                rate = self._rate_for(index)
                while rate == 0 and not self.drop_current:
                    await asyncio.sleep(0.05)
                    rate = self._rate_for(index)
                if self.drop_current:
                    return
                data = await client_reader.read(CHUNK)
                if not data:
                    return
                server_writer.write(data)
                await server_writer.drain()
                connection.bytes_in += len(data)
                if connection.media_at is None and connection.bytes_in > SETUP_BYTES:
                    connection.media_at = time.monotonic()
                if rate:
                    # Pace on the clock: Windows rounds each short sleep up to 16 ms, which halved the rate.
                    free_at = max(free_at, time.monotonic() - 0.05) + len(data) / rate
                    if free_at > time.monotonic():
                        await asyncio.sleep(free_at - time.monotonic())

        async def receiver_to_publisher() -> None:
            while data := await server_reader.read(CHUNK):
                client_writer.write(data)
                await client_writer.drain()

        connection.tasks = [asyncio.create_task(publisher_to_receiver()), asyncio.create_task(receiver_to_publisher())]
        try:
            await asyncio.wait(connection.tasks, return_when=asyncio.FIRST_COMPLETED)
        except (ConnectionError, OSError):
            pass
        finally:
            for task in connection.tasks:
                task.cancel()
            await asyncio.gather(*connection.tasks, return_exceptions=True)
            for writer in (client_writer, server_writer):
                writer.close()
            connection.closed_at = time.monotonic()
            self.drop_current = False
            await asyncio.to_thread(self._wait, connection)

    @staticmethod
    def _wait(connection: Connection) -> None:
        try:
            connection.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            connection.process.kill()
            connection.process.wait(timeout=10)

    async def close(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        for connection in self.connections:
            for task in connection.tasks:
                task.cancel()
            if connection.process and connection.process.poll() is None:
                connection.process.kill()
                connection.process.wait(timeout=10)

    async def parts(self) -> list[float]:
        """Media seconds recorded per connection (waits for receivers to finish writing)."""
        for connection in self.connections:
            if connection.process:
                await asyncio.to_thread(self._wait, connection)
        return [await asyncio.to_thread(media_seconds, connection.output) for connection in self.connections]

    def connected_seconds(self) -> float:
        """Wall time with a publisher sending: what YouTube's own length follows.

        Counted from the first media: on a busy machine the handshake alone took 1.4 s per connection.
        A throttled connection still drains its buffers after FFmpeg has gone, while the next one is
        already open: that second is one second on air, not two.
        """
        total, reached = 0.0, 0.0
        for item in sorted((item for item in self.connections if item.media_at), key=lambda item: item.media_at):
            closed = item.closed_at or time.monotonic()
            total += max(0.0, closed - max(item.media_at, reached))
            reached = max(reached, closed)
        return total

    def gaps(self) -> list[float]:
        """Seconds between one connection closing and the next one opening."""
        ordered = self.connections
        return [ordered[i + 1].opened_at - ordered[i].closed_at for i in range(len(ordered) - 1)
                if ordered[i].closed_at is not None]
