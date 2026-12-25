"""Native window visibility probe, scoped to a smoke test's owned process tree."""
from __future__ import annotations

import ctypes
import socket
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path


class OwnedProcessHandles:
    """Hold handles to fixture children so cleanup cannot target a reused PID."""
    def __init__(self):
        self.handles = {}
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    def capture(self, pids):
        for pid in pids:
            if pid not in self.handles:
                handle = self.kernel.OpenProcess(0x100001, False, pid)
                if handle:
                    self.handles[pid] = handle

    def close(self):
        try:
            for handle in self.handles.values():
                if self.kernel.WaitForSingleObject(handle, 0) == 258:
                    if not self.kernel.TerminateProcess(handle, 1):
                        error = ctypes.get_last_error()
                        # A child that exits between the probe and TerminateProcess reports
                        # ACCESS_DENIED; that is the desired end state, not a failure.
                        if self.kernel.WaitForSingleObject(handle, 2000) != 0:
                            raise ctypes.WinError(error)
                    if self.kernel.WaitForSingleObject(handle, 8000) != 0:
                        raise RuntimeError("Owned fixture child did not exit")
        finally:
            for handle in self.handles.values(): self.kernel.CloseHandle(handle)
            self.handles.clear()


def listener_pid(port: int) -> int:
    """Resolve only a loopback listener; never inspect command lines or payloads."""
    class TcpRow(ctypes.Structure):
        _fields_ = [(name, wintypes.DWORD) for name in
                    ("state", "address", "port", "remote_address", "remote_port", "pid")]

    api = ctypes.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
    api.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                    wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    api.restype = wintypes.DWORD
    size = wintypes.DWORD()
    for _ in range(3):
        buffer = ctypes.create_string_buffer(max(size.value, 4))
        result = api(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0)
        if result == 122:  # ERROR_INSUFFICIENT_BUFFER: table changed or initial sizing.
            continue
        if result:
            raise ctypes.WinError(result)
        count = wintypes.DWORD.from_buffer(buffer).value
        rows = (TcpRow * count).from_buffer(buffer, ctypes.sizeof(wintypes.DWORD))
        matches = [row.pid for row in rows if socket.ntohs(row.port & 0xffff) == port
                   and row.address == int.from_bytes(socket.inet_aton("127.0.0.1"), "little")]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one isolated loopback listener on port {port}")
        return matches[0]
    raise RuntimeError("TCP owner table did not stabilize")


def has_console(pid: int) -> bool:
    """Probe from a separate windowless helper; never detach the caller's console."""
    helper = Path(sys.executable).with_name("pythonw.exe")
    code = """import ctypes, sys
k = ctypes.WinDLL('kernel32', use_last_error=True)
k.FreeConsole()
attached = k.AttachConsole(int(sys.argv[1]))
error = ctypes.get_last_error()
if attached:
    k.FreeConsole()
    raise SystemExit(1)
raise SystemExit(0 if error == 6 else 2)
"""
    result = subprocess.run([str(helper), "-c", code, str(pid)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW, timeout=8)
    if result.returncode not in {0, 1}:
        raise RuntimeError(f"Cannot establish console attachment for owned process {pid}")
    return result.returncode == 1


def wait_process_exit(pid: int, timeout: float = 8) -> bool:
    """Wait for an owned process to release file handles after shutdown ACK."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE only.
    if not handle:
        if ctypes.get_last_error() == 87:  # Process already exited.
            return True
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, max(0, round(timeout * 1000)))
        if result not in {0, 258}:
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 0
    finally:
        kernel.CloseHandle(handle)


def process_started(pid: int) -> int | None:
    """Creation time (FILETIME ticks); None when the process is gone or not ours to query."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION only.
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def process_tree(root_pid: int) -> set[int]:
    """The root and its living descendants.

    Windows keeps a dead parent's PID in its children and reuses that PID: a child older than its
    "parent" belongs to somebody else, and the smoke cleanup would terminate it.
    """
    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    edges = []
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            edges.append((entry.pid, entry.parent))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    owned = {root_pid}
    started: dict[int, int | None] = {}

    def born_after(pid: int, parent: int) -> bool:
        for item in (pid, parent):
            if item not in started:
                started[item] = process_started(item)
        return started[pid] is not None and started[parent] is not None and started[pid] >= started[parent]

    while True:
        expanded = owned | {pid for pid, parent in edges if parent in owned and pid not in owned and born_after(pid, parent)}
        if expanded == owned:
            return owned
        owned = expanded


def has_visible_main_window(root_pid: int) -> bool:
    owned = process_tree(root_pid)
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    found = False

    @callback_type
    def visit(hwnd, _parameter):
        nonlocal found
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in owned and user.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(200)
            user.GetWindowTextW(hwnd, title, len(title))
            if title.value.startswith("LiveSolis"):
                found = True
        return True
    user.EnumWindows(visit, 0)
    return found
