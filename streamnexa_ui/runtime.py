from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .client import EngineClientError


# The product is called LiveSolis since 1.8.0. Data folder, task name, module and engine file names and the
# encryption labels keep the old name: changing them would orphan keys, schedules and settings.
PRODUCT_DATA_DIRECTORY = "StreamNexa"
DEV_DATA_DIR = "data"
DEV_BIN_DIR = "bin"


@dataclass(frozen=True)
class RuntimePaths:
    project: Path
    data: Path
    port: int
    packaged: bool

    @classmethod
    def discover(cls, project: Path | None = None, data: Path | None = None,
                 port: int | None = None) -> RuntimePaths:
        executable_root = Path(sys.executable).resolve().parent
        packaged = (executable_root / "resources/engine/streamnexa-engine.exe").is_file()
        root = (project or (executable_root if packaged else Path(__file__).resolve().parents[1])).resolve()
        override = os.environ.get("STREAMNEXA_DATA_ROOT")
        # Development mirrors the packaged layout: mutable data in <project>/data, FFmpeg in <project>/bin.
        default_data = Path(os.environ.get("ProgramData", "C:/ProgramData")) / PRODUCT_DATA_DIRECTORY if packaged else root / DEV_DATA_DIR
        data_root = (data or (Path(override) if override else default_data)).resolve()
        number = port if port is not None else int(os.environ.get("STREAMNEXA_ENGINE_PORT", "39765" if packaged else "39767"))
        if not 1024 <= number <= 65535:
            raise ValueError("Cổng Engine phải nằm trong khoảng 1024–65535.")
        return cls(root, data_root, number, packaged)

    def icon(self) -> Path:
        return self.project / ("resources/assets" if self.packaged else "build/assets") / "livesolis.ico"

    def version(self) -> str:
        if self.packaged:
            return str(json.loads((self.project / "build-metadata.json").read_text(encoding="utf-8"))["version"])
        match = re.search(r'^version\s*=\s*"([^"]+)"', (self.project / "pyproject.toml").read_text(encoding="utf-8"), re.M)
        return match[1] if match else "unknown"


def confine_to_project(paths: RuntimePaths) -> Path | None:
    """Development keeps every file it writes inside the checkout; returns the project temp dir.

    Temporary files (the Qt single-instance lock, the engine and any child process) go to
    <project>/.runtime/tmp. The packaged product keeps its Windows temp folder. Nothing in the UI
    uses QSettings or QFileDialog, which would write to the registry (see dialogs.VideoPicker).
    """
    if paths.packaged:
        return None
    temporary = paths.project / ".runtime" / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(temporary)
    import tempfile
    tempfile.tempdir = str(temporary)
    os.environ["STREAMNEXA_PROJECT_LOCAL"] = "1"
    return temporary


def project_local() -> bool:
    return os.environ.get("STREAMNEXA_PROJECT_LOCAL") == "1"


def ensure_engine(paths: RuntimePaths, timeout: float = 25.0) -> None:
    """Launch only an independent engine/supervisor; closing UI never stops it."""
    try:
        with socket.create_connection(("127.0.0.1", paths.port), timeout=0.4):
            return  # EngineClient must authenticate and validate the actual endpoint.
    except OSError:
        pass
    paths.data.mkdir(parents=True, exist_ok=True)
    if paths.packaged:
        command = [str(paths.project / "resources/supervisor/streamnexa-supervisor.exe")]
    else:
        # The Windows venv console launcher can spawn a base python.exe that
        # allocates its own console after the detached launcher starts. Use the
        # backend's windowless interpreter, never the Qt Python 3.10 runtime.
        interpreter = paths.project / (".venv/Scripts/pythonw.exe" if os.name == "nt" else ".venv/Scripts/python.exe")
        daemon = paths.project / "backend/daemon.py"
        ffmpeg = paths.project / DEV_BIN_DIR / "ffmpeg.exe"
        if not all(path.is_file() for path in (interpreter, daemon, ffmpeg)):
            raise EngineClientError("ENGINE_RUNTIME_MISSING", "Thiếu runtime backend hoặc bin/ffmpeg.exe. Hãy mở run.bat để sửa runtime.")
        command = [str(interpreter), str(daemon), "--config", str(paths.data / "streams.json"),
                   "--ffmpeg", str(ffmpeg), "--logs", str(paths.data / "logs"),
                   "--token-file", str(paths.data / "engine.token"), "--port", str(paths.port), "--allow-shutdown"]
    # CREATE_NO_WINDOW is ignored when combined with DETACHED_PROCESS. Separate
    # process lifetime does not require DETACHED_PROCESS on Windows; Popen owns
    # no kill-on-close handle and all standard handles are explicitly detached.
    flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
    child = subprocess.Popen(command, cwd=paths.project, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags,
                             env={**os.environ, "PYTHONUTF8": "1", "STREAMNEXA_DATA_ROOT": str(paths.data),
                                  "STREAMNEXA_ENGINE_PORT": str(paths.port)})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", paths.port), timeout=0.3):
                return
        except OSError:
            if child.poll() is not None and child.returncode:
                raise EngineClientError("ENGINE_START_FAILED", "Không khởi động được Engine. Kiểm tra runtime và quyền thư mục dữ liệu.")
        time.sleep(0.15)
    raise EngineClientError("BACKEND_TIMEOUT", "Engine chưa sẵn sàng trong thời gian cho phép.")
