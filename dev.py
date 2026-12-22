"""Source-only setup and windowless launch. Nothing is installed into Windows.

`setup` runs on any CPython >= 3.10 (normally one of the project's own private
runtimes) and prepares everything inside this checkout:

* .runtime/backend-python312  pinned PSF CPython 3.12 (backend/build)
* .venv                       backend virtual environment based on that runtime
* .runtime/qt-python310       pinned PSF CPython 3.10 + PySide2 (UI)
* .runtime/cache/*            pip/Nuitka/NuGet/WiX caches
* .runtime/tools/wix          optional local WiX tool (setup --packaging)
"""
from __future__ import annotations

import argparse
import ctypes
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
BACKEND = VENV / "Scripts/python.exe"
UI = ROOT / ".runtime/qt-python310/pythonw.exe"
WIX_VERSION = "6.0.2"
WIX_DIRECTORY = ROOT / ".runtime/tools/wix"
DATA = ROOT / "data"
BIN = ROOT / "bin"
# Before 1.6.0 the source checkout kept data and FFmpeg at the project root.
LEGACY_DATA = ("streams.json", "streams.json.bak", "runtime-state.json", "runtime-state.json.bak",
               "drive-jobs.json", "drive-jobs.json.bak", "telegram-settings.json", "telegram-settings.json.bak",
               "duration-calibration.json", "duration-calibration.json.bak", "engine-settings.json",
               "engine-settings.json.bak", "engine.token", "engine.lock", "engine.heartbeat", "supervisor.lock",
               "logs", "videos")
LEGACY_BIN = ("ffmpeg.exe", "ffprobe.exe")
DEV_PORT = 39767


def _venv_home(venv: Path = VENV) -> Path | None:
    try:
        for line in (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "home":
                return Path(value.strip())
    except OSError:
        return None
    return None


def venv_is_healthy(venv: Path = VENV, expected_home: Path | None = None) -> bool:
    """A venv is only usable when its base interpreter still exists in the project."""
    from build.private_runtime import BACKEND as BACKEND_RUNTIME

    home = _venv_home(venv)
    expected = (expected_home or BACKEND_RUNTIME.directory).resolve()
    if home is None or not (venv / "Scripts/python.exe").is_file() or not (venv / "Scripts/pythonw.exe").is_file():
        return False
    try:
        return home.resolve() == expected and (home / "python.exe").is_file()
    except OSError:
        return False


def _run(arguments: list[str | Path], environment: dict[str, str]) -> None:
    subprocess.run([str(argument) for argument in arguments], cwd=ROOT, check=True, env=environment)


def setup(packaging: bool = False) -> None:
    if os.name != "nt" or sys.version_info < (3, 10) or sys.maxsize <= 2**32:
        raise RuntimeError("Setup requires Windows x64 and a CPython >= 3.10 bootstrap interpreter.")
    sys.path.insert(0, str(ROOT))
    from build.private_runtime import BACKEND as BACKEND_RUNTIME, ensure_runtime, local_environment

    environment = local_environment()
    base = ensure_runtime(BACKEND_RUNTIME)
    if not venv_is_healthy():
        # A venv whose base interpreter was removed or lives outside this
        # checkout cannot be repaired in place; rebuild it from the pinned runtime.
        _run([base, "-m", "venv", "--clear", VENV], environment)
    _run([BACKEND, "-c", "import sys; assert sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32"], environment)
    _run([BACKEND, "-m", "pip", "install", "--upgrade", "pip==26.3"], environment)
    _run([BACKEND, "-m", "pip", "install", "-e", ".[audit,build]"], environment)
    _run([BACKEND, "-m", "build.prepare_ui_runtime"], environment)
    if packaging:
        install_local_wix(environment)
    print("DEV_READY: open run.bat. Every runtime and cache lives inside this project; nothing was installed into Windows.")


def install_local_wix(environment: dict[str, str]) -> None:
    """Optional packaging tool, installed with --tool-path inside .runtime."""
    wix = WIX_DIRECTORY / "wix.exe"
    if wix.is_file():
        return
    WIX_DIRECTORY.mkdir(parents=True, exist_ok=True)
    _run(["dotnet", "tool", "install", "wix", "--version", WIX_VERSION, "--tool-path", WIX_DIRECTORY], environment)


def engine_listening(port: int = DEV_PORT) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def migrate_legacy_layout(root: Path = ROOT) -> list[str]:
    """Move a pre-1.6 flat checkout into data/ and bin/ once; never while an engine is running.

    Nothing is overwritten: an item already present in its new place is left alone.
    """
    moves = [(root / name, root / "data" / name) for name in LEGACY_DATA]
    moves += [(root / name, root / "bin" / name) for name in LEGACY_BIN]
    pending = [(source, target) for source, target in moves if source.exists() and not target.exists()]
    if not pending:
        return []
    if engine_listening():
        raise RuntimeError("Engine dev đang chạy với bố cục cũ. Hãy dừng engine rồi mở lại run.bat để chuyển dữ liệu sang data/ và bin/.")
    for source, target in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, target)
    return [source.name for source, _target in pending]


def project_environment() -> dict[str, str]:
    """Environment whose temporary/cache locations are all inside this checkout."""
    sys.path.insert(0, str(ROOT))
    from build.private_runtime import local_environment
    return local_environment()


def launch(arguments: list[str]) -> int:
    migrate_legacy_layout()
    if not all(path.is_file() for path in (UI, BACKEND.with_name("pythonw.exe"), BIN / "ffmpeg.exe", BIN / "ffprobe.exe")):
        raise RuntimeError("Missing development runtime. Run: run.bat (it repairs the project-local runtime).")
    # Remain a windowless error-reporting parent. The BAT exits immediately;
    # closing the UI disconnects only its client and never kills the engine.
    return subprocess.run([str(UI), "-m", "streamnexa_ui", *arguments], cwd=ROOT,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          env={**project_environment(), "PYTHONUTF8": "1"}).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("setup", "launch"))
    args, remainder = parser.parse_known_args()
    try:
        if args.command == "setup":
            unknown = [value for value in remainder if value != "--packaging"]
            if unknown:
                parser.error("setup accepts only --packaging")
            setup(packaging="--packaging" in remainder)
            return 0
        result = launch(remainder)
        if result:
            raise RuntimeError(f"StreamNexa exited with code {result}. Run .venv\\Scripts\\python.exe manage.py run for diagnostics.")
        return result
    except Exception as exc:
        if args.command == "launch" and os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, str(exc), "StreamNexa", 0x10)
        else:
            print(f"SETUP_FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
