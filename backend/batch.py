"""Batch scheduling: a durable draft table, continuous row checks and background scheduling.

The desktop edits rows; this module owns them. Stream keys are sealed like in streams.json and are
never returned (only "saved" and the last four characters). Checking never creates anything. Only
`batch-schedule`, an explicit operator action, adds configurations and arms them, row by row in the
background: it goes on without the desktop, and a row leaves the draft only once its live is stored
and armed. The row id is the configuration id, so repeating a request can never create a live twice.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import secret_box
from .atomic_store import backup_path_for, cleanup_stale_temps, write_json_atomic
from .downloads import DownloadFailure, MIN_FREE_DISK_BYTES
from .manager import ACTIVE_STATUSES, BusinessError, StreamManager
from .media import MediaProbeError, create_stream_plan, media_summary, probe_media
from .models import MAX_PLAYLIST_ITEMS, StreamConfig, ValidationError, duration_seconds, format_start_at, validate_config
from .resource_guard import MIB, system_memory

EmitCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
MAX_ROWS = 100
MAX_VIDEOS = 2_000  # whole table; keeps every message far below the protocol limit
MAX_TEXT = 2_048
PROBE_PARALLEL = 3
DOWNLOAD_POLL_SECONDS = 0.7
# Real network use per source bit (RTMPS in small records), measured on the operator's VPS 2026-12-24.
WIRE_OVERHEAD = 1.37
LIVE_MEMORY_BYTES = 384 * MIB
UID_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,64}")
MODES = {"repeat_duration", "repeat_forever", "once"}
BLOCKING = {"error", "todo", "busy"}


def is_link(value: str) -> bool:
    return value.lower().startswith(("http://", "https://"))


class BatchDraftStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        cleanup_stale_temps(self.path)
        for candidate in (self.path, backup_path_for(self.path)):
            try:
                document = json.loads(candidate.read_text(encoding="utf-8-sig"))
                rows = []
                for item in document["rows"]:
                    row = {name: value for name, value in item.items() if name != "streamKeyProtected"}
                    row["key"] = str(row.get("key") or "")
                    if sealed := item.get("streamKeyProtected"):
                        try:
                            row["key"] = secret_box.open_stream_key(str(sealed))
                        except secret_box.SecretBoxError:
                            row["key"] = ""  # copied from another machine: the row asks for its key again
                    rows.append(normalize_row(row))
                return rows, normalize_defaults(document.get("defaults"))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, BusinessError):
                continue
        return [], normalize_defaults(None)

    @staticmethod
    def _valid(path: Path) -> bool:
        try:
            return isinstance(json.loads(path.read_text(encoding="utf-8-sig"))["rows"], list)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def save(self, rows: list[dict[str, Any]], defaults: dict[str, Any]) -> None:
        sealed = []
        for row in rows:
            item = {name: value for name, value in row.items() if name != "key"}
            if row["key"]:
                if secret_box.available():
                    item["streamKeyProtected"] = secret_box.seal_stream_key(row["key"])
                else:
                    item["key"] = row["key"]  # non-Windows development only
            sealed.append(item)
        write_json_atomic(self.path, {"version": 1, "defaults": defaults, "rows": sealed}, backup_validator=self._valid)


def normalize_defaults(value: Any) -> dict[str, Any]:
    value = value if isinstance(value, dict) else {}
    recovery = value.get("recoveryTimeoutSeconds")
    return {"backupIngest": value.get("backupIngest") is not False,
            "recoveryTimeoutSeconds": recovery if type(recovery) is int and 60 <= recovery <= 86_400 else 1_800}


def normalize_row(item: Any) -> dict[str, Any]:
    """Shape only: what the operator has not finished typing yet is kept and reported, never refused."""
    if not isinstance(item, dict) or UID_PATTERN.fullmatch(str(item.get("uid") or "")) is None:
        raise BusinessError("PARAMETER_INVALID", "Dòng trong bảng không hợp lệ.")
    text = lambda name, limit: str(item.get(name) or "").strip()[:limit]
    videos = [str(video).strip()[:MAX_TEXT] for video in (item.get("videos") or []) if str(video).strip()]
    mode, order = text("mode", 32), text("order", 16)
    return {"uid": str(item["uid"]), "name": text("name", 200), "key": text("key", 256), "videos": videos[:MAX_PLAYLIST_ITEMS],
            "mode": mode if mode in MODES else "repeat_duration", "order": order if order == "shuffle" else "sequential",
            "duration": text("duration", 20), "startAt": text("startAt", 32)}


class BatchScheduler:
    def __init__(self, path: Path, manager: StreamManager, drive_fetch: Any, emit: EmitCallback) -> None:
        self.store = BatchDraftStore(path)
        self.manager, self.drive_fetch, self.emit = manager, drive_fetch, emit
        self.rows: list[dict[str, Any]] = []
        self.defaults = normalize_defaults(None)
        self.revision = 0  # of the rows the desktop last sent
        self.phase = "idle"
        self.status: dict[str, dict[str, Any]] = {}
        self.summary: dict[str, Any] = {}
        self.progress = (0, 0)
        self.report: dict[str, Any] | None = None
        self.finished: list[str] = []  # row ids that became lives; a late desktop save must not bring them back
        self.replaced: dict[str, dict[str, str]] = {}  # row id -> link -> downloaded file
        self.fetches: dict[str, str] = {}  # link -> download id
        self.media: dict[str, tuple[tuple[int, int], Any, MediaProbeError | None]] = {}
        self.probe_slots = asyncio.Semaphore(PROBE_PARALLEL)
        self.wakeup = asyncio.Event()
        self.worker: asyncio.Task[None] | None = None
        self.runner: asyncio.Task[None] | None = None
        self.known_keys: dict[str, str] = {}  # this run only: undoing a deleted row gets its key back
        self.closing = False

    async def initialize(self) -> None:
        self.rows, self.defaults = self.store.load()
        self._drop_finished()
        self.worker = asyncio.create_task(self._watch(), name="batch-check")
        if self.rows:
            self.wakeup.set()

    async def close(self) -> None:
        self.closing = True
        tasks = [task for task in (self.runner, self.worker) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def video_paths(self) -> list[str]:
        """Files the draft refers to; the library must not delete them."""
        return [video for row in self.rows for video in row["videos"] if not is_link(video)]

    # ------------------------------------------------------------------ commands
    def view(self) -> dict[str, Any]:
        rows = []
        for row in self.rows:
            item = {name: value for name, value in row.items() if name != "key"}
            item.update(self._key_view(row))
            rows.append(item)
        return {"rows": rows, "defaults": dict(self.defaults), "state": self.state()}

    @staticmethod
    def _key_view(row: dict[str, Any]) -> dict[str, Any]:
        key = row["key"]
        return {"keySaved": bool(key), "keyHint": key[-4:] if len(key) >= 12 else ""}

    def state(self) -> dict[str, Any]:
        return {"revision": self.revision, "phase": self.phase, "rows": self.status, "summary": self.summary,
                "done": self.progress[0], "total": self.progress[1], "report": self.report,
                "finished": self.finished[-500:], "replaced": self.replaced, "fetches": dict(self.fetches)}

    def save(self, params: dict[str, Any]) -> dict[str, Any]:
        """Replace the draft. A blank key keeps the stored one; `keyFrom` copies another row's key."""
        if self.phase == "scheduling":
            raise BusinessError("BATCH_BUSY", "Đang lên lịch các live; hãy chờ xong rồi sửa tiếp.")
        items = params.get("rows")
        if not isinstance(items, list) or len(items) > MAX_ROWS:
            raise BusinessError("BATCH_TOO_LONG", f"Bảng tối đa {MAX_ROWS} live mỗi lần.")
        self.known_keys.update({row["uid"]: row["key"] for row in self.rows if row["key"]})
        keys = self.known_keys
        rows, seen = [], set(self.finished)
        for item in items:
            row = normalize_row(item)
            if row["uid"] in seen:
                continue
            seen.add(row["uid"])
            if not row["key"] and item.get("keyCleared") is not True:
                row["key"] = keys.get(row["uid"]) or keys.get(str(item.get("keyFrom") or "")) or ""
            swaps = self.replaced.get(row["uid"], {})
            row["videos"] = [swaps.get(video, video) for video in row["videos"]]
            rows.append(row)
        if sum(len(row["videos"]) for row in rows) > MAX_VIDEOS:
            raise BusinessError("BATCH_TOO_LONG", f"Cả bảng tối đa {MAX_VIDEOS} video.")
        defaults = normalize_defaults(params.get("defaults"))
        try:
            self.store.save(rows, defaults)
        except OSError as exc:
            raise BusinessError("BATCH_SAVE_FAILED", "Chưa lưu được bảng nháp xuống ổ đĩa; hãy kiểm tra dung lượng.") from exc
        self.rows, self.defaults = rows, defaults
        self.revision = params["revision"] if type(params.get("revision")) is int else self.revision + 1
        self.replaced = {uid: swaps for uid, swaps in self.replaced.items() if uid in seen}
        if params.get("retry") is True:
            self._forget_failures()
        self.wakeup.set()
        return {"revision": self.revision, "keys": {row["uid"]: self._key_view(row) for row in rows}}

    def schedule(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.phase == "scheduling":
            raise BusinessError("BATCH_BUSY", "Các live đang được lên lịch.")
        wanted = params.get("uids")
        known = {row["uid"] for row in self.rows}
        uids = [str(uid) for uid in wanted if str(uid) in known] if isinstance(wanted, list) else []
        if not uids:
            raise BusinessError("BATCH_EMPTY", "Không có dòng nào để lên lịch.")
        self.phase, self.progress, self.report = "scheduling", (0, len(uids)), None
        self.runner = asyncio.create_task(self._schedule(list(dict.fromkeys(uids))), name="batch-schedule")
        return {"accepted": len(uids)}

    # ------------------------------------------------------------------ checking
    async def _publish(self) -> None:
        try:
            await self.emit("batch-state", self.state())
        except Exception:
            pass  # display only; the next change sends everything again

    async def _watch(self) -> None:
        while not self.closing:
            waiting = any(is_link(video) for row in self.rows for video in row["videos"])
            try:
                await asyncio.wait_for(self.wakeup.wait(), DOWNLOAD_POLL_SECONDS if waiting else None)
            except asyncio.TimeoutError:
                pass
            self.wakeup.clear()
            if self.phase == "scheduling":
                await asyncio.sleep(0.2)
                self.wakeup.set()
                continue
            try:
                await self._refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.phase = "idle"
                await self._log(f"Bảng hàng loạt: lỗi khi kiểm tra ({type(exc).__name__}); sẽ kiểm tra lại khi bảng thay đổi.", "ERROR")

    async def _refresh(self) -> None:
        self._drop_finished()
        links_changed = await self._follow_links()
        before = (self.status, self.summary)
        revision, rows = self.revision, [dict(row) for row in self.rows]
        missing = {video for row in rows for video in row["videos"] if not is_link(video)} - self.media.keys()
        if missing:
            self.phase = "checking"
            await self._publish()
        status, summary = await self.evaluate(rows)
        if revision != self.revision or self.phase == "scheduling":
            self.wakeup.set()  # edited meanwhile: these results describe an older table
            return
        self.status, self.summary, self.phase = status, summary, "idle"
        if links_changed or before != (status, summary) or missing or not self.rows:
            await self._publish()
        elif not any(is_link(video) for row in rows for video in row["videos"]):
            await self._publish()

    async def _follow_links(self) -> bool:
        """Start downloads for links in the table and put finished files in their place (durably)."""
        links = list(dict.fromkeys(video for row in self.rows for video in row["videos"] if is_link(video)))
        for link in [link for link in self.fetches if link not in links]:
            await self.drive_fetch.cancel([self.fetches.pop(link)])
        items = {item["id"]: item for item in self.drive_fetch.snapshot()}
        for link in links:
            if self.fetches.get(link) not in items:
                # Adopt a download the video window already started for the same link.
                running = next((item.id for item in self.drive_fetch.items.values()
                                if item.url == link and item.status != "error" and not item.cancelled), None)
                try:
                    self.fetches[link] = running or (await self.drive_fetch.add([link]))[0]["id"]
                except DownloadFailure:
                    self.fetches.pop(link, None)  # queue full: tried again on the next pass
        ready = {link: item["path"] for item in self.drive_fetch.snapshot()
                 for link in links if self.fetches.get(link) == item["id"] and item["status"] == "ready"}
        if not ready:
            return False
        rows = [{**row, "videos": [ready.get(video, video) for video in row["videos"]]} for row in self.rows]
        try:
            self.store.save(rows, self.defaults)
        except OSError:
            return False  # still a link on disk; retried on the next pass
        for row in self.rows:
            swaps = {video: ready[video] for video in row["videos"] if video in ready}
            if swaps:
                self.replaced.setdefault(row["uid"], {}).update(swaps)
        self.rows = rows
        for link in ready:
            self.fetches.pop(link, None)
        return True

    def _forget_failures(self) -> None:
        self.media = {path: entry for path, entry in self.media.items() if entry[2] is None}
        failed = {item["id"] for item in self.drive_fetch.snapshot() if item["status"] == "error"}
        self.fetches = {link: fetch for link, fetch in self.fetches.items() if fetch not in failed}

    async def _inspect(self, path: str) -> tuple[Any, MediaProbeError | None]:
        try:
            stat = await asyncio.to_thread(Path(path).stat)
            signature = (stat.st_size, stat.st_mtime_ns)
        except (OSError, ValueError):
            self.media.pop(path, None)
            return None, MediaProbeError("VIDEO_NOT_FOUND", "không tìm thấy file")
        cached = self.media.get(path)
        if cached and cached[0] == signature:
            return cached[1], cached[2]
        async with self.probe_slots:
            media, problem = None, None
            try:
                suffix = "ffprobe.exe" if self.manager.ffmpeg_path.suffix.lower() == ".exe" else "ffprobe"
                media = await probe_media(self.manager.ffmpeg_path.with_name(suffix), Path(path))
                create_stream_plan(media)
            except MediaProbeError as exc:
                problem = exc
        if problem is None or problem.code not in {"MEDIA_PROBE_TIMEOUT", "FFPROBE_START_FAILED"}:
            self.media[path] = (signature, media, problem)
        return media, problem

    def config(self, row: dict[str, Any], now: datetime) -> StreamConfig:
        videos = row["videos"]
        return StreamConfig(
            name=row["name"], video=videos[0] if videos else "", stream_key=row["key"], schedule=bool(row["startAt"]),
            start_at=row["startAt"] or format_start_at(now), duration=row["duration"] if row["mode"] == "repeat_duration" else "00:00:00.000",
            run247=row["mode"] == "repeat_forever", mode="Copy", bitrate="20M", uid=row["uid"], playback_mode=row["mode"],
            recovery_timeout_seconds=self.defaults["recoveryTimeoutSeconds"], backup_ingest=self.defaults["backupIngest"],
            playlist=list(videos) if len(videos) > 1 else [], playlist_order=row["order"])

    async def evaluate(self, rows: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """Judge every row and the machine's busiest moment. Reads only."""
        now = datetime.now()
        paths = list(dict.fromkeys(video for row in rows for video in row["videos"] if not is_link(video)))
        inspected = dict(zip(paths, await asyncio.gather(*(self._inspect(path) for path in paths))))
        downloads = {link: item for item in self.drive_fetch.snapshot()
                     for link, fetch in self.fetches.items() if fetch == item["id"]}
        status: dict[str, dict[str, Any]] = {}
        windows: dict[str, tuple[datetime, datetime | None]] = {}
        load: dict[str, float] = {}
        for row in rows:
            entry = status[row["uid"]] = self._judge(row, inspected, downloads, now)
            if entry["level"] in BLOCKING:
                continue
            load[row["uid"]] = entry["kbps"] * WIRE_OVERHEAD / 1_000
            if row["startAt"]:
                start = datetime.strptime(row["startAt"], "%d-%m-%Y %H:%M:%S")
                windows[row["uid"]] = (start, start + timedelta(milliseconds=entry["durationMs"]) if entry["durationMs"] else None)
        self._judge_keys(rows, status, windows)
        others = await self._other_lives({row["uid"] for row in rows}, now)
        return status, self._forecast(rows, status, windows, load, others, now)

    async def _other_lives(self, mine: set[str], now: datetime) -> list[tuple[datetime, datetime | None, float, bool]]:
        """Active lives outside the table: (start, end, Mbps on the wire, False)."""
        found = []
        for stream in list(self.manager.streams.values()):
            window = self.manager.live_window(stream)
            if window is None or stream.config.uid in mine:
                continue
            media = [stream.prepared_media] if stream.prepared_media else [
                # A schedule restored after an engine restart has not been measured yet.
                item for item, _problem in await asyncio.gather(*(self._inspect(video) for video in dict.fromkeys(stream.config.videos)))]
            kbps = max((int(getattr(item, "source_bitrate_kbps", 0) or 0) for item in media), default=0)
            found.append((max(now, window[0]), window[1], (kbps + 128) * WIRE_OVERHEAD / 1_000 if kbps else 0.0, False))
        return found

    def _judge(self, row: dict[str, Any], inspected: dict[str, Any], downloads: dict[str, Any], now: datetime) -> dict[str, Any]:
        todo, errors, warnings, busy, sizes, total, kbps = [], [], [], [], set(), 0.0, 0
        known = True
        for number, video in enumerate(row["videos"], start=1):
            where = f"Video {number}" if len(row["videos"]) > 1 else "Video"
            if is_link(video):
                known = False
                item = downloads.get(video) or {"status": "queued"}
                if item["status"] == "error":
                    errors.append(f"{where}: {item.get('message') or 'không tải được từ Google Drive'}")
                else:
                    busy.append(item)
                continue
            media, problem = inspected[video]
            if problem is not None:
                known = False
                errors.append(f"{where} ({Path(video).name}): {problem}")
                continue
            details = media_summary(media)
            total += media.duration_seconds
            kbps = max(kbps, int(details["bitrateKbps"]) + 128)
            sizes.add((details["videoCodec"], details["width"], details["height"], details["frameRate"]))
        if not row["name"]:
            todo.append("tên live")
        if not row["key"]:
            todo.append("khóa luồng")
        if not row["videos"]:
            todo.append("video")
        length = duration_seconds(row["duration"])
        if row["mode"] == "repeat_duration":
            if not row["duration"]:
                todo.append("thời lượng")
            elif length is None:
                errors.append("Thời lượng phải theo HH:MM:SS và lớn hơn 0.")
        elif row["mode"] == "once":
            length = total if known and total > 0 else None
        else:
            length = None
        if not todo and not errors:
            try:
                validate_config(self.config(row, now), check_schedule_time=True, now=now, require_video=False)
            except ValidationError as exc:
                errors.append(str(exc))
        if len(sizes) > 1:
            warnings.append("Danh sách trộn video khác loại (4K/1080p hoặc H.264/H.265); YouTube có thể hiện thiếu thời lượng.")
        entry = {"level": "ok", "text": "Sẵn sàng", "messages": [], "durationMs": round(length * 1_000) if length else 0,
                 "videoMs": round(total * 1_000) if known else 0, "kbps": kbps, "progress": None}
        if errors:
            entry.update(level="error", text="Có lỗi", messages=errors + ([f"Còn thiếu: {', '.join(todo)}."] if todo else []))
        elif busy:
            done = sum(int(item.get("downloadedBytes") or 0) for item in busy)
            size = sum(int(item.get("totalBytes") or 0) for item in busy)
            percent = min(99, int(done * 100 / size)) if size else 0
            entry.update(level="busy", text=f"Đang tải {percent}%", progress=percent,
                         messages=[f"Đang tải {len(busy)} video từ Google Drive."] + ([f"Còn thiếu: {', '.join(todo)}."] if todo else []))
        elif todo:
            entry.update(level="todo", text="Chưa đủ", messages=[f"Còn thiếu: {', '.join(todo)}."])
        elif warnings:
            entry.update(level="warn", text="Cảnh báo", messages=warnings)
        return entry

    def _judge_keys(self, rows, status, windows) -> None:
        """One YouTube key carries one live at a time: a second one would cut the first off."""
        used = [(f"live “{name}” đã có trong app", key, uid, window) for uid, name, key, window in self.manager.key_windows()]
        for index, row in enumerate(rows, start=1):
            entry = status[row["uid"]]
            if entry["level"] in BLOCKING:
                continue
            window = windows.get(row["uid"])
            clash = shared = None
            for where, key, uid, other in used:
                if uid == row["uid"] or key != row["key"]:
                    continue
                if window and other and _overlap(window, other):
                    clash = (where, other)
                    break
                if not (window and other):
                    shared = where
            if clash:
                until = f"đến {clash[1][1]:%H:%M %d/%m}" if clash[1][1] else "không giới hạn (24/7)"
                entry.update(level="error", text="Trùng khóa",
                             messages=[f"Khóa luồng này đang dùng cho {clash[0]} {until}. Đổi khóa hoặc dời giờ bắt đầu."])
                windows.pop(row["uid"], None)
                continue
            if shared:
                entry["messages"] = [*entry["messages"], f"Cùng khóa luồng với {shared}; đừng phát hai live này cùng lúc."]
                entry.update(level="warn", text="Cảnh báo")
            used.append((f"dòng {index}", row["key"], row["uid"], window))

    def _forecast(self, rows, status, windows, load, others, now) -> dict[str, Any]:
        usable = [row["uid"] for row in rows if status[row["uid"]]["level"] not in BLOCKING]
        spans = [(max(now, windows[uid][0]), windows[uid][1], load[uid], True) for uid in usable if uid in windows]
        spans += others
        peak = (0.0, 0, 0, None)
        for moment in {span[0] for span in spans}:
            running = [span for span in spans if span[0] <= moment and (span[1] is None or span[1] > moment)]
            found = (sum(span[2] for span in running), len(running), sum(span[3] for span in running), moment)
            if found[:2] > peak[:2]:
                peak = found
        warnings = []
        capacity = self.manager.settings.upload_mbps if self.manager.settings else None
        if capacity and peak[0] > capacity:
            warnings.append(f"Cao điểm cần khoảng {peak[0]:.0f} Mbps, vượt {capacity:g} Mbps upload đã khai báo.")
        try:
            memory = system_memory()
            if peak[2] * LIVE_MEMORY_BYTES > memory.available_bytes - memory.reserve_bytes:
                warnings.append(f"RAM có thể không đủ cho {peak[1]} live cùng lúc.")
        except OSError:
            pass
        try:
            folder = self.store.path.parent
            if shutil.disk_usage(folder).free <= MIN_FREE_DISK_BYTES:
                warnings.append(f"Ổ đĩa còn dưới {MIN_FREE_DISK_BYTES // 1024 ** 3} GB nên live mới sẽ bị từ chối.")
        except OSError:
            pass
        count = lambda *levels: sum(1 for entry in status.values() if entry["level"] in levels)
        return {"ready": count("ok", "warn"), "warned": count("warn"), "failed": count("error"), "unfinished": count("todo"),
                "downloading": count("busy"), "scheduled": sum(1 for uid in usable if uid in windows),
                "peakLives": peak[1], "peakMbps": round(peak[0], 1), "peakAt": peak[3].isoformat(timespec="seconds") if peak[3] else None,
                "warnings": warnings}

    # ------------------------------------------------------------------ scheduling
    def _drop_finished(self) -> None:
        """Rows whose live already exists and is armed, or was only to be saved (engine stopped in between)."""
        lives = {stream.config.uid: stream.status for stream in self.manager.streams.values()}
        gone = [row["uid"] for row in self.rows if row["uid"] in lives and (lives[row["uid"]] in ACTIVE_STATUSES or not row["startAt"])]
        if gone:
            self.finished += gone
            self.rows = [row for row in self.rows if row["uid"] not in gone]
            try:
                self.store.save(self.rows, self.defaults)
            except OSError:
                pass  # recognised again on the next load

    async def _schedule(self, uids: list[str]) -> None:
        scheduled, saved, failed = [], [], []
        await self._publish()
        try:
            order = {uid: next(row for row in self.rows if row["uid"] == uid) for uid in uids}
            far = datetime.max
            moment = lambda row: datetime.strptime(row["startAt"], "%d-%m-%Y %H:%M:%S") if row["startAt"] else far
            def when(uid: str) -> datetime:
                try:
                    return moment(order[uid])
                except ValueError:
                    return far
            for number, uid in enumerate(sorted(uids, key=when), start=1):
                row = order[uid]
                problem = await self._schedule_row(row)
                if problem:
                    failed.append({"uid": uid, "name": row["name"], "message": problem})
                else:
                    (scheduled if row["startAt"] else saved).append(row["name"])
                self.progress = (number, len(uids))
                await self._publish()
        finally:
            self.phase = "checking"  # the remaining rows are judged again before anything else can go
            self.report = {"id": f"{datetime.now():%Y%m%d%H%M%S%f}", "scheduled": len(scheduled), "saved": len(saved), "failed": failed}
            self.wakeup.set()
        await self._log(f"Lên lịch hàng loạt: {len(scheduled)} live đã lên lịch, {len(saved)} live đã lưu"
                        + (f", {len(failed)} dòng chưa được" if failed else "") + ".", "WARN" if failed else "INFO")
        await self._publish()

    async def _schedule_row(self, row: dict[str, Any]) -> str:
        """Create and arm one live; returns why not. A half-made configuration is taken back."""
        uid = row["uid"]
        status, _summary = await self.evaluate(self.rows)
        entry = status.get(uid) or {"level": "error", "messages": ["Dòng không còn trong bảng."]}
        if entry["level"] in BLOCKING:
            return " ".join(entry["messages"])
        config = self.config(row, datetime.now())
        stream_id = None
        try:
            existing = next((stream for stream in self.manager.streams.values() if stream.config.uid == uid), None)
            if existing:
                stream_id = existing.id
                if existing.status not in ACTIVE_STATUSES:
                    await self.manager.update(existing.id, config)
            else:
                stream_id = (await self.manager.add(config))["id"]
            if row["startAt"] and self.manager._get(stream_id).status not in ACTIVE_STATUSES:
                await self.manager.start(stream_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._take_back(stream_id)
            if isinstance(exc, (BusinessError, ValidationError)):
                return str(exc)
            return f"Lỗi khi lưu ({type(exc).__name__}); hãy thử lại."
        self.finished.append(uid)
        self.rows = [item for item in self.rows if item["uid"] != uid]
        self.status.pop(uid, None)
        try:
            self.store.save(self.rows, self.defaults)
        except OSError:
            await self._log("Chưa ghi được bảng nháp sau khi lên lịch; live đã lên lịch vẫn an toàn.", "WARN")
        return ""

    async def _take_back(self, stream_id: int | None) -> None:
        if stream_id is None or stream_id not in self.manager.streams:
            return
        try:
            await self.manager.delete(stream_id)
        except Exception as exc:
            await self._log(f"Chưa xóa được cấu hình tạo dở ({type(exc).__name__}); lần lên lịch sau sẽ dùng lại nó.", "WARN")

    async def _log(self, message: str, level: str = "INFO") -> None:
        await self.emit("log", {"timestamp": datetime.now().strftime("%H:%M:%S"), "level": level, "category": "operations",
                                "message": message})


def _overlap(first: tuple[datetime, datetime | None], second: tuple[datetime, datetime | None]) -> bool:
    return (second[1] is None or first[0] < second[1]) and (first[1] is None or second[0] < first[1])
