from __future__ import annotations

import asyncio
import math
import re
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from .batch import BatchScheduler
from .config_store import ConfigStore
from .downloads import DownloadFailure, DriveDownloadManager, delete_video_asset, list_video_assets
from .drive_fetch import DriveFetchQueue, drive_file_id, sweep_partials
from .drive_job_store import DriveJobStore
from .manager import BusinessError, StreamManager
from .engine_settings import EngineSettingsStore, SettingsError
from .media import MediaProbeError, create_stream_plan, media_summary, probe_media
from .single_pass import inspect_source
from .models import StreamConfig, ValidationError, validate_config
from .session_store import SessionStore
from .telegram import TelegramService


EmitCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
DRIVE_STORE_RETRY_SECONDS = 2.0


class StreamingEngine:
    """Transport-independent application service used by stdio and TCP daemon."""

    def __init__(self, config_path: Path, ffmpeg_path: Path, log_dir: Path, emit: EmitCallback) -> None:
        self.emit = emit
        self.manager = StreamManager(
            ConfigStore(config_path),
            ffmpeg_path,
            log_dir,
            emit,
            SessionStore(config_path.with_name("runtime-state.json")),
        )
        self.downloads = DriveDownloadManager(config_path.parent / "videos", emit)
        self.drive_job_store = DriveJobStore(config_path.with_name("drive-jobs.json"))
        # Playlist links are fetched and checked while the list is being edited, not when it plays.
        self.drive_fetch = DriveFetchQueue(config_path.parent / "videos", ffmpeg_path.with_name("ffprobe.exe"), emit,
                                           lambda path: self.inspect_video(str(path)))
        # Service nằm ở application layer để cả TCP/stdio dùng chung commands và cấu hình có hiệu
        # lực ngay không restart engine.
        self.telegram = TelegramService(config_path.with_name("telegram-settings.json"))
        self.settings = EngineSettingsStore(config_path.with_name("engine-settings.json"))
        self.manager.settings = self.settings
        self.batch = BatchScheduler(config_path.with_name("batch-draft.json"), self.manager, self.drive_fetch, emit)
        self.drive_jobs = self.drive_job_store.load()
        self.drive_worker: asyncio.Task[None] | None = None
        self.drive_wakeup = asyncio.Event()
        self.closing = False
        self.job_control_lock = asyncio.Lock()

    async def initialize(self) -> None:
        await self.manager.initialize()
        # Before any download starts: what a crash left half-written is never a usable video.
        removed = sweep_partials(self.downloads.video_dir)
        if removed:
            await self.emit("log", {"timestamp": datetime.now().strftime("%H:%M:%S"), "level": "INFO",
                                    "category": "downloads",
                                    "message": f"Đã dọn {removed} file tải dở còn lại từ lần chạy trước."})
        self._reset_drive_jobs()
        self.drive_worker = asyncio.create_task(self._drive_job_worker(), name="drive-job-worker")
        self.drive_wakeup.set()
        await self.batch.initialize()

    async def close(self, *, preserve_sessions: bool) -> None:
        self.closing = True
        if self.drive_worker:
            self.drive_worker.cancel()
            await asyncio.gather(self.drive_worker, return_exceptions=True)
        await self.batch.close()
        try:
            await self.drive_fetch.close()
            await self.downloads.close()
            self._reset_drive_jobs()
        finally:
            await self.manager.close(preserve_sessions=preserve_sessions)

    def _reset_drive_jobs(self) -> None:
        candidate = dict(self.drive_jobs)
        known_uids = {stream.config.uid for stream in self.manager.streams.values()}
        for job_id, job in self.drive_jobs.items():
            if job.get("status") == "activated":
                intent = self.manager.session_intents.get(str(job.get("resultUid")), {})
                if job.get("resultUid") not in known_uids or intent.get("desired") in {"completed", "stopped", "failed"}:
                    candidate.pop(job_id)
            elif job.get("status") == "error":
                continue
            elif (job.get("resultUid") in known_uids and job.get("stream", {}).get("playbackMode") == "once"
                  and (job.get("configCommitted") or not job.get("targetUid") or any(
                      stream.config.uid == job.get("resultUid") and stream.config.video == job.get("downloadedPath")
                      for stream in self.manager.streams.values()))):
                candidate[job_id] = {**job, "status": "handoff", "configCommitted": True}
            elif not job.get("targetUid") and job.get("resultUid") in known_uids:
                # A crash after config commit but before queue removal must not
                # create another configuration for the same accepted job.
                candidate.pop(job_id)
            elif job.get("status") in {"downloading", "finalizing"}:
                candidate[job_id] = {**job, "status": "queued", "beginAt": datetime.now().isoformat()}
        if candidate != self.drive_jobs:
            self._save_drive_jobs(candidate)

    async def _commit_worker_job(self, job_id: str, *, remove: bool = False, **changes: Any) -> dict[str, Any] | None:
        warned = False
        while not self.closing:
            job = self.drive_jobs.get(job_id)
            if job is None:
                return None
            candidate = dict(self.drive_jobs)
            updated = {**job, **changes}
            if remove:
                candidate.pop(job_id)
            else:
                candidate[job_id] = updated
            try:
                self._save_drive_jobs(candidate)
            except OSError:
                if not warned:
                    warned = True
                    await self.emit("log", {"level": "ERROR", "category": "operations", "message": "Chưa ghi được hàng tải Drive; đã tạm dừng bước tiếp theo và sẽ thử lại."})
                await asyncio.sleep(DRIVE_STORE_RETRY_SECONDS)
                continue
            return updated
        return None

    def _save_drive_jobs(self, candidate: dict[str, dict[str, Any]] | None = None) -> None:
        pending = self.drive_jobs if candidate is None else candidate
        self.drive_job_store.save(pending)
        if candidate is not None:
            self.drive_jobs = candidate

    def drive_job_snapshot(self) -> list[dict[str, Any]]:
        now = datetime.now()
        active = self.downloads.active
        result: list[dict[str, Any]] = []
        for job_id, job in self.drive_jobs.items():
            if job.get("status") == "activated":
                continue
            try:
                begin_at = datetime.fromisoformat(str(job.get("beginAt") or ""))
            except ValueError:
                begin_at = now
            status = str(job.get("status") or "error")
            stream = job.get("stream") if isinstance(job.get("stream"), dict) else {}
            safe_stream = {**stream, "streamKey": ""}
            result.append(
                {
                    "tempId": job_id,
                    "clientId": job_id,
                    "downloadId": job_id if status == "downloading" else None,
                    "input": safe_stream,
                    "url": "Google Drive",
                    "status": "countdown" if status == "queued" and begin_at > now else status,
                    "countdown": max(0, math.ceil((begin_at - now).total_seconds())),
                    "downloadedBytes": active.downloaded_bytes if active and active.id == job_id else 0,
                    "totalBytes": active.total_bytes if active and active.id == job_id else None,
                    "fileName": active.file_name if active and active.id == job_id else None,
                    "message": job.get("message"),
                    "targetId": job.get("targetId"),
                    "armed": bool(job.get("armed")),
                    "activationId": job.get("activationId"),
                }
            )
        return sorted(result, key=lambda item: str(item["clientId"]), reverse=True)

    async def _emit_drive_jobs(self) -> None:
        await self.emit("drive-job-state", {"jobs": self.drive_job_snapshot()})

    async def queue_drive_stream(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_stream = params.get("stream") or {}
        if not isinstance(raw_stream, dict):
            raise BusinessError("PARAMETER_INVALID", "Cấu hình livestream không hợp lệ.")
        config = StreamConfig.from_api(raw_stream)
        activate = params.get("activate") is True
        activation_id = str(params.get("activationId") or uuid.uuid4().hex) if activate else ""
        if activate and (not config.once or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", activation_id)):
            raise BusinessError("PARAMETER_INVALID", "Lưu và kích hoạt Google Drive chỉ áp dụng cho video một lượt với mã kích hoạt hợp lệ.")
        target_id = params.get("targetId")
        target = None
        if target_id is not None:
            try:
                target = self.manager._get(int(target_id))
            except (TypeError, ValueError) as exc:
                raise BusinessError("PARAMETER_INVALID", "ID cấu hình cần cập nhật không hợp lệ.") from exc
            if not config.stream_key:
                # Edits reuse the stored key; client views never contain it.
                config.stream_key = target.config.stream_key
        try:
            validate_config(config, check_schedule_time=True, require_video=False)
            url = self.downloads.validate_url(str(params.get("url") or ""))
        except ValidationError as exc:
            raise BusinessError(exc.code, str(exc)) from exc
        requested_id = str(params.get("clientId") or "")
        job_id = requested_id if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", requested_id) else uuid.uuid4().hex
        if job_id in self.drive_jobs:
            previous = self.drive_jobs[job_id]
            if (previous.get("stream") == config.to_api() and previous.get("url") == url
                    and previous.get("targetId") == params.get("targetId")):
                if activate:
                    await self.start_drive_job(job_id, activation_id)
                projected = next((item for item in self.drive_job_snapshot() if item["clientId"] == job_id),
                                 {"clientId": job_id, "status": previous.get("status")})
                return {"job": projected}
            raise BusinessError("DRIVE_JOB_EXISTS", "Tác vụ tải video đã tồn tại.")
        target_uid = None
        if target is not None:
            if target.status in {"Live", "Waiting", "Retrying", "Stopping", "Finalizing"}:
                raise BusinessError("STREAM_ACTIVE", "Vui lòng dừng livestream trước khi thay video từ Google Drive.")
            target_uid = target.config.uid
        candidate = dict(self.drive_jobs)
        candidate[job_id] = {
            "status": "queued",
            "beginAt": (datetime.now() + timedelta(seconds=3)).isoformat(),
            "url": url,
            "stream": config.to_api(),
            "targetUid": target_uid,
            "targetId": int(target_id) if target_id is not None else None,
            "resultUid": target_uid or uuid.uuid4().hex,
            "message": None,
            "armed": activate,
            "activationId": activation_id,
        }
        self._save_drive_jobs(candidate)
        self.drive_wakeup.set()
        projection = next(item for item in self.drive_job_snapshot() if item["clientId"] == job_id)
        await self._emit_drive_jobs()
        return {"job": projection}

    async def cancel_drive_job(self, job_id: str) -> None:
        job = self.drive_jobs.get(job_id)
        if job is None:
            raise BusinessError("DRIVE_JOB_NOT_FOUND", "Không tìm thấy tác vụ Google Drive.")
        if job.get("status") in {"finalizing", "handoff", "activated"}:
            raise BusinessError("DRIVE_JOB_FINALIZING", "Video đang được kiểm tra và lưu cấu hình; không thể hủy ở bước này.")
        candidate = dict(self.drive_jobs)
        candidate.pop(job_id)
        self._save_drive_jobs(candidate)
        active = self.downloads.active
        if active and active.id == job_id and active.task and not active.task.done():
            await self.downloads.cancel(job_id)
        self.drive_wakeup.set()
        await self._emit_drive_jobs()

    async def start_drive_job(self, job_id: str, activation_id: str = "") -> None:
        async with self.job_control_lock:
            job = self.drive_jobs.get(job_id)
            if not job:
                raise BusinessError("DRIVE_JOB_NOT_FOUND", "Không tìm thấy tác vụ Google Drive.")
            if job.get("stream", {}).get("playbackMode") != "once":
                raise BusinessError("DRIVE_ACTIVATION_UNSUPPORTED", "Kích hoạt trước khi tải xong chỉ áp dụng cho video một lượt.")
            if job.get("status") == "error":
                raise BusinessError("DRIVE_JOB_FAILED", "Tác vụ tải đang lỗi; hãy kiểm tra và tạo lại tác vụ.")
            if activation_id and job.get("activationId") == activation_id:
                return
            if job.get("armed"):
                return
            token = activation_id or uuid.uuid4().hex
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", token):
                raise BusinessError("PARAMETER_INVALID", "Mã kích hoạt không hợp lệ.")
            candidate = dict(self.drive_jobs)
            candidate[job_id] = {**job, "armed": True, "activationId": token,
                                 "status": "handoff" if job.get("configCommitted") else job["status"]}
            self._save_drive_jobs(candidate)
        self.drive_wakeup.set()
        await self._emit_drive_jobs()

    async def stop_drive_job(self, job_id: str) -> None:
        async with self.job_control_lock:
            job = self.drive_jobs.get(job_id)
            if not job:
                raise BusinessError("DRIVE_JOB_NOT_FOUND", "Không tìm thấy tác vụ Google Drive.")
            stream = next((item for item in self.manager.streams.values() if item.config.uid == job.get("resultUid")), None)
            if stream and stream.activation_id == job.get("activationId") and stream.status in {"Live", "Waiting", "Retrying", "Finalizing"}:
                await self.manager.stop(stream.id)
            candidate = dict(self.drive_jobs)
            candidate[job_id] = {**self.drive_jobs[job_id], "armed": False}
            self._save_drive_jobs(candidate)
        self.drive_wakeup.set()
        await self._emit_drive_jobs()

    async def _handoff_once_job(self, job_id: str) -> None:
        async with self.job_control_lock:
            job = self.drive_jobs.get(job_id)
            if not job:
                return
            stream = next((item for item in self.manager.streams.values() if item.config.uid == job.get("resultUid")), None)
            if stream is None:
                raise BusinessError("STREAM_NOT_FOUND", "Cấu hình chờ kích hoạt không còn tồn tại.")
            expected = StreamConfig.from_api(job["stream"])
            expected.video = str(job.get("downloadedPath") or "")
            if expected.to_api() != stream.config.to_api():
                raise BusinessError("DRIVE_TARGET_CHANGED", "Cấu hình đã được thay đổi sau khi tải; lịch chưa được kích hoạt để tránh phát nhầm nguồn.")
            if job.get("armed"):
                await self.manager.start(stream.id, activation_id=str(job["activationId"]), allow_late_schedule=True)
                candidate = dict(self.drive_jobs)
                candidate[job_id] = {**job, "status": "activated"}
            else:
                candidate = dict(self.drive_jobs)
                candidate.pop(job_id)
            self._save_drive_jobs(candidate)
        await self._emit_drive_jobs()

    async def inspect_video(self, video: str) -> dict[str, Any]:
        path = Path(video).resolve()
        if not path.is_file():
            raise BusinessError("VIDEO_NOT_FOUND", "Không tìm thấy file video.")
        marker = str(path)
        self.manager.pending_video_paths[marker] = self.manager.pending_video_paths.get(marker, 0) + 1
        try:
            ffprobe = self.manager.ffmpeg_path.with_name("ffprobe.exe")
            media = await probe_media(ffprobe, path)
            plan = create_stream_plan(media)
            source = await inspect_source(ffprobe, path, media)
            return {"durationMs": source.duration_us // 1000, "frameCount": source.frame_count,
                    "frameRate": float(media.video.frame_rate), "label": plan.label, "media": media_summary(media)}
        except MediaProbeError as exc:
            raise BusinessError(exc.code, str(exc)) from exc
        finally:
            remaining = self.manager.pending_video_paths.get(marker, 1) - 1
            if remaining:
                self.manager.pending_video_paths[marker] = remaining
            else:
                self.manager.pending_video_paths.pop(marker, None)

    async def dismiss_drive_job(self, job_id: str) -> None:
        job = self.drive_jobs.get(job_id)
        if not job or job.get("status") != "error":
            raise BusinessError("DRIVE_JOB_NOT_DISMISSIBLE", "Chỉ có thể bỏ tác vụ tải video đang lỗi.")
        candidate = dict(self.drive_jobs)
        candidate.pop(job_id)
        self._save_drive_jobs(candidate)
        await self._emit_drive_jobs()

    async def _drive_job_worker(self) -> None:
        while not self.closing:
            candidates = [
                (job_id, job)
                for job_id, job in self.drive_jobs.items()
                if job.get("status") in {"queued", "handoff"}
            ]
            if not candidates:
                self.drive_wakeup.clear()
                await self.drive_wakeup.wait()
                continue
            job_id, job = min(candidates, key=lambda item: str(item[1].get("beginAt") or ""))
            if job.get("status") == "handoff":
                try:
                    await self._handoff_once_job(job_id)
                except OSError:
                    await asyncio.sleep(DRIVE_STORE_RETRY_SECONDS)
                except BusinessError as exc:
                    await self._commit_worker_job(job_id, status="error", message=str(exc))
                    await self._emit_drive_jobs()
                continue
            try:
                begin_at = datetime.fromisoformat(str(job.get("beginAt") or ""))
            except ValueError:
                begin_at = datetime.now()
            delay = (begin_at - datetime.now()).total_seconds()
            if delay > 0:
                self.drive_wakeup.clear()
                try:
                    await asyncio.wait_for(self.drive_wakeup.wait(), timeout=min(1.0, delay))
                    continue
                except asyncio.TimeoutError:
                    await self._emit_drive_jobs()
                    continue
            if job_id not in self.drive_jobs:
                continue
            try:
                job = await self._commit_worker_job(job_id, status="downloading", message=None)
                if job is None:
                    continue
                await self._emit_drive_jobs()
                if job_id not in self.drive_jobs:
                    continue
                file_id = drive_file_id(str(job["url"]))
                destination = self.drive_fetch.library.find(file_id)
                if destination is None:
                    await self.downloads.start(str(job["url"]), job_id)
                    destination = await self.downloads.wait(job_id)
                    self.drive_fetch.library.remember(file_id, destination)
                if job_id not in self.drive_jobs:
                    continue
                config = StreamConfig.from_api(job["stream"])
                config.video = str(destination)
                config.uid = str(job.get("resultUid") or uuid.uuid4().hex)
                job = await self._commit_worker_job(job_id, status="finalizing", resultUid=config.uid, downloadedPath=str(destination))
                if job is None:
                    continue
                await self._emit_drive_jobs()
                target_uid = job.get("targetUid")
                if target_uid:
                    target = next((item for item in self.manager.streams.values() if item.config.uid == target_uid), None)
                    if target is None:
                        raise BusinessError("STREAM_NOT_FOUND", "Cấu hình cần cập nhật không còn tồn tại.")
                    if config.once:
                        await self.manager.update(target.id, config, allow_late_schedule=True)
                    else:
                        await self.manager.update(target.id, config)
                elif not any(stream.config.uid == config.uid for stream in self.manager.streams.values()):
                    if config.once:
                        await self.manager.add(config, allow_late_schedule=True)
                    else:
                        await self.manager.add(config)
                if config.once:
                    await self._commit_worker_job(job_id, status="handoff", configCommitted=True)
                else:
                    await self._commit_worker_job(job_id, remove=True)
                await self._emit_drive_jobs()
            except (BusinessError, DownloadFailure, ValidationError) as exc:
                if job_id not in self.drive_jobs:
                    continue
                await self._commit_worker_job(job_id, status="error", message=str(exc))
                await self._emit_drive_jobs()
            except Exception:
                if job_id not in self.drive_jobs:
                    continue
                await self._commit_worker_job(job_id, status="error", message="Streaming engine gặp lỗi nội bộ khi hoàn tất video.")
                await self._emit_drive_jobs()
                await self.emit(
                    "log",
                    {
                        "timestamp": datetime.now().strftime("%H:%M:%S"),
                        "level": "ERROR",
                        "category": "technical",
                        "message": f"Drive job {job_id}: lỗi nội bộ đã được cô lập.",
                    },
                )

    async def execute(self, command: str, params: dict[str, Any]) -> Any:
        if command == "inspect-video":
            return await self.inspect_video(str(params.get("video") or ""))
        if command == "list":
            return {"streams": self.manager.snapshot()}
        if command == "list-videos":
            result: dict[str, Any] = {
                "videos": list_video_assets(
                    self.downloads.video_dir,
                    self.manager.protected_video_paths() + self.batch.video_paths(),
                )
            }
            try:
                # The video folder may not exist yet; its nearest existing ancestor is on the same volume.
                probe = Path(self.downloads.video_dir)
                while not probe.exists() and probe.parent != probe:
                    probe = probe.parent
                usage = shutil.disk_usage(probe)
                result["disk"] = {"totalBytes": usage.total, "freeBytes": usage.free}
            except OSError:
                pass  # Display-only; never fail the listing.
            return result
        if command == "list-drive-jobs":
            return {"jobs": self.drive_job_snapshot()}
        if command == "drive-fetch-add":
            return {"items": await self.drive_fetch.add(params.get("urls"))}
        if command == "drive-fetch-cancel":
            await self.drive_fetch.cancel(params.get("ids"))
            return None
        if command == "drive-fetch-list":
            return {"items": self.drive_fetch.snapshot(params.get("ids"))}
        if command == "get-settings":
            return self.settings.view()
        if command == "update-settings":
            try:
                return await asyncio.to_thread(self.settings.update, dict(params))
            except SettingsError as exc:
                raise BusinessError(exc.code, str(exc)) from exc
        if command == "telegram-status":
            return self.telegram.status()
        if command == "telegram-verify":
            return await self.telegram.verify(params.get("token"))
        if command == "telegram-discover-chats":
            return await self.telegram.discover_chats(params.get("token"))
        if command == "telegram-save":
            return await self.telegram.save(params.get("token"), params.get("chatId"), bool(params.get("enabled", True)))
        if command == "telegram-test":
            return await self.telegram.test(params.get("token"), params.get("chatId"))
        if command == "telegram-set-enabled":
            return await self.telegram.set_enabled(bool(params.get("enabled")))
        if command == "telegram-remove":
            return await self.telegram.remove()
        if command == "queue-drive-stream":
            return await self.queue_drive_stream(params)
        if command == "cancel-drive-job":
            await self.cancel_drive_job(str(params.get("jobId") or ""))
            return None
        if command == "dismiss-drive-job":
            await self.dismiss_drive_job(str(params.get("jobId") or ""))
            return None
        if command == "delete-video":
            delete_video_asset(
                self.downloads.video_dir,
                str(params.get("path") or ""),
                self.manager.protected_video_paths() + self.batch.video_paths(),
            )
            return None
        if command == "batch-load":
            return self.batch.view()
        if command == "batch-save":
            return self.batch.save(params)
        if command == "batch-schedule":
            return self.batch.schedule(params)
        if command == "add":
            return await self.manager.add(StreamConfig.from_api(params.get("stream") or {}))
        if command == "update":
            return await self.manager.update(int(params.get("id")), StreamConfig.from_api(params.get("stream") or {}))
        if command == "delete":
            await self.manager.delete(int(params.get("id")))
            return None
        if command == "start":
            if params.get("jobId") is not None:
                if params.get("id") is not None:
                    raise BusinessError("PARAMETER_INVALID", "Chỉ chọn một đích kích hoạt.")
                await self.start_drive_job(str(params["jobId"]), str(params.get("activationId") or ""))
            else:
                await self.manager.start(int(params.get("id")))
            return None
        if command == "stop":
            if params.get("jobId") is not None:
                if params.get("id") is not None:
                    raise BusinessError("PARAMETER_INVALID", "Chỉ chọn một đích điều khiển.")
                await self.stop_drive_job(str(params["jobId"]))
            else:
                await self.manager.stop(int(params.get("id")))
            return None
        raise BusinessError("COMMAND_UNKNOWN", f"Command không được hỗ trợ: {command}")
