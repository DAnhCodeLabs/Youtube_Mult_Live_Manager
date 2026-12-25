"""Machine measurements for the terminal window: native Windows calls only, no Qt, no child process.

Everything used exists on Windows Server 2012 R2. Each figure is optional: one that cannot be read is
None and never hides the others. The log holds figures and live names only (no key, link or address).
"""
from __future__ import annotations

import ctypes
import os
import shutil
import socket
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

SAMPLE_SECONDS = 2.0
PING_SECONDS = 30.0
PING_HOST = "a.rtmps.youtube.com"
LOG_BUSY_SECONDS = 10.0  # while FFmpeg runs
LOG_IDLE_SECONDS = 60.0
LOG_KEEP_DAYS = 14
LOG_PREFIX = "thong-so-may_"
GB = 1024 ** 3
MB = 1024 ** 2


@dataclass
class FfmpegUse:
    pid: int
    cpu: float | None  # percent of one core
    busiest_thread: float | None
    memory_mb: int | None


@dataclass
class Sample:
    at: datetime
    cpu: float | None = None
    cores: list[float] = field(default_factory=list)
    memory_total: int | None = None
    memory_free: int | None = None
    send_mbps: float | None = None
    receive_mbps: float | None = None
    segments: float | None = None  # TCP segments sent per second
    retransmit: float | None = None  # percent
    disk_free: int | None = None
    ping_ms: float | None = None
    ping_failed: bool = False
    ffmpeg: list[FfmpegUse] = field(default_factory=list)
    top: list[tuple[str, float]] = field(default_factory=list)  # name, percent of the whole machine


class _FileTime(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    def seconds(self) -> float:
        return ((self.high << 32) | self.low) / 1e7


class _Memory(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD),
                *[(name, ctypes.c_ulonglong) for name in ("total", "free", "page_total", "page_free", "virtual_total",
                                                          "virtual_free", "extended")]]


class _Core(ctypes.Structure):
    _fields_ = [("idle", ctypes.c_longlong), ("kernel", ctypes.c_longlong), ("user", ctypes.c_longlong),
                ("dpc", ctypes.c_longlong), ("interrupt", ctypes.c_longlong), ("interrupts", wintypes.ULONG)]


class _Process(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("name", wintypes.WCHAR * 260)]


class _Thread(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("tid", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("base", wintypes.LONG), ("delta", wintypes.LONG), ("flags", wintypes.DWORD)]


class _Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                *[(name, ctypes.c_size_t) for name in ("peak", "working", "a", "b", "c", "d", "pagefile", "peak_pagefile")]]


class _TcpStats(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in
                ("algorithm", "rto_min", "rto_max", "max_connections", "active", "passive", "failed", "resets",
                 "established", "received", "sent", "retransmitted", "errors", "resets_sent", "connections")]


class _Interface(ctypes.Structure):  # MIB_IF_ROW2
    _fields_ = [("luid", ctypes.c_ulonglong), ("index", wintypes.ULONG), ("guid", ctypes.c_byte * 16),
                ("alias", wintypes.WCHAR * 257), ("description", wintypes.WCHAR * 257),
                ("address_length", wintypes.ULONG), ("address", ctypes.c_byte * 32), ("permanent", ctypes.c_byte * 32),
                *[(name, wintypes.ULONG) for name in ("mtu", "type", "tunnel", "media", "physical", "access", "direction")],
                ("flags", ctypes.c_byte),
                *[(name, wintypes.ULONG) for name in ("operational", "admin", "connected")],
                ("network", ctypes.c_byte * 16), ("connection", wintypes.ULONG),
                *[(name, ctypes.c_ulonglong) for name in
                  ("send_speed", "receive_speed", "in_octets", "in_unicast", "in_other", "in_discards", "in_errors",
                   "in_unknown", "in_unicast_octets", "in_multicast_octets", "in_broadcast_octets", "out_octets",
                   "out_unicast", "out_other", "out_discards", "out_errors", "out_unicast_octets",
                   "out_multicast_octets", "out_broadcast_octets", "out_queue")]]


def _library(name: str) -> Any:
    return ctypes.WinDLL(name, use_last_error=True)


class WindowsProbe:
    """Raw cumulative counters; `MachineSampler` turns two readings into rates."""

    def __init__(self) -> None:
        self.kernel, self.ip, self.nt = _library("kernel32"), _library("iphlpapi"), ctypes.WinDLL("ntdll")
        for name in ("OpenProcess", "OpenThread"):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        self.kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        self.kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        for name in ("GetProcessTimes", "GetThreadTimes"):
            getattr(self.kernel, name).argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FileTime)] * 4
        self.kernel.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
        for name, structure in (("Process32FirstW", _Process), ("Process32NextW", _Process),
                                ("Thread32First", _Thread), ("Thread32Next", _Thread)):
            getattr(self.kernel, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(structure)]

    def memory(self) -> tuple[int, int]:
        status = _Memory()
        status.length = ctypes.sizeof(status)
        if not self.kernel.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        return status.total, status.free

    def cores(self) -> list[tuple[int, int]]:
        """(idle, total) per logical processor, in 100 ns units."""
        rows = (_Core * max(1, os.cpu_count() or 1))()
        used = wintypes.ULONG()
        if self.nt.NtQuerySystemInformation(8, rows, ctypes.sizeof(rows), ctypes.byref(used)):
            raise OSError("NtQuerySystemInformation")
        count = min(len(rows), used.value // ctypes.sizeof(_Core))
        return [(row.idle, row.kernel + row.user) for row in rows[:count]]  # kernel time includes idle

    def network(self) -> tuple[int, int, int]:
        """(interface, bytes sent, bytes received) of the adapter that leads to the Internet."""
        index = wintypes.DWORD()
        if self.ip.GetBestInterface(int.from_bytes(socket.inet_aton("8.8.8.8"), "little"), ctypes.byref(index)):
            raise OSError("GetBestInterface")
        row = _Interface()
        row.index = index.value
        if self.ip.GetIfEntry2(ctypes.byref(row)):
            raise OSError("GetIfEntry2")
        return index.value, row.out_octets, row.in_octets

    def adapter(self) -> tuple[str, int]:
        row = _Interface()
        row.index = self.network()[0]
        if self.ip.GetIfEntry2(ctypes.byref(row)):
            raise OSError("GetIfEntry2")
        return row.description, row.send_speed

    def tcp(self) -> tuple[int, int]:
        stats = _TcpStats()
        if self.ip.GetTcpStatistics(ctypes.byref(stats)):
            raise OSError("GetTcpStatistics")
        return stats.sent, stats.retransmitted

    def _snapshot(self, flags: int, structure: type, first: str, following: str, read) -> list[tuple]:
        handle = self.kernel.CreateToolhelp32Snapshot(flags, 0)
        if handle in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        found = []
        try:
            entry = structure()
            entry.size = ctypes.sizeof(entry)
            more = getattr(self.kernel, first)(handle, ctypes.byref(entry))
            while more:
                if item := read(entry):
                    found.append(item)
                more = getattr(self.kernel, following)(handle, ctypes.byref(entry))
        finally:
            self.kernel.CloseHandle(handle)
        return found

    def processes(self) -> dict[int, str]:
        return dict(self._snapshot(2, _Process, "Process32FirstW", "Process32NextW",
                                   lambda row: (row.pid, row.name) if row.pid else None))

    def threads(self, owners: set[int]) -> list[tuple[int, int]]:
        return self._snapshot(4, _Thread, "Thread32First", "Thread32Next",
                              lambda row: (row.pid, row.tid) if row.pid in owners else None)

    def _times(self, handle: int | None, reader: str) -> tuple[float, float] | None:
        """(created, CPU seconds); the creation time tells a reused id apart."""
        if not handle:
            return None
        parts = [_FileTime() for _ in range(4)]
        if not getattr(self.kernel, reader)(handle, *[ctypes.byref(part) for part in parts]):
            return None
        return parts[0].seconds(), parts[2].seconds() + parts[3].seconds()

    def process_use(self, pid: int, memory: bool = False) -> tuple[tuple[float, float] | None, int | None]:
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None, None
        try:
            size = None
            if memory:
                counters = _Counters()
                counters.cb = ctypes.sizeof(counters)
                if self.kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    size = counters.working
            return self._times(handle, "GetProcessTimes"), size
        finally:
            self.kernel.CloseHandle(handle)

    def thread_use(self, tid: int) -> tuple[float, float] | None:
        handle = self.kernel.OpenThread(0x0800, False, tid)  # THREAD_QUERY_LIMITED_INFORMATION
        try:
            return self._times(handle, "GetThreadTimes")
        finally:
            if handle:
                self.kernel.CloseHandle(handle)


def _percent(before: Any, now: Any, seconds: float) -> float | None:
    """CPU use of one process or thread between two (created, cpu) readings, in percent of one core."""
    if not before or not now or before[0] != now[0] or seconds <= 0:
        return None
    return max(0.0, 100 * (now[1] - before[1]) / seconds)


class MachineSampler:
    def __init__(self, data: Path, probe: Any = None, clock=time.monotonic) -> None:
        self.data, self.clock = data, clock
        self.probe = probe or WindowsProbe()
        self.previous: dict[str, tuple[float, Any]] = {}

    def _read(self, name: str, reader) -> tuple[float, Any, Any] | None:
        """(seconds since the last reading, last, now); None on the first reading or an error."""
        try:
            value, now = reader(), self.clock()
        except (OSError, AttributeError, ValueError):
            self.previous.pop(name, None)
            return None
        last = self.previous.get(name)
        self.previous[name] = (now, value)
        return (now - last[0], last[1], value) if last and now > last[0] else None

    def sample(self) -> Sample:
        result = Sample(datetime.now())
        try:
            result.memory_total, result.memory_free = self.probe.memory()
        except OSError:
            pass
        try:
            result.disk_free = shutil.disk_usage(self.data if self.data.exists() else self.data.anchor).free
        except OSError:
            pass
        if (cores := self._read("cores", self.probe.cores)) and len(cores[1]) == len(cores[2]):
            for (idle_before, total_before), (idle, total) in zip(cores[1], cores[2]):
                spent = total - total_before
                result.cores.append(max(0.0, min(100.0, 100 * (1 - (idle - idle_before) / spent))) if spent > 0 else 0.0)
            result.cpu = sum(result.cores) / len(result.cores) if result.cores else None
        if (network := self._read("network", self.probe.network)) and network[1][0] == network[2][0]:
            seconds, before, now = network
            result.send_mbps = max(0, now[1] - before[1]) * 8 / 1e6 / seconds
            result.receive_mbps = max(0, now[2] - before[2]) * 8 / 1e6 / seconds
        if tcp := self._read("tcp", self.probe.tcp):
            seconds, before, now = tcp
            sent, again = ((now[i] - before[i]) % 2 ** 32 for i in (0, 1))  # 32-bit counters wrap
            result.segments = sent / seconds
            result.retransmit = 100 * again / max(1, sent + again)
        self._processes(result)
        return result

    def _processes(self, result: Sample) -> None:
        def read() -> tuple[dict, dict, dict]:
            names = self.probe.processes()
            encoders = {pid for pid, name in names.items() if name.casefold() == "ffmpeg.exe"}
            uses = {pid: self.probe.process_use(pid, pid in encoders) for pid in names}
            threads = {(pid, tid): self.probe.thread_use(tid) for pid, tid in (self.probe.threads(encoders) if encoders else ())}
            return names, uses, threads
        reading = self._read("processes", read)
        if not reading:
            return
        seconds, (_names, before, threads_before), (names, uses, threads) = reading
        loads = {pid: _percent(before.get(pid, (None,))[0], uses[pid][0], seconds) for pid in names}
        for pid in sorted(pid for pid, name in names.items() if name.casefold() == "ffmpeg.exe"):
            busy = [load for (owner, tid), use in threads.items() if owner == pid
                    and (load := _percent(threads_before.get((owner, tid)), use, seconds)) is not None]
            memory = uses[pid][1]
            result.ffmpeg.append(FfmpegUse(pid, loads[pid], max(busy, default=None), memory // MB if memory else None))
        processors = max(1, len(result.cores) or os.cpu_count() or 1)
        totals: dict[str, float] = {}
        for pid, load in loads.items():
            if load:
                totals[names[pid]] = totals.get(names[pid], 0.0) + load / processors
        result.top = sorted(((name.rsplit(".", 1)[0], load) for name, load in totals.items() if load >= 0.5),
                            key=lambda item: -item[1])[:4]


def ping(host: str = PING_HOST, port: int = 443, timeout: float = 3.0) -> float | None:
    """TCP connection time to YouTube's ingest in ms; connects and closes, sends nothing."""
    try:
        address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        started = time.perf_counter()
        with socket.create_connection(address, timeout=timeout):
            return (time.perf_counter() - started) * 1_000
    except OSError:
        return None


def machine_facts(probe: Any = None) -> list[str]:
    """What the machine is, once per log file and at the top of the window."""
    facts = []
    try:
        import winreg

        def registry(path: str, name: str) -> str:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                return str(winreg.QueryValueEx(key, name)[0]).strip()
        product = registry(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "ProductName")
        build = sys.getwindowsversion().build
        if build >= 22000:
            product = product.replace("Windows 10", "Windows 11")  # Windows 11 still names itself 10 here
        facts.append(f"{product} (build {build})")
        processor = registry(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
        facts.append(f"{processor} · {os.cpu_count()} luồng")
    except (ImportError, OSError):
        pass
    try:
        description, speed = (probe or WindowsProbe()).adapter()
        facts.append(f"{description} · {speed / 1e6:.0f} Mbps")
    except (OSError, AttributeError):
        pass
    return facts


def warnings(sample: Sample, lives: list[dict]) -> list[str]:
    """Plain-language reasons a live may suffer right now; empty when nothing stands out."""
    found = []
    if sample.cpu is not None and sample.cpu >= 85:
        found.append("CPU máy gần đầy")
    if any((item.busiest_thread or 0) >= 90 for item in sample.ffmpeg):
        found.append("FFmpeg dùng hết một nhân CPU")
    if sample.memory_total and sample.memory_free is not None and sample.memory_free < 0.15 * sample.memory_total:
        found.append("RAM còn ít")
    if sample.disk_free is not None and sample.disk_free < 10 * GB:
        found.append("Ổ đĩa sắp đầy")
    if (sample.segments or 0) >= 100 and (sample.retransmit or 0) >= 2:
        found.append("Mạng mất gói nhiều")
    if sample.ping_failed:
        found.append("Không kết nối được YouTube")
    slow = sum(1 for live in lives if live.get("slow") or (
        live.get("speed") is not None and live["speed"] < 0.97 and (live.get("lag") or 0) >= 2))
    if slow:
        found.append(f"{slow} live phát chậm")
    return found


def number(value: float | None, digits: int = 0, unit: str = "") -> str:
    return "?" if value is None else f"{value:.{digits}f}{unit}"


def log_line(sample: Sample, lives: list[dict]) -> str:
    parts = [f"{sample.at:%Y-%m-%d %H:%M:%S}", f"CPU={number(sample.cpu, 0, '%')}",
             "nhan=" + "/".join(f"{core:.0f}" for core in sample.cores),
             f"RAM_trong={number(None if sample.memory_free is None else sample.memory_free / GB, 1, 'GB')}",
             f"gui={number(sample.send_mbps, 1, 'Mbps')}", f"nhan_ve={number(sample.receive_mbps, 1, 'Mbps')}",
             f"goi_tcp={number(sample.segments, 0, '/s')}", f"gui_lai={number(sample.retransmit, 2, '%')}",
             f"youtube={'loi' if sample.ping_failed else number(sample.ping_ms, 0, 'ms')}",
             f"dia_trong={number(None if sample.disk_free is None else sample.disk_free / GB, 0, 'GB')}"]
    parts += [f"ffmpeg[{item.pid}]=cpu {number(item.cpu, 0, '%')} luong {number(item.busiest_thread, 0, '%')}" for item in sample.ffmpeg]
    parts += [f"live[{live['name']}]={number(live.get('speed'), 2, 'x')} cham {live.get('lag', 0):.0f}s "
              f"video {number(live.get('mbps'), 1, 'Mbps')}" for live in lives]
    if sample.top:
        parts.append("nang_nhat=" + ", ".join(f"{name} {load:.0f}%" for name, load in sample.top))
    if found := warnings(sample, lives):
        parts.append("CANH_BAO=" + "; ".join(found))
    return " | ".join(part.replace("\n", " ").replace("\r", " ") for part in parts)


def short_line(sample: Sample, lives: list[dict]) -> str:
    """The same record in one screen line; the file keeps every figure."""
    slowest = min((live["speed"] for live in lives if live.get("speed") is not None), default=None)
    text = (f"{sample.at:%H:%M:%S} CPU {number(sample.cpu, 0, '%'):<4} gửi {number(sample.send_mbps, 1):<6}"
            f"mất {number(sample.retransmit if (sample.segments or 0) >= 100 else 0.0, 1, '%')}")
    return text + (f" live {slowest:.2f}x" if slowest is not None else "")


class MachineLog:
    """One text file per day beside the engine's logs, kept for two weeks."""

    def __init__(self, folder: Path, facts: list[str]) -> None:
        self.folder, self.facts = folder, facts
        self.day = ""
        self.error = ""

    def write(self, sample: Sample, line: str) -> None:
        day = f"{sample.at:%Y%m%d}"
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            header = "" if day == self.day else "".join(f"# {fact}\n" for fact in self.facts)
            with (self.folder / f"{LOG_PREFIX}{day}.log").open("a", encoding="utf-8") as stream:
                stream.write(f"{header}{line}\n")
            if day != self.day:
                self.day = day
                self._remove_old()
            self.error = ""
        except OSError as exc:
            self.error = exc.strerror or type(exc).__name__

    def _remove_old(self) -> None:
        for path in sorted(self.folder.glob(f"{LOG_PREFIX}????????.log"))[:-LOG_KEEP_DAYS]:
            try:
                path.unlink()
            except OSError:
                pass


class MachineMonitor:
    """Background measuring and logging; the window only reads `latest` (never blocks the UI thread)."""

    def __init__(self, data: Path, *, network: bool = True, sampler: Any = None) -> None:
        self.data, self.network, self.sampler = data, network, sampler
        self.log = MachineLog(data / "logs", [])
        self.lives: list[dict] = []  # replaced as a whole by the UI thread
        self.latest: tuple[int, Sample] | None = None
        self.logged: tuple[int, str] | None = None  # newest record as shown on screen
        self.records: deque[str] = deque(maxlen=400)  # full lines, for copying
        self.failure = ""
        self.stopping = threading.Event()
        self.ping_result: tuple[float | None, bool] = (None, False)
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        targets = [self._measure] + ([self._ping] if self.network else [])
        self.threads = [threading.Thread(target=target, name=f"machine{target.__name__}", daemon=True) for target in targets]
        for thread in self.threads:
            thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self.threads:
            self.threads[0].join(2)  # the ping thread may be waiting for a reply; it is a daemon

    def _ping(self) -> None:
        while not self.stopping.is_set():
            value = ping()
            self.ping_result = (value, value is None)
            self.stopping.wait(PING_SECONDS)

    def _measure(self) -> None:
        try:
            sampler = self.sampler or MachineSampler(self.data)
            self.log.facts = machine_facts(getattr(sampler, "probe", None))
            sampler.sample()  # rates need a first reading
        except Exception as exc:
            self.failure = type(exc).__name__
            return
        count, last_log = 0, None
        while not self.stopping.wait(SAMPLE_SECONDS if count else 0.5):
            try:
                sample = sampler.sample()
                sample.ping_ms, sample.ping_failed = self.ping_result
                count += 1
                now = time.monotonic()
                if last_log is None or now - last_log >= (LOG_BUSY_SECONDS if sample.ffmpeg else LOG_IDLE_SECONDS):
                    last_log = now
                    line = log_line(sample, self.lives)
                    self.log.write(sample, line)
                    self.records.append(line)
                    self.logged = (count, short_line(sample, self.lives))
                self.latest = (count, sample)
                self.failure = ""
            except Exception as exc:  # one bad reading must not end the monitor
                count += 1
                self.failure = type(exc).__name__
