from __future__ import annotations

import html
import ctypes
import logging
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


TASK_NAME = "StreamNexaEngine"
TASK_SCHEMA_VERSION = "1.2"
TASK_RESTART_COUNT = 255


def data_root() -> Path:
    configured = os.environ.get("ProgramData", "").strip()
    return Path(configured or Path(sys.executable).resolve().parent, "StreamNexa").resolve()


def configure_logging() -> logging.Logger:
    # Ghi log xoay vòng trong ProgramData, tuyệt đối không thay đổi tiêu chí fail-closed của MSI.
    log_dir = data_root() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_dir / "installer-taskctl.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=1,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    task_logger = logging.getLogger("streamnexa-taskctl")
    task_logger.handlers.clear()
    task_logger.setLevel(logging.INFO)
    task_logger.addHandler(handler)
    return task_logger


def hidden_run(args: list[str], *, check: bool = True, binary: bool = False) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        args,
        check=check,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=not binary,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def resource_root() -> Path:
    executable = Path(sys.executable).resolve()
    return executable.parent.parent


def build_task_xml(supervisor: Path) -> str:
    command = html.escape(str(supervisor))
    # Dùng contract Task Scheduler 1.2 tương thích ngược, SYSTEM được nhận diện chỉ bằng SID như XML
    # do Windows xuất. Không dùng `LogonType=ServiceAccount` vì đó là enum COM, không hợp lệ trong
    # XML; Command cũng không cần bọc quote vì nội dung element giữ nguyên khoảng trắng.
    xml = f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="{TASK_SCHEMA_VERSION}" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>StreamNexa resilient streaming engine</Description></RegistrationInfo>
  <Principals>
    <Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal>
  </Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <RestartOnFailure><Count>{TASK_RESTART_COUNT}</Count><Interval>PT1M</Interval></RestartOnFailure>
    <StartWhenAvailable>true</StartWhenAvailable>
  </Settings>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled></BootTrigger>
  </Triggers>
  <Actions Context="Author"><Exec><Command>{command}</Command></Exec></Actions>
</Task>'''
    # Fail tại build/runtime controller trước khi gọi schtasks nếu XML bị hỏng.
    ET.fromstring(xml)
    return xml


def task_is_owned(supervisor: Path) -> bool:
    result = hidden_run(["schtasks.exe", "/Query", "/TN", TASK_NAME, "/XML"], check=False, binary=True)
    if result.returncode != 0:
        return False
    try:
        root = ET.fromstring(result.stdout)
        actions = root.findall("./{*}Actions/{*}Exec")
        command = actions[0].findtext("{*}Command") if len(actions) == 1 else None
        arguments = actions[0].findtext("{*}Arguments") if len(actions) == 1 else None
        if not command or arguments or Path(command.strip('"')).resolve() != supervisor.resolve():
            raise ValueError("foreign task action")
    except (ET.ParseError, ValueError, OSError) as exc:
        raise OSError("Refusing to modify a Scheduled Task owned by another installation") from exc
    return True


def runtime_process_ids() -> list[int]:
    """Native process inventory; no command shell or command-line inspection."""
    if os.name != "nt":
        return []
    from ctypes import wintypes
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    result = []
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.name.casefold() in {"streamnexa-engine.exe", "streamnexa-supervisor.exe"}:
                result.append(entry.pid)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() not in {0, 18}:
            raise ctypes.WinError(ctypes.get_last_error())
        return result
    finally:
        kernel.CloseHandle(snapshot)


def stop_owned_processes(resources: Path) -> None:
    """Stop only verified executable paths, retaining a handle against PID reuse."""
    expected = {str((resources / group / executable).resolve()).casefold() for group, executable in (
        ("supervisor", "streamnexa-supervisor.exe"), ("engine", "streamnexa-engine.exe"))}
    if os.name != "nt":
        return
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    for pid in runtime_process_ids():
        handle = kernel.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, pid)
        if not handle:
            continue
        try:
            image = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(image))
            if kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)) and str(Path(image.value).resolve()).casefold() in expected:
                if not kernel.TerminateProcess(handle, 1):
                    raise OSError(ctypes.get_last_error(), "Could not stop owned runtime")
                if kernel.WaitForSingleObject(handle, 15_000) == 0x102:
                    raise OSError("Timed out stopping owned runtime")
        finally:
            kernel.CloseHandle(handle)


def install() -> int:
    supervisor = resource_root() / "supervisor" / "streamnexa-supervisor.exe"
    if not supervisor.is_file():
        raise FileNotFoundError(f"Supervisor missing: {supervisor}")
    owned = task_is_owned(supervisor)
    if owned:
        hidden_run(["schtasks.exe", "/End", "/TN", TASK_NAME], check=False)
        stop_owned_processes(resource_root())
    xml = build_task_xml(supervisor)
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".xml", encoding="utf-16", delete=False) as handle:
            handle.write(xml)
            temporary_path = handle.name
        command = ["schtasks.exe", "/Create", "/TN", TASK_NAME, "/XML", temporary_path]
        if owned:
            command.append("/F")
        hidden_run(command)
        hidden_run(["schtasks.exe", "/Run", "/TN", TASK_NAME])
        return 0
    finally:
        if temporary_path:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def uninstall() -> int:
    if not task_is_owned(resource_root() / "supervisor" / "streamnexa-supervisor.exe"):
        return 0
    hidden_run(["schtasks.exe", "/End", "/TN", TASK_NAME], check=False)
    stop_owned_processes(resource_root())
    hidden_run(["schtasks.exe", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
    return 0


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in {"install", "uninstall"}:
        return 64
    task_logger = configure_logging()
    try:
        action = sys.argv[1]
        task_logger.info("Task controller action=%s", action)
        result = install() if action == "install" else uninstall()
        task_logger.info("Task controller completed action=%s", action)
        return result
    except subprocess.CalledProcessError as exc:
        task_logger.error(
            "Scheduled Task command failed exit=%s stderr=%s stdout=%s",
            exc.returncode,
            (exc.stderr or "").strip()[-2000:],
            (exc.stdout or "").strip()[-2000:],
        )
        return 1
    except (OSError, subprocess.SubprocessError) as exc:
        task_logger.error("Task controller failed type=%s message=%s", type(exc).__name__, str(exc)[:2000])
        return 1
    finally:
        # MSI có thể rollback và xóa payload ngay sau khi process kết thúc.
        for handler in tuple(task_logger.handlers):
            handler.flush()
            handler.close()
            task_logger.removeHandler(handler)


if __name__ == "__main__":
    raise SystemExit(main())
