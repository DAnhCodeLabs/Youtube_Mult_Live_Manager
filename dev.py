"""Source-only setup and windowless launch. Nothing is installed into Windows.

`setup` runs on any CPython >= 3.10 (normally one of the project's own private
runtimes) and prepares everything inside this checkout:

* .runtime/backend-python312  pinned PSF CPython 3.12 (backend/build)
* .venv                       backend virtual environment based on that runtime
* .runtime/qt-python310       pinned PSF CPython 3.10 + PySide2 (UI)
* bin/                        pinned FFmpeg/FFprobe
* .runtime/cache/*            pip/Nuitka/NuGet/WiX caches
* .runtime/tools/wix          optional local WiX tool (setup --packaging, implies --dev)
* .runtime/setup-state.json   what the last complete setup installed

`check` is the fast question run.bat asks before every start: is that setup complete and does it
still match the checkout (after `git pull` too)? `setup --dev` adds the test/audit/build tools.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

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
IDLE_STATUSES = {"Ready", "Stopped", "Ended", "Error"}
SETUP_STATE = ROOT / ".runtime/setup-state.json"
SETUP_LOCK = ROOT / ".runtime/setup.lock"
AUTOSTART_STATE = ROOT / ".runtime/autostart.txt"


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


def run_elevated(executable: Path, arguments: list[str]) -> int | None:
    """Exit code of a command run as administrator; None when the user refused the Windows prompt."""
    from devtools.windows import shell_execute_elevated

    return shell_execute_elevated(executable, arguments, ROOT)


def setup_fingerprint(root: Path = ROOT) -> str:
    """Everything that decides what setup installs; a new product version alone does not count."""
    lines: list[str] = []
    for name in ("pyproject.toml", "requirements-ui.txt", "build/private_runtime.py", "build/private_ffmpeg.py"):
        for line in (root / name).read_text(encoding="utf-8").splitlines():
            text = line.strip()
            pinned = name.endswith((".toml", ".txt")) or text.startswith(("BACKEND =", "UI =", "VERSION =", "SHA256 ="))
            if text and pinned and not text.startswith(("#", "version =")):
                lines.append(text)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def missing_parts() -> list[str]:
    """Names of what a start still lacks; empty when the checkout is ready to run. Reads files only."""
    from build.private_runtime import UI as UI_RUNTIME

    parts = []
    if not venv_is_healthy():
        parts.append("Python backend")
    if not (UI_RUNTIME.pythonw.is_file()
            and (UI_RUNTIME.directory / "Lib/site-packages/PySide2/QtWidgets.pyd").is_file()):
        parts.append("Python UI / PySide2")
    if not all((BIN / name).is_file() and (BIN / name).stat().st_size for name in LEGACY_BIN):
        parts.append("FFmpeg")
    try:
        recorded = json.loads(SETUP_STATE.read_text(encoding="utf-8")).get("fingerprint")
    except (OSError, ValueError, AttributeError):
        recorded = None
    if recorded != setup_fingerprint():
        parts.append("libraries")
    return parts


@contextmanager
def setup_lock():
    """Two windows opened at once must not install over each other."""
    import msvcrt

    SETUP_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with SETUP_LOCK.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("Another StreamNexa setup window is still installing. Wait for it to finish.") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _step(number: int, text: str) -> None:
    print(f"[{number}/4] {text}", flush=True)


def setup(packaging: bool = False, developer: bool = False) -> None:
    if os.name != "nt" or sys.version_info < (3, 10) or sys.maxsize <= 2**32:
        raise RuntimeError("Setup requires Windows x64 and a CPython >= 3.10 bootstrap interpreter.")
    from build.private_runtime import BACKEND as BACKEND_RUNTIME, ensure_runtime, local_environment

    with setup_lock():
        # An interrupted setup leaves no state behind, so the next start resumes it.
        SETUP_STATE.unlink(missing_ok=True)
        environment = local_environment()
        _step(1, "Python 3.12 (engine)")
        base = ensure_runtime(BACKEND_RUNTIME)
        if not venv_is_healthy():
            # A venv whose base interpreter was removed or lives outside this
            # checkout cannot be repaired in place; rebuild it from the pinned runtime.
            _run([base, "-m", "venv", "--clear", VENV], environment)
        _run([BACKEND, "-c", "import sys; assert sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32"], environment)
        _step(2, "Python libraries")
        extras = "service,audit,build" if developer or packaging else "service"
        _run([BACKEND, "-m", "pip", "install", "--quiet", "--upgrade", "pip==26.3"], environment)
        _run([BACKEND, "-m", "pip", "install", "--quiet", "-e", f".[{extras}]"],
             {**environment, "PYTHONWARNINGS": "ignore"})  # setuptools' notice about editable installs
        _step(3, "Python 3.10 + Qt 5 (interface)")
        _run([BACKEND, "-m", "build.prepare_ui_runtime"], environment)
        _step(4, "FFmpeg")
        migrate_legacy_layout()
        _run([BACKEND, "-m", "build.private_ffmpeg"], environment)
        if packaging:
            install_local_wix(environment)
        temporary = SETUP_STATE.with_suffix(".tmp")
        temporary.write_text(json.dumps({"fingerprint": setup_fingerprint()}), encoding="utf-8")
        os.replace(temporary, SETUP_STATE)
    remaining = missing_parts()
    if remaining:
        raise RuntimeError("Still missing after setup: " + ", ".join(remaining))
    print("DEV_READY: open run.bat. Every runtime and cache lives inside this project; nothing was installed into Windows.")


def enable_autostart() -> str:
    """Register the engine to start with Windows (one administrator prompt). Never blocks the app.

    Asked once, by run.bat right after a first installation: a live interrupted by a reboot can only
    be made up when something starts the engine again. A refusal is remembered.
    """
    if AUTOSTART_STATE.is_file():
        return "already answered"
    AUTOSTART_STATE.parent.mkdir(parents=True, exist_ok=True)
    print("Starting the engine with Windows, so lives continue after a reboot (administrator permission needed)...", flush=True)
    try:
        code = run_elevated(BACKEND.with_name("pythonw.exe"), ["-m", "devtools.background", "install"])
    except OSError as exc:
        return f"failed ({exc})"
    if code is None:
        AUTOSTART_STATE.write_text("declined", encoding="utf-8")
        return "declined"
    if code:
        return f"failed (code {code})"
    AUTOSTART_STATE.write_text("installed", encoding="utf-8")
    # The task is starting its engine: wait for it, or the app would start a second one meanwhile.
    deadline = time.monotonic() + 30
    while not engine_listening() and time.monotonic() < deadline:
        time.sleep(0.25)
    return "installed"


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


def replace_idle_engine(revision: str | None = None, port: int = DEV_PORT, token_file: Path | None = None) -> str:
    """After `git pull` the running engine still has the old code; let an idle one exit.

    Whatever starts engines (the app or the Windows task) then starts the new code. An engine with a
    live, an armed schedule or a download is never touched, and nor is one that cannot be asked.
    """
    import socket

    if not engine_listening(port):
        return "not running"
    try:
        if revision is None:
            from backend.daemon import SOURCE_REVISION as revision
        token = (token_file or DATA / "engine.token").read_text(encoding="utf-8").strip()
        with socket.create_connection(("127.0.0.1", port), timeout=3) as connection, connection.makefile("rwb") as channel:
            def send(message: dict) -> None:
                channel.write((json.dumps(message) + "\n").encode("utf-8"))
                channel.flush()

            send({"type": "hello", "token": token})
            received: dict[str, dict] = {}
            while not {"ready", "state", "drive-job-state"} <= received.keys():
                message = json.loads(channel.readline())
                if "event" not in message:
                    return "unavailable"
                received[message["event"]] = message["payload"]
            if received["ready"].get("sourceRevision") == revision:
                return "current"
            if not received["ready"].get("allowShutdown"):
                return "unavailable"
            streams = received["state"]["streams"]
            if received["drive-job-state"]["jobs"] or any(item["status"] not in IDLE_STATUSES for item in streams):
                return "busy"
            send({"id": 1, "command": "shutdown-engine"})
            while (message := json.loads(channel.readline())).get("id") != 1:
                pass
            if not message.get("ok"):
                return "busy"
    except (OSError, ValueError, KeyError, TypeError):
        return "unavailable"
    deadline = time.monotonic() + 20
    while engine_listening(port) and time.monotonic() < deadline:
        time.sleep(0.2)
    return "replaced"


def launch(arguments: list[str]) -> int:
    migrate_legacy_layout()
    if not all(path.is_file() for path in (UI, BACKEND.with_name("pythonw.exe"), BIN / "ffmpeg.exe", BIN / "ffprobe.exe")):
        raise RuntimeError("Missing development runtime. Run: run.bat (it repairs the project-local runtime).")
    if not arguments and not os.environ.get("STREAMNEXA_ENGINE_PORT") and not os.environ.get("STREAMNEXA_DATA_ROOT"):
        if replace_idle_engine() == "replaced" and AUTOSTART_STATE.is_file() and \
                AUTOSTART_STATE.read_text(encoding="utf-8") == "installed":
            # The Windows task restarts it within seconds; do not race it with a second engine.
            deadline = time.monotonic() + 15
            while not engine_listening() and time.monotonic() < deadline:
                time.sleep(0.25)
    # Remain a windowless error-reporting parent. The BAT exits immediately;
    # closing the UI disconnects only its client and never kills the engine.
    return subprocess.run([str(UI), "-m", "streamnexa_ui", *arguments], cwd=ROOT,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          env={**project_environment(), "PYTHONUTF8": "1"}).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("setup", "check", "autostart", "launch"))
    args, remainder = parser.parse_known_args()
    try:
        sys.path.insert(0, str(ROOT))
        if args.command == "check":
            remaining = missing_parts()
            if remaining:
                print("Need to install: " + ", ".join(remaining))
            return 1 if remaining else 0
        if args.command == "autostart":
            print(f"AUTOSTART: {enable_autostart()}. Change it with: "
                  ".venv\\Scripts\\python.exe -m devtools.background install|uninstall (administrator terminal)")
            return 0
        if args.command == "setup":
            unknown = [value for value in remainder if value not in {"--packaging", "--dev"}]
            if unknown:
                parser.error("setup accepts only --dev and --packaging")
            setup(packaging="--packaging" in remainder, developer="--dev" in remainder)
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
