"""Fetch the Google Drive videos of a playlist while it is being set up, and check each one early.

Pasting links starts the work at once, so a bad link or an unplayable video shows up while the user
is still editing the list, long before any live starts:

1. link check (about a second, no body read): shared publicly, a video file name, its size, and
   enough disk space for everything still to download;
2. download, at most ``FETCH_PARALLEL`` at a time, with bounded automatic retries for network faults;
3. early format check: once the first ``EARLY_PROBE_BYTES`` have arrived, ffprobe reads the stream
   headers of the partial file; a codec/format the copy-only pipeline can never stream stops the
   download right there instead of after the whole file;
4. full check of the finished file with the same inspection the engine runs for any local video.

Only a fully checked file becomes ``ready``; its local path is what the playlist stores. A file that
fails the check is removed (it is our copy; the original stays on Drive). A file that downloaded
and passed stays in the video library even when its row is removed, like any other managed video.
Items live in memory: an engine restart forgets unfinished work and the editor shows it as lost;
the partial files such a restart leaves behind are swept at the next engine start.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .atomic_store import backup_path_for, cleanup_stale_temps, json_document_is, write_json_atomic
from .downloads import (ActiveDownload, DownloadCancelled, DownloadFailure, DriveDownloadManager,
                        MIN_FREE_DISK_BYTES)
from .media import MediaProbeError, create_stream_plan, parse_probe


EmitCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
Inspector = Callable[[Path], Awaitable[dict[str, Any]]]

FETCH_PARALLEL = 2
PREFLIGHT_PARALLEL = 4
VERIFY_PARALLEL = 2
EARLY_PROBE_BYTES = 8 * 1024 * 1024
RETRY_DELAYS_SECONDS = (5.0, 15.0, 30.0)
MAX_ITEMS = 400
MAX_URLS_PER_CALL = 200
MAX_URL_LENGTH = 2048
PROGRESS_INTERVAL_SECONDS = 0.4
FINISHED_RETENTION_SECONDS = 6 * 3600
# Header facts that no later byte can change: rejecting on them early is never a false alarm.
# Frame-rate variability, timestamps and a missing audio track need the whole file and wait for it.
EARLY_REJECT_CODES = {
    "VIDEO_CODEC_UNSUPPORTED", "VIDEO_PIXEL_FORMAT_UNSUPPORTED", "VIDEO_DIMENSIONS_INVALID",
    "VIDEO_RESOLUTION_UNSUPPORTED", "VIDEO_FRAME_RATE_UNSUPPORTED", "VIDEO_INTERLACED_UNSUPPORTED",
    "VIDEO_ROTATION_UNSUPPORTED", "AUDIO_CODEC_UNSUPPORTED", "AUDIO_SAMPLE_RATE_UNSUPPORTED",
    "AUDIO_CHANNELS_UNSUPPORTED",
}
TRANSIENT_CODES = {"DRIVE_TIMEOUT", "DRIVE_NETWORK_ERROR", "DOWNLOAD_INCOMPLETE"}
ACTIVE_STATES = {"checking", "queued", "downloading", "verifying", "retrying"}
# Partial downloads are named "<video>.<download id>.part" (+ ".head" for the early probe copy).
PARTIAL_NAME = re.compile(r"\.[A-Za-z0-9_-]{8,80}\.part(?:\.head)?$")


def sweep_partials(video_dir: Path) -> int:
    """Remove partial downloads an engine crash left behind. Run at startup, before any download.

    Only our own partial names match; a finished video never ends in ".part", so no user video can be
    touched. Returns how many files were removed.
    """
    removed = 0
    try:
        entries = list(video_dir.iterdir()) if video_dir.is_dir() else []
    except OSError:
        return 0
    for path in entries:
        if PARTIAL_NAME.search(path.name) and path.is_file() and not path.is_symlink():
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def format_bytes(value: int) -> str:
    size = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return (f"{size:.0f} {unit}" if unit in {"B", "KB"} else f"{size:.1f} {unit}").replace(".", ",")
        size /= 1024
    return f"{size:.1f} TB"


class DriveLibrary:
    """Which finished video belongs to which Drive file, kept across engine restarts.

    A link that comes back (another live, an edited row, a schedule imported again) uses the file that is
    already in the library. An entry counts only while the file is unchanged: same size, same time. Losing
    the index only means downloading again, so no problem with it ever stops anything.
    """
    LIMIT = 5_000

    def __init__(self, path: Path, video_dir: Path) -> None:
        self.path, self.video_dir = path, video_dir
        self.entries: dict[str, dict[str, Any]] | None = None

    _valid = staticmethod(json_document_is(lambda payload: isinstance(payload, dict) and isinstance(payload.get("files"), dict)))

    def _load(self) -> dict[str, dict[str, Any]]:
        if self.entries is None:
            self.entries = {}
            cleanup_stale_temps(self.path)
            for candidate in (self.path, backup_path_for(self.path)):
                if self._valid(candidate):
                    files = json.loads(candidate.read_text(encoding="utf-8-sig"))["files"]
                    self.entries = {str(key): value for key, value in files.items() if isinstance(value, dict)}
                    break
        return self.entries

    def find(self, file_id: str) -> Path | None:
        entry = self._load().get(file_id)
        if entry is None:
            return None
        name = str(entry.get("name") or "")
        try:
            path = self.video_dir / name
            if name and Path(name).name == name and path.is_file():
                stat = path.stat()
                if stat.st_size > 0 and (stat.st_size, stat.st_mtime_ns) == (entry.get("size"), entry.get("mtimeNs")):
                    return path
        except (OSError, ValueError):
            pass
        self.forget(file_id)
        return None

    def remember(self, file_id: str, path: Path) -> None:
        try:
            if not file_id or path.resolve().parent != self.video_dir.resolve():
                return
            stat = path.stat()
        except OSError:
            return
        entries = self._load()
        entry = {"name": path.name, "size": stat.st_size, "mtimeNs": stat.st_mtime_ns}
        if entries.pop(file_id, None) == entry:
            entries[file_id] = entry
            return
        entries[file_id] = entry
        for oldest in list(entries)[:max(0, len(entries) - self.LIMIT)]:
            del entries[oldest]
        self._save()

    def forget(self, file_id: str) -> None:
        if self._load().pop(file_id, None) is not None:
            self._save()

    def _save(self) -> None:
        try:
            write_json_atomic(self.path, {"version": 1, "files": self.entries}, backup_validator=self._valid)
        except OSError:
            pass  # still remembered until the engine restarts


def drive_file_id(url: str) -> str:
    """The Drive file behind a link, '' when it is not a file link."""
    try:
        return DriveDownloadManager._extract_file_id(DriveDownloadManager.validate_url(url))
    except DownloadFailure:
        return ""


@dataclass(slots=True)
class FetchItem:
    id: str
    url: str
    file_id: str = ""
    status: str = "checking"
    file_name: str = ""
    total_bytes: int | None = None
    downloaded_bytes: int = 0
    path: str = ""
    duration_ms: int = 0
    media: dict[str, Any] = field(default_factory=dict)
    label: str = ""
    message: str = ""
    code: str = ""
    attempts: int = 0
    retry_at: float = 0.0
    early_checked: bool = False
    cancelled: bool = False
    finished_at: float = 0.0
    active: ActiveDownload | None = None
    task: asyncio.Task[None] | None = None

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "fileName": self.file_name,
            "downloadedBytes": self.downloaded_bytes,
            "totalBytes": self.total_bytes,
            "path": self.path if self.status == "ready" else "",
            "durationMs": self.duration_ms,
            "label": self.label,
            "media": self.media,
            "message": self.message,
            "code": self.code,
            "retryIn": max(0, round(self.retry_at - time.monotonic())) if self.status == "retrying" else 0,
        }


def _copy_head(partial: Path, head: Path, size: int) -> None:
    with partial.open("rb") as source, head.open("wb") as target:
        target.write(source.read(size))


async def early_format_problem(ffprobe: Path, partial: Path) -> MediaProbeError | None:
    """Stream headers of a partial download; a definite copy-only blocker, else None (inconclusive).

    ffprobe reads a copy of the first bytes, never the growing file: on Windows a file another
    process holds open cannot be renamed, and the download publishes by renaming.
    """
    if not ffprobe.is_file() or not partial.is_file():
        return None
    head = partial.with_name(partial.name + ".head")
    try:
        await asyncio.to_thread(_copy_head, partial, head, EARLY_PROBE_BYTES)
        return await _probe_head(ffprobe, head)
    except OSError:
        return None
    finally:
        head.unlink(missing_ok=True)


async def _probe_head(ffprobe: Path, partial: Path) -> MediaProbeError | None:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        process = await asyncio.create_subprocess_exec(
            str(ffprobe), "-v", "error", "-show_streams", "-show_format",
            "-show_entries",
            "stream=index,codec_type,codec_name,width,height,pix_fmt,field_order,avg_frame_rate,r_frame_rate,"
            "sample_rate,channels:stream_tags=rotate:stream_side_data=rotation:format=duration,bit_rate",
            "-of", "json", str(partial),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=flags)
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=20)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        return None
    if process.returncode != 0:
        return None  # headers not there yet (e.g. MP4 index at the end): wait for the whole file
    try:
        media = parse_probe(json.loads(stdout.decode("utf-8")))
        create_stream_plan(media)
    except MediaProbeError as exc:
        return exc if exc.code in EARLY_REJECT_CODES else None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        return None
    return None


class DriveFetchQueue:
    def __init__(self, video_dir: Path, ffprobe: Path, emit: EmitCallback, inspect: Inspector,
                 library: DriveLibrary | None = None) -> None:
        self.library = library or DriveLibrary(video_dir.with_name("drive-library.json"), video_dir)
        self.file_locks: dict[str, asyncio.Lock] = {}  # two links to one file: the second waits and reuses it
        self.video_dir = video_dir
        self.ffprobe = ffprobe
        self.emit = emit
        self.inspect = inspect
        self.items: dict[str, FetchItem] = {}
        self.ready_files: dict[str, tuple[str, int, dict[str, Any]]] = {}
        self.preflight_slots = asyncio.Semaphore(PREFLIGHT_PARALLEL)
        self.fetch_slots = asyncio.Semaphore(FETCH_PARALLEL)
        self.verify_slots = asyncio.Semaphore(VERIFY_PARALLEL)
        self.dirty = asyncio.Event()
        self.notifier: asyncio.Task[None] | None = None
        self.closing = False

    # ------------------------------------------------------------------ commands
    async def add(self, urls: Any) -> list[dict[str, Any]]:
        if not isinstance(urls, list) or not urls or len(urls) > MAX_URLS_PER_CALL:
            raise DownloadFailure("PARAMETER_INVALID", f"Cần từ 1 đến {MAX_URLS_PER_CALL} link Google Drive.")
        self._prune()
        if len(self.items) + len(urls) > MAX_ITEMS:
            raise DownloadFailure("DRIVE_FETCH_LIMIT", "Có quá nhiều video đang chờ tải; hãy chờ bớt rồi thêm tiếp.")
        created: list[FetchItem] = []
        for raw in urls:
            url = str(raw if isinstance(raw, str) else "").strip()[:MAX_URL_LENGTH]
            item = FetchItem(id=uuid.uuid4().hex, url=url)
            self.items[item.id] = item
            created.append(item)
            try:
                item.file_id = DriveDownloadManager._extract_file_id(DriveDownloadManager.validate_url(url))
            except DownloadFailure as exc:
                self._fail(item, exc.code, str(exc))
                continue
            cached = self._cached(item.file_id)
            if cached is not None:
                path, size, result = cached
                item.file_name, item.total_bytes, item.downloaded_bytes = Path(path).name, size, size
                self._ready(item, path, result)
                continue
            item.task = asyncio.create_task(self._run(item), name=f"drive-fetch-{item.id}")
        self._ensure_notifier()
        self._changed()
        return [item.view() for item in created]

    async def cancel(self, ids: Any) -> None:
        if not isinstance(ids, list) or len(ids) > MAX_ITEMS:
            raise DownloadFailure("PARAMETER_INVALID", "Danh sách tác vụ tải không hợp lệ.")
        for raw in ids:
            item = self.items.pop(str(raw), None)
            if item is None:
                continue
            item.cancelled = True
            self._stop_transfer(item, cancel_task=True)
        self._changed()

    def snapshot(self, ids: Any = None) -> list[dict[str, Any]]:
        wanted = {str(value) for value in ids} if isinstance(ids, list) else None
        return [item.view() for item in self.items.values() if wanted is None or item.id in wanted]

    async def close(self) -> None:
        self.closing = True
        tasks = []
        for item in list(self.items.values()):
            item.cancelled = True
            self._stop_transfer(item, cancel_task=True)
            if item.task and not item.task.done():
                tasks.append(item.task)
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=10)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.notifier:
            self.notifier.cancel()
            await asyncio.gather(self.notifier, return_exceptions=True)

    # ------------------------------------------------------------------ pipeline
    async def _run(self, item: FetchItem) -> None:
        await self._pipeline(item)
        if item.cancelled or self.closing or item.status not in {"ready", "error"}:
            return
        name = item.file_name or "Google Drive"
        # INFO on purpose: the editor shows the problem live; it is not an operator alert for Telegram.
        message = (f"Đã tải và kiểm tra xong {name} ({format_bytes(item.downloaded_bytes)})"
                   if item.status == "ready" else f"Video Drive cho danh sách phát không dùng được: {name} — {item.message}")
        try:
            await self.emit("log", {"timestamp": time.strftime("%H:%M:%S"), "level": "INFO", "category": "downloads",
                                    "message": message})
        except Exception:
            pass

    async def _pipeline(self, item: FetchItem) -> None:
        downloader = DriveDownloadManager(self.video_dir, self.emit)
        try:
            while not item.cancelled:
                try:
                    await self._attempt(item, downloader)
                    return
                except DownloadFailure as exc:
                    if item.cancelled:
                        return
                    if not self._transient(exc) or item.attempts >= len(RETRY_DELAYS_SECONDS):
                        self._fail(item, exc.code, str(exc))
                        return
                    delay = RETRY_DELAYS_SECONDS[item.attempts]
                    item.attempts += 1
                    item.status, item.code, item.message = "retrying", exc.code, str(exc)
                    item.retry_at = time.monotonic() + delay
                    item.downloaded_bytes = 0
                    self._changed()
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            item.cancelled = True
            raise
        except Exception:  # isolate: one bad item never stops the others or the engine
            self._fail(item, "DRIVE_FETCH_FAILED", "Lỗi nội bộ khi tải video; hãy bấm Thử lại.")
        finally:
            self._stop_transfer(item)

    async def _attempt(self, item: FetchItem, downloader: DriveDownloadManager) -> None:
        item.status, item.code, item.message = "checking", "", ""
        self._changed()
        async with self.file_locks.setdefault(item.file_id, asyncio.Lock()):
            if item.cancelled or await self._reuse(item, self.library.find(item.file_id)):
                return
            await self._fetch(item, downloader)

    async def _reuse(self, item: FetchItem, path: Path | None) -> bool:
        """Use a file that is already in the library, once it passes the same check as a new download."""
        if path is None:
            return False
        item.file_name, item.status = path.name, "verifying"
        self._changed()
        try:
            size = path.stat().st_size
            async with self.verify_slots:
                result = await self.inspect(path)
        except Exception:
            self.library.forget(item.file_id)  # damaged or not this video: download it, leave the file alone
            item.file_name, item.status = "", "checking"
            return False
        if not item.cancelled:
            item.total_bytes = item.downloaded_bytes = size
            self.library.remember(item.file_id, path)
            self.ready_files[item.file_id] = (str(path), size, result)
            self._ready(item, str(path), result)
        return True

    def _same_name_and_size(self, name: str, total: int | None) -> Path | None:
        """A file downloaded before the library remembered links: Drive reports exactly its name and size."""
        path = self.video_dir / name
        try:
            return path if total and path.is_file() and path.stat().st_size == total else None
        except OSError:
            return None

    async def _fetch(self, item: FetchItem, downloader: DriveDownloadManager) -> None:
        async with self.preflight_slots:
            name, total = await asyncio.to_thread(downloader.preflight, item.url)
        if item.cancelled:
            return
        item.file_name, item.total_bytes = name, total
        if await self._reuse(item, self._same_name_and_size(name, total)):
            return
        item.file_name, item.total_bytes = name, total
        self._check_space(item)
        item.status = "queued"
        self._changed()
        async with self.fetch_slots:
            if item.cancelled:
                return
            self._check_space(item)  # other items may have started since the link check
            destination = await self._download(item, downloader)
        if item.cancelled or destination is None:
            return
        item.status, item.path = "verifying", ""
        self._changed()
        async with self.verify_slots:
            try:
                result = await self.inspect(destination)
            except Exception as exc:  # BusinessError / MediaProbeError carry a user-facing message
                destination.unlink(missing_ok=True)
                self._fail(item, str(getattr(exc, "code", "VIDEO_CHECK_FAILED")),
                           f"Video tải về không phát được: {exc}")
                return
        if item.cancelled:
            return
        size = destination.stat().st_size
        self.library.remember(item.file_id, destination)
        self.ready_files[item.file_id] = (str(destination), size, result)
        self._ready(item, str(destination), result)

    async def _download(self, item: FetchItem, downloader: DriveDownloadManager) -> Path | None:
        active = ActiveDownload(id=item.id)
        item.active = active
        item.downloaded_bytes = 0
        item.status = "downloading"
        self._changed()
        worker = asyncio.create_task(asyncio.to_thread(downloader._download_direct, active, item.url))
        early: asyncio.Task[MediaProbeError | None] | None = None
        rejected: MediaProbeError | None = None
        try:
            while not worker.done():
                await asyncio.wait({worker}, timeout=PROGRESS_INTERVAL_SECONDS)
                if active.downloaded_bytes != item.downloaded_bytes:
                    item.downloaded_bytes = active.downloaded_bytes
                    item.total_bytes = active.total_bytes or item.total_bytes
                    self._changed()
                if (not item.early_checked and active.partial_path is not None
                        and active.downloaded_bytes >= EARLY_PROBE_BYTES):
                    item.early_checked = True
                    early = asyncio.create_task(early_format_problem(self.ffprobe, active.partial_path))
                if early is not None and early.done() and rejected is None:
                    rejected = early.result()
                    if rejected is not None:
                        active.cancel_event.set()
                        if active.session:
                            active.session.close()
            try:
                destination = await worker
            except DownloadCancelled:
                destination = None
            except DownloadFailure:
                DriveDownloadManager._cleanup_partial(active.partial_path)
                raise
            except Exception as exc:
                DriveDownloadManager._cleanup_partial(active.partial_path)
                raise DownloadFailure("DRIVE_NETWORK_ERROR", "Không thể tải video do lỗi kết nối mạng.") from exc
            if early is not None and rejected is None and destination is None:
                rejected = await early
            if rejected is not None:
                DriveDownloadManager._cleanup_partial(active.partial_path)
                if destination is not None:
                    destination.unlink(missing_ok=True)
                raise DownloadFailure(rejected.code, f"Phát hiện sớm khi đang tải: {rejected}")
            if destination is None or item.cancelled:
                DriveDownloadManager._cleanup_partial(active.partial_path)
                return None
            if destination.stat().st_size <= 0:
                destination.unlink(missing_ok=True)
                raise DownloadFailure("DOWNLOAD_EMPTY", "Google Drive không trả về file video hợp lệ.")
            item.downloaded_bytes = destination.stat().st_size
            item.file_name = destination.name
            return destination
        finally:
            if early is not None and not early.done():
                early.cancel()
                await asyncio.gather(early, return_exceptions=True)
            item.active = None

    # ------------------------------------------------------------------ helpers
    def _check_space(self, item: FetchItem) -> None:
        if item.total_bytes is None:
            return
        reserved = sum(max(0, (other.total_bytes or 0) - other.downloaded_bytes)
                       for other in self.items.values()
                       if other is not item and other.status in {"queued", "downloading"} and other.total_bytes)
        probe = self.video_dir
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        room = free - MIN_FREE_DISK_BYTES - reserved
        if item.total_bytes > room:
            raise DownloadFailure(
                "DISK_SPACE_LOW",
                f"Ổ đĩa không đủ chỗ: video cần {format_bytes(item.total_bytes)}, còn trống an toàn "
                f"{format_bytes(max(0, room))} (luôn chừa {MIN_FREE_DISK_BYTES // 1024 ** 3} GB cho hệ thống).")

    @staticmethod
    def _transient(exc: DownloadFailure) -> bool:
        if exc.code in TRANSIENT_CODES:
            return True
        return exc.code == "DRIVE_HTTP_ERROR" and bool(re.search(r"HTTP (429|5\d\d)", str(exc)))

    def _cached(self, file_id: str) -> tuple[str, int, dict[str, Any]] | None:
        cached = self.ready_files.get(file_id)
        if cached is None:
            return None
        path, size, _result = cached
        try:
            if Path(path).stat().st_size == size:
                return cached
        except OSError:
            pass
        self.ready_files.pop(file_id, None)
        return None

    def _ready(self, item: FetchItem, path: str, result: dict[str, Any]) -> None:
        item.status, item.path, item.code, item.message = "ready", path, "", ""
        item.duration_ms = int(result.get("durationMs") or 0)
        item.media = dict(result.get("media") or {})
        item.label = str(result.get("label") or "")
        item.finished_at = time.monotonic()
        self._changed()

    def _fail(self, item: FetchItem, code: str, message: str) -> None:
        item.status, item.code, item.message = "error", code, message
        item.finished_at = time.monotonic()
        self._changed()

    @staticmethod
    def _stop_transfer(item: FetchItem, *, cancel_task: bool = False) -> None:
        active = item.active
        if active is not None:
            active.cancelled = True
            active.cancel_event.set()
            if active.session:
                active.session.close()
        # A thread cannot be interrupted, but a pending retry wait can.
        if cancel_task and item.task and not item.task.done() and item.status == "retrying":
            item.task.cancel()

    def _prune(self) -> None:
        now = time.monotonic()
        for item_id, item in list(self.items.items()):
            if item.status not in ACTIVE_STATES and item.finished_at and now - item.finished_at > FINISHED_RETENTION_SECONDS:
                self.items.pop(item_id, None)

    def _changed(self) -> None:
        self.dirty.set()

    def _ensure_notifier(self) -> None:
        if self.notifier is None or self.notifier.done():
            self.notifier = asyncio.create_task(self._notify(), name="drive-fetch-notifier")

    async def _notify(self) -> None:
        while not self.closing:
            await self.dirty.wait()
            self.dirty.clear()
            try:
                await self.emit("drive-fetch-state", {"items": self.snapshot()})
            except Exception:
                pass  # display-only; the next change sends a full snapshot again
            await asyncio.sleep(PROGRESS_INTERVAL_SECONDS)
            if any(item.status == "retrying" for item in self.items.values()):
                self.dirty.set()  # its countdown moves
