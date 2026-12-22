"""Opt-in development Scheduled Task and restart loop, implemented in Python."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from backend.taskctl import build_task_xml, hidden_run
from backend.supervisor import acquire_single_instance
from backend.windows_job import ProcessJob

ROOT = Path(__file__).resolve().parents[1]


def task_name(root: Path) -> str:
    identity = str(root.resolve()).rstrip("\\/").lower()
    return "StreamNexaEngine-Dev-" + hashlib.sha256(identity.encode()).hexdigest()[:12]


def action(root: Path) -> tuple[Path, str]:
    return root / ".venv/Scripts/pythonw.exe", subprocess.list2cmdline(["-m", "devtools.background", "run", "--project-root", str(root)])


def task_xml(root: Path) -> str:
    executable, arguments = action(root)
    tree = ET.fromstring(build_task_xml(executable))
    namespace = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    execution = tree.find(f"{namespace}Actions/{namespace}Exec")
    ET.SubElement(execution, namespace + "Arguments").text = arguments
    ET.SubElement(execution, namespace + "WorkingDirectory").text = str(root)
    logon = ET.SubElement(tree.find(namespace + "Triggers"), namespace + "LogonTrigger")
    ET.SubElement(logon, namespace + "Enabled").text = "true"
    ET.register_namespace("", namespace[1:-1])
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(tree, encoding="unicode")


def assert_owned(xml: str | bytes, root: Path) -> None:
    tree = ET.fromstring(xml)
    executions = tree.findall("./{*}Actions/{*}Exec")
    if len(executions) != 1:
        raise RuntimeError("Refusing to modify a foreign Scheduled Task")
    command = executions[0].findtext("{*}Command") or ""
    arguments = executions[0].findtext("{*}Arguments") or ""
    working = executions[0].findtext("{*}WorkingDirectory")
    expected, expected_arguments = action(root)
    current = (Path(command.strip('"')).resolve() == expected.resolve() and arguments == expected_arguments
               and working is not None and Path(working).resolve() == root)
    # Exact legacy ownership is recognized only for migration, never executed.
    legacy_arguments = f'-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{root / "install-background-engine.ps1"}" -Action Run -ProjectRoot "{root}"'
    legacy = Path(command).name.lower() == "powershell.exe" and arguments == legacy_arguments
    if not (current or legacy):
        raise RuntimeError("Refusing to modify a Scheduled Task owned by another installation")


def query(name: str) -> str | bytes | None:
    # Enumeration distinguishes absence from COM access/transport errors, even
    # when dynamic IDispatch wraps GetTask failures as DISP_E_EXCEPTION.
    from comtypes.client import CreateObject
    service = CreateObject("Schedule.Service", dynamic=True)
    service.Connect()
    tasks = service.GetFolder("\\").GetTasks(1)  # Include hidden tasks.
    for index in range(1, tasks.Count + 1):
        task = tasks.Item[index]
        if task.Name.casefold() == name.casefold():
            return task.Xml
    return None


def control(command: str, root: Path) -> None:
    name = task_name(root)
    existing = query(name)
    if command == "status":
        if existing is None:
            print("NOT_INSTALLED")
        else:
            assert_owned(existing, root)
            print("INSTALLED_OWNED")
        return
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError("Run the explicit background install/uninstall command from an administrator terminal")
    if existing is not None:
        assert_owned(existing, root)
    legacy = query("StreamNexaEngine")
    if legacy is not None:
        try:
            assert_owned(legacy, root)
        except RuntimeError:
            pass  # Production/another installation is never modified.
        else:
            hidden_run(["schtasks.exe", "/End", "/TN", "StreamNexaEngine"], check=False)
            hidden_run(["schtasks.exe", "/Delete", "/TN", "StreamNexaEngine", "/F"])
    if command == "uninstall":
        if existing is not None:
            hidden_run(["schtasks.exe", "/End", "/TN", name], check=False)
            hidden_run(["schtasks.exe", "/Delete", "/TN", name, "/F"])
        return
    if not all(path.is_file() for path in (action(root)[0], root / "backend/daemon.py", root / "bin/ffmpeg.exe")):
        raise RuntimeError("Missing backend runtime; run dev.py setup first")
    (root / ".runtime/tmp").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="streamnexa-dev-task-", dir=root / ".runtime/tmp") as temporary:
        path = Path(temporary) / "task.xml"
        path.write_text(task_xml(root), encoding="utf-16")
        if existing is not None:
            hidden_run(["schtasks.exe", "/End", "/TN", name], check=False)
        hidden_run(["schtasks.exe", "/Create", "/TN", name, "/XML", str(path), *( ["/F"] if existing is not None else [])])
        hidden_run(["schtasks.exe", "/Run", "/TN", name])


def supervise(root: Path) -> None:
    data = root / "data"
    lock = acquire_single_instance(data)
    if lock is None:
        return
    job = ProcessJob()
    child = None
    try:
        while True:
            try:
                with socket.create_connection(("127.0.0.1", 39767), timeout=.5):
                    time.sleep(5)
                    continue  # Preserve an existing source engine, including active sessions.
            except OSError:
                pass
            if child is not None and child.poll() is None:
                time.sleep(1)
                continue
            child = subprocess.Popen([str(action(root)[0]), str(root / "backend/daemon.py"),
                "--config", str(data / "streams.json"), "--ffmpeg", str(root / "bin/ffmpeg.exe"),
                "--logs", str(data / "logs"), "--token-file", str(data / "engine.token"),
                "--port", "39767", "--allow-shutdown"], cwd=root, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                env={**os.environ, "PYTHONUTF8": "1", "TEMP": str(root / ".runtime/tmp"), "TMP": str(root / ".runtime/tmp")})
            job.assign(child.pid)
            time.sleep(1)
    finally:
        job.close()
        lock.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("install", "uninstall", "status", "run"))
    parser.add_argument("--project-root", type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.project_root.resolve()
    if args.command == "run":
        supervise(root)
    else:
        control(args.command, root)


if __name__ == "__main__":
    main()
