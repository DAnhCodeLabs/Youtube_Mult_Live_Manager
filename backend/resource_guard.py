from __future__ import annotations

import ctypes
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable


# Module độc lập, không phụ thuộc UI, cung cấp telemetry Windows Server 2012 R2, budget live và
# cleanup fail-safe dùng chung toàn app.
MIB = 1024 * 1024
GIB = 1024 * MIB
RESOURCE_SAMPLE_SECONDS = 15.0
MEMORY_BREACH_SAMPLES = 12
ENGINE_BREACH_SAMPLES = 20
MIN_MEMORY_RESERVE_BYTES = 512 * MIB
MEMORY_RESERVE_RATIO = 0.15
EMERGENCY_MEMORY_RATIO = 0.10
# Ngưỡng bảo thủ 5/10 GB; live đang chạy không bị dừng, chỉ chặn ghi/tải/live mới.
MIN_DISK_RESERVE_BYTES = 5 * GIB
DISK_WARNING_BYTES = 10 * GIB
DISK_EMERGENCY_BYTES = 2 * GIB
STREAM_LOG_MAX_BYTES = 10 * MIB
STREAM_LOG_BACKUPS = 5
STREAM_LOG_TOTAL_QUOTA_BYTES = 512 * MIB
RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_LOG_LINE_BYTES = 64 * 1024
STREAM_LOG_PATTERN = re.compile(r"^\d+_.+_\d{8}_\d{6}\.log(?:\.\d+)?$", re.IGNORECASE)


class ResourceCapacityError(RuntimeError):
    pass


class StoragePressureError(OSError):
    pass


@dataclass(frozen=True, slots=True)
class SystemMemory:
    total_bytes: int
    available_bytes: int

    @property
    def reserve_bytes(self) -> int:
        return max(MIN_MEMORY_RESERVE_BYTES, int(self.total_bytes * MEMORY_RESERVE_RATIO))

    @property
    def emergency_bytes(self) -> int:
        return max(MIN_MEMORY_RESERVE_BYTES, int(self.total_bytes * EMERGENCY_MEMORY_RATIO))


@dataclass(frozen=True, slots=True)
class ProcessMemory:
    working_set_bytes: int
    private_bytes: int
    handles: int | None = None


@dataclass(frozen=True, slots=True)
class StorageMaintenanceResult:
    free_bytes: int
    deleted_files: int
    deleted_bytes: int


if os.name == "nt":
    from ctypes import wintypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessHandleCount.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


def system_memory() -> SystemMemory:
    if os.name == "nt":
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError(ctypes.get_last_error(), "Không thể đọc bộ nhớ hệ thống")
        return SystemMemory(int(status.ullTotalPhys), int(status.ullAvailPhys))

    if hasattr(os, "sysconf"):
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        total = page_size * int(os.sysconf("SC_PHYS_PAGES"))
        available = page_size * int(os.sysconf("SC_AVPHYS_PAGES"))
        return SystemMemory(total, available)
    raise OSError("Hệ điều hành không hỗ trợ đọc bộ nhớ hệ thống")


def process_memory(pid: int) -> ProcessMemory:
    if pid <= 0:
        raise ProcessLookupError(pid)
    if os.name == "nt":
        # Windows Server 2012 R2 hỗ trợ PROCESS_QUERY_LIMITED_INFORMATION;
        # VM_READ là fallback cần thiết cho một số bản PSAPI cũ.
        handle = _kernel32.OpenProcess(0x1000 | 0x0010, False, pid)
        if not handle:
            handle = _kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
        if not handle:
            raise ProcessLookupError(pid)
        try:
            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(counters)
            if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                raise OSError(ctypes.get_last_error(), f"Không thể đọc RAM PID {pid}")
            handle_count = wintypes.DWORD()
            handles = int(handle_count.value) if _kernel32.GetProcessHandleCount(handle, ctypes.byref(handle_count)) else None
            return ProcessMemory(int(counters.WorkingSetSize), int(counters.PrivateUsage), handles)
        finally:
            _kernel32.CloseHandle(handle)

    statm = Path(f"/proc/{pid}/statm")
    if statm.is_file():
        fields = statm.read_text(encoding="ascii").split()
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        working_set = int(fields[1]) * page_size
        return ProcessMemory(working_set, working_set, None)
    raise ProcessLookupError(pid)


def estimated_stream_memory(media: object, plan: object) -> int:
    video = getattr(media, "video", None)
    # Tính tới đúng trần 8K mà media contract cho phép.
    width = max(1, min(int(getattr(video, "width", 1920)), 7680))
    height = max(1, min(int(getattr(video, "height", 1080)), 4320))
    video_copy = bool(getattr(plan, "video_copy", False))
    audio_copy = bool(getattr(plan, "audio_copy", False))
    if video_copy and audio_copy:
        return 256 * MIB
    if video_copy:
        return 384 * MIB
    scale = max(1.0, (width * height) / (1920 * 1080))
    return min(8 * GIB, int(768 * MIB * scale))


def ensure_stream_capacity(media: object, plan: object) -> tuple[SystemMemory, int]:
    snapshot = system_memory()
    required = estimated_stream_memory(media, plan)
    if snapshot.available_bytes - required < snapshot.reserve_bytes:
        raise ResourceCapacityError(
            "VPS không còn đủ RAM an toàn để khởi động thêm livestream "
            f"(trống {snapshot.available_bytes // MIB} MB, cần dự phòng "
            f"{snapshot.reserve_bytes // MIB} MB)."
        )
    return snapshot, required


def ensure_storage_capacity(data_root: Path) -> int:
    """Reject only a new session when StreamNexa's data volume is unsafe."""
    # Kiểm tra đúng volume chứa config/log trước spawn. Live đang chạy không bị dừng; chỉ phiên mới
    # bị từ chối để giữ 5 GB dự phòng.
    root = data_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(root).free
    if free_bytes <= MIN_DISK_RESERVE_BYTES:
        raise ResourceCapacityError(
            "Ổ lưu dữ liệu StreamNexa không còn đủ dung lượng an toàn để bắt đầu "
            f"livestream mới (trống {free_bytes // MIB} MB, cần chừa tối thiểu "
            f"{MIN_DISK_RESERVE_BYTES // MIB} MB)."
        )
    return free_bytes


class RotatingBinaryLog:
    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = STREAM_LOG_MAX_BYTES,
        backups: int = STREAM_LOG_BACKUPS,
        min_free_bytes: int = MIN_DISK_RESERVE_BYTES,
    ) -> None:
        self.path = path.resolve()
        self.max_bytes = max_bytes
        self.backups = backups
        self.min_free_bytes = min_free_bytes
        self.handle: BinaryIO | None = None
        self.size = 0
        self.bytes_until_disk_check = 0
        self._open()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("ab", buffering=0)
        self.size = self.path.stat().st_size

    def _close_handle(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def _rotate(self) -> None:
        self._close_handle()
        oldest = self.path.with_name(f"{self.path.name}.{self.backups}")
        oldest.unlink(missing_ok=True)
        for index in range(self.backups - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if source.exists():
                os.replace(source, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        self._open()

    def write(self, data: bytes) -> None:
        if self.handle is None:
            raise ValueError("Log writer đã đóng")
        if len(data) > MAX_LOG_LINE_BYTES:
            data = b"[TRUNCATED] " + data[-MAX_LOG_LINE_BYTES:]
        if self.bytes_until_disk_check <= 0:
            free = shutil.disk_usage(self.path.parent).free
            if free <= self.min_free_bytes:
                raise StoragePressureError(
                    f"Ổ đĩa chỉ còn {free // MIB} MB; đã ngừng ghi log kỹ thuật để bảo vệ livestream."
                )
            self.bytes_until_disk_check = 4 * MIB
        if self.size + len(data) > self.max_bytes:
            self._rotate()
        self.handle.write(data)
        self.size += len(data)
        self.bytes_until_disk_check -= len(data)

    def close(self) -> None:
        self._close_handle()


def _is_descendant(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def maintain_storage(data_root: Path, active_log_paths: Iterable[Path] = ()) -> StorageMaintenanceResult:
    root = data_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    active = {path.resolve() for path in active_log_paths}
    now = time.time()
    pressure_mode = shutil.disk_usage(root).free < DISK_WARNING_BYTES
    deleted_files = 0
    deleted_bytes = 0

    def remove_file(path: Path) -> bool:
        nonlocal deleted_files, deleted_bytes
        resolved = path.resolve()
        if resolved in active or not _is_descendant(resolved, root):
            return False
        try:
            size = resolved.stat().st_size
            resolved.unlink()
            deleted_files += 1
            deleted_bytes += size
            return True
        except OSError:
            return False

    log_dir = root / "logs"
    stream_logs: list[Path] = []
    if log_dir.is_dir():
        for path in log_dir.iterdir():
            if path.is_file() and STREAM_LOG_PATTERN.fullmatch(path.name):
                stream_logs.append(path)
        for path in stream_logs:
            try:
                # Empty ones are left from versions before 1.8 wrote one file per live.
                if path.stat().st_size == 0 or now - path.stat().st_mtime > RETENTION_SECONDS:
                    remove_file(path)
            except OSError:
                continue
        stream_logs = [path for path in stream_logs if path.exists()]
        total = sum(path.stat().st_size for path in stream_logs if path.exists())
        for path in sorted(stream_logs, key=lambda item: item.stat().st_mtime):
            if total <= STREAM_LOG_TOTAL_QUOTA_BYTES:
                break
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if remove_file(path):
                total -= size

    # (path, disposable-under-pressure). Crash dump và Chromium cache có thể
    # tái tạo; temp/video .part chỉ xóa khi thật sự cũ để tránh đụng file đang dùng.
    cleanup_roots: list[tuple[Path, bool]] = [
        (root / "temp", False),
        (root / "logs" / "crash-dumps", True),
        (root / "videos", False),
    ]
    chromium_root = root / "chromium"
    if chromium_root.is_dir():
        cleanup_roots.extend(
            (path, True) for path in chromium_root.rglob("*")
            if path.is_dir() and path.name.casefold() in {"cache", "code cache", "gpucache"}
        )
    for cleanup_root, disposable_under_pressure in cleanup_roots:
        if not cleanup_root.is_dir():
            continue
        for path in cleanup_root.rglob("*"):
            if not path.is_file():
                continue
            if cleanup_root == root / "videos" and path.suffix.casefold() != ".part":
                continue
            try:
                if (pressure_mode and disposable_under_pressure) or now - path.stat().st_mtime > RETENTION_SECONDS:
                    remove_file(path)
            except OSError:
                continue

    free = shutil.disk_usage(root).free
    return StorageMaintenanceResult(free, deleted_files, deleted_bytes)
