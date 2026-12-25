"""Python-only development/release commands. Run with the backend .venv Python."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from build.private_runtime import CACHE_ROOT, local_environment

ROOT = Path(__file__).resolve().parent
UI = ROOT / ".runtime/qt-python310/python.exe"


def run(*arguments: str | Path) -> None:
    subprocess.run([str(argument) for argument in arguments], cwd=ROOT, check=True)


def tests() -> None:
    run(sys.executable, "-m", "unittest", "discover", "-s", "backend/tests", "-v")
    run(sys.executable, "-m", "unittest", "tests.test_packaging", "tests.test_devtools", "-v")
    run(UI, "-m", "unittest", "tests.test_client", "tests.test_qt_ui", "tests.test_machine", "tests.test_batch_ui", "tests.test_excel", "-v")


def verify() -> None:
    run(sys.executable, "-m", "build.check_version")
    # pip-audit keeps its own vulnerability/HTTP cache; without --cache-dir it writes to the Windows profile.
    audit_cache = CACHE_ROOT / "pip-audit"
    run(sys.executable, "-m", "pip_audit", "--cache-dir", audit_cache)
    run(sys.executable, "-m", "pip", "check")
    # Both direct/transitive GUI distributions are explicitly listed and pinned.
    run(sys.executable, "-m", "pip_audit", "-r", "requirements-ui.txt", "--disable-pip", "--no-deps", "--cache-dir", audit_cache)
    tests()
    run(sys.executable, "-m", "build.smoke_ui")
    run(sys.executable, "-m", "build.smoke_ui", "--launcher")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare-ui", "run", "test", "check-version", "smoke", "verify", "build", "msi", "artifact", "release"))
    command = parser.parse_args().command
    # Every child tool (pip, Nuitka, WiX, dotnet) keeps its cache inside the project.
    os.environ.update(local_environment())
    if command == "prepare-ui":
        run(sys.executable, "-m", "build.prepare_ui_runtime")
    elif command == "run":
        run(UI.with_name("pythonw.exe"), "-m", "streamnexa_ui")
    elif command == "test":
        tests()
    elif command == "check-version":
        run(sys.executable, "-m", "build.check_version")
    elif command == "smoke":
        run(sys.executable, "-m", "build.smoke_ui")
    elif command == "verify":
        verify()
    elif command in {"build", "release"}:
        if command == "release":
            verify()
        run(sys.executable, "-m", "build.build_engine")
        run(sys.executable, "-m", "build.build_ui")
        if command == "release":
            run(sys.executable, "-m", "build.build_msi")
            run(sys.executable, "-m", "build.test_artifact")
            run(sys.executable, "-m", "build.distribute")
    elif command == "msi":
        run(sys.executable, "-m", "build.build_msi")
    elif command == "artifact":
        run(sys.executable, "-m", "build.test_artifact")


if __name__ == "__main__":
    main()
