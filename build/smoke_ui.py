"""Real Qt/daemon integration with temporary data; never opens production state."""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from datetime import datetime, timedelta

from streamnexa_ui.client import EngineClient
from build.window_probe import has_visible_main_window, listener_pid, has_console, process_tree, wait_process_exit, OwnedProcessHandles

ROOT = Path(__file__).resolve().parents[1]


def available_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def terminate_owned(process: subprocess.Popen | None) -> None:
    if process is not None and process.poll() is None:
        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        process.wait(timeout=15)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--package", type=Path)
    parser.add_argument("--launcher", action="store_true", help="Exercise the actual run.bat -> Python launcher")
    args = parser.parse_args()
    package = args.package.resolve() if args.package else None
    if package and args.launcher:
        parser.error("--launcher tests the development BAT, not the packaged executable")
    app_command = [str(package / "LiveSolis.exe")] if package else [str(ROOT / ".runtime/qt-python310/python.exe"), "-m", "streamnexa_ui"]
    if args.launcher:
        # Absolute path: cmd.exe skips the current directory for bare names when
        # NoDefaultCurrentDirectoryInExePath is set (a common hardening policy).
        app_command = [str(Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/cmd.exe"), "/d", "/c", str(ROOT / "run.bat")]
    if package:
        engine_command = [str(package / "resources/supervisor/streamnexa-supervisor.exe")]
    else:
        engine_command = []
    with tempfile.TemporaryDirectory(prefix="streamnexa dev & kiểm tra ") as temporary:
        data = Path(temporary) / "data"
        data.mkdir()
        port = available_port()
        environment = {**os.environ, "STREAMNEXA_DATA_ROOT": str(data), "STREAMNEXA_ENGINE_PORT": str(port),
                       "YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""}
        engine = app = None
        cold_engine_pid = None
        owned = OwnedProcessHandles()
        client = EngineClient(data / "engine.token", port=port)
        try:
            if package:
                engine = subprocess.Popen(engine_command, cwd=ROOT, env=environment, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                client.start()
                if not client.wait_ready(25):
                    raise RuntimeError("Isolated engine did not authenticate")
            result = Path(temporary) / "result.json"
            app = subprocess.Popen([*app_command, "--data-root", str(data), "--port", str(port), "--smoke-result", str(result)],
                                   cwd=ROOT, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # Second launch must focus the first process, not start another UI/engine.
            deadline = time.monotonic() + 20
            while not result.with_suffix(".listening").is_file():
                if (app.poll() is not None and (app.returncode != 0 or not args.launcher)) or time.monotonic() > deadline:
                    detail = result.read_text(encoding="utf-8") if result.exists() else "no result"
                    if app.poll() is not None:
                        _out, error = app.communicate()
                        detail += f"; exit={app.returncode}; stderr={error.decode(errors='replace')[-1500:]}"
                    raise RuntimeError(f"UI did not start listening: {detail}")
                time.sleep(0.1)
            if not has_visible_main_window(app.pid):
                raise RuntimeError("UI started but its native main window is hidden")
            owned.capture(process_tree(app.pid))
            if not package:
                # Do not pre-start a daemon: exercise the actual Qt/pythonw ->
                # ensure_engine -> venv launcher -> base interpreter path.
                client.start()
                if not client.wait_ready(25):
                    raise RuntimeError("Cold-launched engine did not authenticate")
                candidate_pid = listener_pid(port)
                if candidate_pid not in process_tree(app.pid):
                    raise RuntimeError("Cold launch reused an engine outside the owned test tree")
                cold_engine_pid = candidate_pid
                owned.capture(process_tree(app.pid))
                if has_console(cold_engine_pid):
                    raise RuntimeError("Cold-launched backend is attached to a console")
            second = subprocess.run(app_command, cwd=ROOT, env=environment, timeout=15, capture_output=True)
            if second.returncode:
                raise RuntimeError("Second UI launch failed")
            if args.launcher:
                deadline = time.monotonic() + 45
                while not result.is_file():
                    if time.monotonic() > deadline:
                        raise RuntimeError("BAT-launched UI did not finish smoke")
                    time.sleep(.1)
                while has_visible_main_window(app.pid):
                    if time.monotonic() > deadline:
                        raise RuntimeError("BAT-launched UI did not close")
                    time.sleep(.1)
            stdout, stderr = app.communicate(timeout=45)
            if app.returncode or not result.is_file():
                raise RuntimeError(f"Qt smoke failed exit={app.returncode}: {stderr.decode(errors='replace')[-1200:]}")
            report = json.loads(result.read_text(encoding="utf-8"))
            if not report.get("ok") or report.get("pages") != 4 or report.get("focusRequests", 0) < 1:
                raise RuntimeError(f"Qt smoke assertions failed: {report}")
            if stderr.strip():
                raise RuntimeError(f"Unexpected Qt stderr: {stderr.decode(errors='replace')[-1200:]}")
            # Closing the UI must leave the same engine available to another client.
            if client.request("list", timeout=3) != {"streams": []}:
                raise RuntimeError("Unexpected synthetic engine state")
            if client.request("list-drive-jobs", timeout=3) != {"jobs": []}:
                raise RuntimeError("Unexpected synthetic Drive state")
            if not package and listener_pid(port) != cold_engine_pid:
                raise RuntimeError("UI close replaced or stopped its independent engine")
            # Exercise the installed engine's real inspection/schema/schedule and
            # durable Stop path, without publishing to an external ingest.
            ffmpeg = package / "resources/bin/ffmpeg.exe" if package else ROOT / "bin/ffmpeg.exe"
            video = Path(temporary) / "synthetic-once.mp4"
            subprocess.run([str(ffmpeg), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=2",
                            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", str(video)], check=True, capture_output=True, timeout=20)
            inspected = client.request("inspect-video", {"video": str(video)}, timeout=30)
            if inspected["frameCount"] != 50 or inspected["durationMs"] != 2000:
                raise RuntimeError("Native single-pass inspection failed")
            created = client.request("add", {"stream": {"name": "Synthetic once", "video": str(video), "streamKey": "SYNTHETIC_KEY",
                    "schedule": True, "startAt": (datetime.now() + timedelta(hours=1)).strftime("%d-%m-%Y %H:%M:%S"),
                    "duration": "00:00:00", "run247": False, "mode": "Copy", "bitrate": "20M", "playbackMode": "once"}}, timeout=30)
            stream_id = created["id"]
            if created["status"] != "Ready":
                raise RuntimeError("Save unexpectedly activated a single-pass session")
            client.request("start", {"id": stream_id, "playbackMode": "once"}, timeout=30)
            if client.request("list")["streams"][0]["status"] != "Waiting":
                raise RuntimeError("Native single-pass schedule failed")
            client.request("stop", {"id": stream_id})
            if client.request("list")["streams"][0]["status"] != "Stopped":
                raise RuntimeError("Native single-pass schedule Stop failed")
            client.request("delete", {"id": stream_id})
            print(f"QT_{'BAT_LAUNCHER' if args.launcher else 'NATIVE'}_SMOKE_GREEN: visible window, authentication, 4 pages, batch table, Excel import, single instance, UI-close independence, single-pass inspection/save/schedule/stop, playlist form/editor (Drive link paste) and network settings"
                  + (", cold engine start without console" if not package else ""))
        finally:
            # A source engine deliberately outlives the UI process. Shut down
            # only the authenticated isolated test endpoint, not a PID/image guess.
            if not package and client.ready:
                try:
                    client.request("shutdown-engine", timeout=3)
                except Exception:
                    pass  # Only the verified owned PID below may be used for fallback.
            client.close()
            terminate_owned(app)
            terminate_owned(engine)
            if cold_engine_pid is not None and not wait_process_exit(cold_engine_pid, timeout=5):
                subprocess.run(["taskkill.exe", "/PID", str(cold_engine_pid), "/T", "/F"], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if not wait_process_exit(cold_engine_pid):
                    raise RuntimeError("Owned cold-start engine did not exit during cleanup")
            owned.close()


if __name__ == "__main__":
    main()
