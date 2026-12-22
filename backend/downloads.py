from __future__ import annotations

import asyncio
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

import requests

from .resource_guard import MIN_DISK_RESERVE_BYTES


EmitCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
# Bổ sung container thường xuất/nhập từ CapCut, DaVinci Resolve và Premiere; codec thực bên trong
# vẫn được ffprobe kiểm tra khi chạy.
VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".mkv", ".flv", ".avi", ".webm", ".m4v", ".ts",
    ".mts", ".m2ts", ".mpg", ".mpeg", ".mxf", ".wmv", ".3gp", ".vob",
}
INVALID_WINDOWS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
# Dùng chung ngưỡng fail-safe 5 GB với resource guard; file video người dùng không bao giờ bị xóa tự
# động để giải phóng dung lượng.
MIN_FREE_DISK_BYTES = MIN_DISK_RESERVE_BYTES
DISK_RECHECK_BYTES = 64 * 1024 * 1024


# Hợp nhất file do ứng dụng quản lý và file đang được cấu hình theo cơ chế chỉ đọc; file lỗi/mất
# được bỏ qua an toàn.
def list_video_assets(video_dir: Path, configured_paths: list[str]) -> list[dict[str, Any]]:
    configured_identities: set[str] = set()
    for value in configured_paths:
        if not value.strip():
            continue
        try:
            configured_identities.add(str(Path(value).resolve(strict=False)).casefold())
        except (OSError, RuntimeError):
            continue
    candidates: list[tuple[Path, str]] = []
    if video_dir.is_dir():
        try:
            candidates.extend((path, "managed") for path in video_dir.iterdir())
        except OSError:
            pass
    candidates.extend((Path(value), "configured") for value in configured_paths if value.strip())

    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path, source in candidates:
        try:
            resolved = path.resolve(strict=True)
            identity = str(resolved).casefold()
            if identity in seen or not resolved.is_file() or resolved.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            stat = resolved.stat()
        except (OSError, RuntimeError):
            continue
        seen.add(identity)
        assets.append(
            {
                "name": resolved.name,
                "path": str(resolved),
                "sizeBytes": stat.st_size,
                "modifiedAt": stat.st_mtime,
                "source": source,
                "inUse": identity in configured_identities,
                "deletable": source == "managed" and identity not in configured_identities,
            }
        )
    return sorted(assets, key=lambda asset: (-float(asset["modifiedAt"]), str(asset["name"]).casefold()))


# Xóa fail-closed chỉ cho file thật bên trong video_dir và không còn được cấu hình tham chiếu;
# symlink/path traversal bị từ chối.
def delete_video_asset(video_dir: Path, requested_path: str, configured_paths: list[str]) -> None:
    if not isinstance(requested_path, str) or not requested_path.strip():
        raise DownloadFailure("VIDEO_PATH_INVALID", "Đường dẫn video không hợp lệ.")
    try:
        root = video_dir.resolve(strict=False)
        target = Path(requested_path).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise DownloadFailure("VIDEO_NOT_FOUND", "Video không còn tồn tại trong kho.") from exc
    if not target.is_file() or target.suffix.lower() not in VIDEO_EXTENSIONS or not target.is_relative_to(root):
        raise DownloadFailure("VIDEO_DELETE_FORBIDDEN", "Chỉ được xóa video thuộc kho ứng dụng.")
    target_identity = str(target).casefold()
    for value in configured_paths:
        try:
            configured_identity = str(Path(value).resolve(strict=False)).casefold() if value.strip() else ""
        except (OSError, RuntimeError):
            continue
        if configured_identity == target_identity:
            raise DownloadFailure("VIDEO_IN_USE", "Video đang được một cấu hình livestream sử dụng. Hãy xóa hoặc đổi cấu hình trước.")
    try:
        target.unlink()
    except OSError as exc:
        raise DownloadFailure("VIDEO_DELETE_FAILED", "Không thể xóa video. Hãy kiểm tra quyền truy cập hoặc tiến trình đang sử dụng file.") from exc


class DownloadFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DownloadCancelled(Exception):
    pass


@dataclass(slots=True)
class ActiveDownload:
    id: str
    cancelled: bool = False
    task: asyncio.Task[None] | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    session: requests.Session | None = None
    destination: Path | None = None
    partial_path: Path | None = None
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    file_name: str | None = None
    result: Path | None = None
    error: DownloadFailure | None = None


class DriveDownloadManager:
    # Tests point this at a loopback server; production always downloads from Google.
    endpoint = "https://drive.usercontent.google.com/download"

    def __init__(self, video_dir: Path, emit: EmitCallback) -> None:
        self.video_dir = video_dir
        self.emit = emit
        self.active: ActiveDownload | None = None

    # Khởi tạo download nền, không khóa NDJSON command loop.
    async def start(self, url: str, client_id: str = "") -> dict[str, str]:
        normalized = self.validate_url(url)
        if self.active and self.active.task and not self.active.task.done():
            raise DownloadFailure("DOWNLOAD_BUSY", "Một video khác đang được tải. Vui lòng chờ hoặc hủy tải hiện tại.")
        download_id = client_id if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", client_id) else uuid.uuid4().hex
        active = ActiveDownload(id=download_id)
        self.active = active
        active.task = asyncio.create_task(self._run(active, normalized), name=f"drive-download-{active.id}")
        return {"downloadId": active.id}

    async def cancel(self, download_id: str) -> None:
        active = self.active
        if not active or active.id != download_id or not active.task or active.task.done():
            raise DownloadFailure("DOWNLOAD_NOT_FOUND", "Không tìm thấy lượt tải đang hoạt động.")
        active.cancelled = True
        active.cancel_event.set()
        if active.session:
            active.session.close()

    async def wait(self, download_id: str) -> Path:
        active = self.active
        if not active or active.id != download_id or not active.task:
            raise DownloadFailure("DOWNLOAD_NOT_FOUND", "Không tìm thấy lượt tải đang hoạt động.")
        await asyncio.shield(active.task)
        if active.result is not None:
            return active.result
        if active.error is not None:
            raise active.error
        raise DownloadFailure("DOWNLOAD_CANCELLED", "Tác vụ tải video đã bị hủy.")

    async def close(self) -> None:
        active = self.active
        if not active or not active.task or active.task.done():
            return
        active.cancelled = True
        active.cancel_event.set()
        if active.session:
            active.session.close()
        try:
            await asyncio.wait_for(asyncio.shield(active.task), timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            active.task.cancel()
            await asyncio.gather(active.task, return_exceptions=True)

    async def _run(self, active: ActiveDownload, url: str) -> None:
        destination: Path | None = None
        try:
            self.video_dir.mkdir(parents=True, exist_ok=True)
            # Requests stream trực tiếp một lần với connect/read timeout; async loop chỉ poll
            # progress từ worker.
            await self.emit(
                "download-progress",
                {"downloadId": active.id, "status": "downloading", "downloadedBytes": 0},
            )
            worker = asyncio.create_task(asyncio.to_thread(self._download_direct, active, url))
            last_bytes = -1
            while not worker.done():
                await asyncio.wait({worker}, timeout=0.35)
                if active.downloaded_bytes != last_bytes:
                    last_bytes = active.downloaded_bytes
                    await self.emit(
                        "download-progress",
                        {
                            "downloadId": active.id,
                            "status": "downloading",
                            "fileName": active.file_name,
                            "downloadedBytes": active.downloaded_bytes,
                            "totalBytes": active.total_bytes,
                        },
                    )
            destination = await worker
            if active.cancelled:
                raise DownloadCancelled
            if not destination.is_file() or destination.stat().st_size <= 0:
                raise DownloadFailure("DOWNLOAD_EMPTY", "Google Drive không trả về file video hợp lệ.")
            await self.emit(
                "download-complete",
                {
                    "downloadId": active.id,
                    "path": str(destination.resolve()),
                    "fileName": destination.name,
                    "sizeBytes": destination.stat().st_size,
                },
            )
            active.result = destination
        except DownloadCancelled:
            self._cleanup_partial(active.partial_path)
            if destination is not None:
                destination.unlink(missing_ok=True)
            active.error = DownloadFailure("DOWNLOAD_CANCELLED", "Tác vụ tải video đã bị hủy.")
            await self.emit("download-cancelled", {"downloadId": active.id})
        except DownloadFailure as exc:
            self._cleanup_partial(active.partial_path)
            if destination is not None:
                destination.unlink(missing_ok=True)
            active.error = exc
            await self.emit("download-error", {"downloadId": active.id, "code": exc.code, "message": str(exc)})
        except Exception as exc:
            self._cleanup_partial(active.partial_path)
            if destination is not None:
                destination.unlink(missing_ok=True)
            message = self._safe_error(str(exc))
            active.error = DownloadFailure("DOWNLOAD_FAILED", f"Không thể tải video: {message}")
            await self.emit(
                "download-error",
                {"downloadId": active.id, "code": active.error.code, "message": str(active.error)},
            )
        finally:
            active.session = None
            if self.active is active:
                self.active = None

    def _download_direct(self, active: ActiveDownload, url: str) -> Path:
        file_id = self._extract_file_id(url)
        self.video_dir.mkdir(parents=True, exist_ok=True)
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0 YouTube-Multi-Live-Manager/1.0"})
        active.session = session
        try:
            response, safe_name = self._open(session, file_id)
            destination = self._unique_destination(safe_name)
            partial = destination.with_name(f"{destination.name}.{active.id}.part")
            active.partial_path = partial
            active.destination = destination
            active.file_name = destination.name
            total = response.headers.get("Content-Length")
            active.total_bytes = int(total) if total and total.isdigit() else None
            free_bytes = shutil.disk_usage(self.video_dir).free
            if free_bytes <= MIN_FREE_DISK_BYTES:
                raise DownloadFailure("DISK_SPACE_LOW", f"Ổ đĩa cần chừa tối thiểu {MIN_FREE_DISK_BYTES // (1024 ** 3)} GB trước khi tải video.")
            if active.total_bytes is not None and active.total_bytes > max(0, free_bytes - MIN_FREE_DISK_BYTES):
                raise DownloadFailure(
                    "DISK_SPACE_LOW",
                    f"Ổ đĩa không đủ dung lượng an toàn để tải video; cần chừa tối thiểu {MIN_FREE_DISK_BYTES // (1024 ** 3)} GB.",
                )
            next_disk_check = DISK_RECHECK_BYTES
            with partial.open("wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if active.cancel_event.is_set():
                        raise DownloadCancelled
                    if not chunk:
                        continue
                    output.write(chunk)
                    active.downloaded_bytes += len(chunk)
                    if active.downloaded_bytes >= next_disk_check:
                        if shutil.disk_usage(self.video_dir).free <= MIN_FREE_DISK_BYTES:
                            raise DownloadFailure(
                                "DISK_SPACE_LOW",
                                f"Đã dừng tải để bảo vệ VPS vì dung lượng trống còn dưới {MIN_FREE_DISK_BYTES // (1024 ** 3)} GB.",
                            )
                        next_disk_check = active.downloaded_bytes + DISK_RECHECK_BYTES
                output.flush()
                os.fsync(output.fileno())
            if active.cancel_event.is_set():
                raise DownloadCancelled
            if active.total_bytes is not None and active.downloaded_bytes != active.total_bytes:
                raise DownloadFailure(
                    "DOWNLOAD_INCOMPLETE",
                    "Video tải xuống chưa đủ dữ liệu so với Google Drive. Vui lòng thử lại.",
                )
            return self._publish(active, partial, safe_name)
        except requests.Timeout as exc:
            raise DownloadFailure("DRIVE_TIMEOUT", "Google Drive phản hồi quá chậm. Vui lòng thử lại.") from exc
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            raise DownloadFailure("DRIVE_HTTP_ERROR", f"Google Drive từ chối tải file (HTTP {status}).") from exc
        except requests.RequestException as exc:
            if active.cancel_event.is_set():
                raise DownloadCancelled from exc
            raise DownloadFailure("DRIVE_NETWORK_ERROR", "Không thể tải video do lỗi kết nối mạng.") from exc
        finally:
            session.close()
            active.session = None

    def _open(self, session: requests.Session, file_id: str, headers: dict[str, str] | None = None) -> tuple[requests.Response, str]:
        """Request the file and check what Drive answered before any byte of the body is read."""
        response = session.get(
            self.endpoint,
            params={"id": file_id, "export": "download", "confirm": "t"},
            headers=headers,
            stream=True,
            allow_redirects=True,
            timeout=(10, 30),
        )
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" in content_type:
            raise DownloadFailure(
                "DRIVE_ACCESS_DENIED",
                "Google Drive không trả về file. Hãy bật chia sẻ ‘Anyone with the link’ và kiểm tra lại link.",
            )
        name = self._filename_from_headers(response.headers.get("Content-Disposition", ""))
        if not name:
            raise DownloadFailure("DRIVE_FILENAME_MISSING", "Google Drive không cung cấp tên file video hợp lệ.")
        return response, self._safe_video_name(name)

    def preflight(self, url: str) -> tuple[str, int | None]:
        """Check a link in about a second: shared publicly, a video file, and its size. Reads no body."""
        file_id = self._extract_file_id(self.validate_url(url))
        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0 YouTube-Multi-Live-Manager/1.0"})
        try:
            # One byte is enough to learn the name and size (Content-Range); a server that ignores
            # ranges answers 200 and the body is simply not read.
            response, safe_name = self._open(session, file_id, {"Range": "bytes=0-0"})
            ranged = re.search(r"/(\d+)\s*$", response.headers.get("Content-Range", "")) if response.status_code == 206 else None
            total = ranged.group(1) if ranged else (response.headers.get("Content-Length") if response.status_code == 200 else None)
            response.close()
            return safe_name, int(total) if total and total.isdigit() else None
        except requests.Timeout as exc:
            raise DownloadFailure("DRIVE_TIMEOUT", "Google Drive phản hồi quá chậm. Vui lòng thử lại.") from exc
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            raise DownloadFailure("DRIVE_HTTP_ERROR", f"Google Drive từ chối tải file (HTTP {status}).") from exc
        except requests.RequestException as exc:
            raise DownloadFailure("DRIVE_NETWORK_ERROR", "Không thể tải video do lỗi kết nối mạng.") from exc
        finally:
            session.close()

    @staticmethod
    def _extract_file_id(url: str) -> str:
        parsed = urlparse(url)
        match = re.search(r"/file/d/([^/]+)", parsed.path)
        file_id = match.group(1) if match else (parse_qs(parsed.query).get("id") or [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,}", file_id):
            raise DownloadFailure("DRIVE_FILE_ID_INVALID", "Không đọc được mã file từ link Google Drive.")
        return file_id

    @staticmethod
    def _filename_from_headers(content_disposition: str) -> str | None:
        encoded = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition, flags=re.IGNORECASE)
        if encoded:
            return unquote(encoded.group(1).strip())
        plain = re.search(r'filename="?([^";]+)', content_disposition, flags=re.IGNORECASE)
        return plain.group(1).strip() if plain else None

    @staticmethod
    def validate_url(value: str) -> str:
        url = value.strip()
        try:
            parsed = urlparse(url)
        except ValueError as exc:
            raise DownloadFailure("DRIVE_URL_INVALID", "Link Google Drive không hợp lệ.") from exc
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host not in {"drive.google.com", "www.drive.google.com"}:
            raise DownloadFailure("DRIVE_URL_INVALID", "Chỉ hỗ trợ link chia sẻ file từ drive.google.com.")
        if "/folders/" in parsed.path:
            raise DownloadFailure("DRIVE_FOLDER_UNSUPPORTED", "Vui lòng dùng link của một file video, không dùng link thư mục.")
        DriveDownloadManager._extract_file_id(url)
        return url

    @staticmethod
    def _safe_video_name(value: str) -> str:
        original = Path(value).name.strip().rstrip(". ")
        name = INVALID_WINDOWS_CHARS.sub("_", original)
        if not name or name in {".", ".."}:
            raise DownloadFailure("DRIVE_FILENAME_INVALID", "Tên file trên Google Drive không hợp lệ.")
        suffix = Path(name).suffix
        if suffix.lower() not in VIDEO_EXTENSIONS:
            raise DownloadFailure(
                "DRIVE_FILE_NOT_VIDEO",
                "Định dạng file video trên Google Drive chưa được hỗ trợ.",
            )
        stem = Path(name).stem.rstrip(". ")
        if stem.upper() in WINDOWS_RESERVED_NAMES:
            stem = f"_{stem}"
        return f"{stem[: 180 - len(suffix)]}{suffix}"

    def _unique_destination(self, name: str) -> Path:
        candidate = self.video_dir / name
        if not candidate.exists():
            return candidate
        stem, suffix = candidate.stem, candidate.suffix
        index = 2
        while True:
            candidate = self.video_dir / f"{stem} ({index}){suffix}"
            if not candidate.exists():
                return candidate
            index += 1

    def _publish(self, active: ActiveDownload, partial: Path, name: str) -> Path:
        # Công bố không ghi đè; trùng tên thì chọn tên mới.
        destination = active.destination or self._unique_destination(name)
        locked = 0
        for _attempt in range(100):
            try:
                if os.name == "nt":
                    os.rename(partial, destination)  # never overwrites on Windows
                else:
                    os.link(partial, destination)
                    partial.unlink()
            except FileExistsError:
                destination = self._unique_destination(name)
                continue
            except PermissionError:
                # A scanner (antivirus, indexer) can hold a fresh file for a moment.
                locked += 1
                if locked > 30:
                    raise
                time.sleep(0.1)
                continue
            active.destination = destination
            active.file_name = destination.name
            return destination
        raise DownloadFailure("DOWNLOAD_NAME_CONFLICT", "Không thể chọn tên file video không trùng trong kho.")

    @staticmethod
    def _cleanup_partial(partial: Path | None) -> None:
        if partial is None:
            return
        partial.unlink(missing_ok=True)

    @staticmethod
    def _safe_error(message: str) -> str:
        return re.sub(r"https?://\S+", "[Drive URL]", message.replace("\r", " ").replace("\n", " ")).strip()[:300]
