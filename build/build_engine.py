from __future__ import annotations

import shutil
import subprocess
import sys
import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = ROOT / "artifacts" / "native"
RUNTIME_ROOT = ROOT / "artifacts" / "runtime"
ICON = ROOT / "build" / "assets" / "streamnexa.ico"
from build.metadata import get_version
from build.legacy_ucrt import LEGACY_UCRT_HASHES

VERSION = get_version()


TARGETS = (
    (ROOT / "backend" / "daemon.py", "streamnexa-engine.exe", "engine", "StreamNexa streaming engine"),
    (ROOT / "backend" / "supervisor.py", "streamnexa-supervisor.exe", "supervisor", "StreamNexa engine supervisor"),
    (ROOT / "backend" / "taskctl.py", "streamnexa-taskctl.exe", "taskctl", "StreamNexa scheduled task controller"),
    (ROOT / "build" / "target_check.py", "StreamNexa-Check.exe", "checker", "StreamNexa isolated Windows acceptance check"),
)


def find_ucrt_directory() -> Path:
    # Dùng bộ UCRT app-local chính thức của Windows SDK và đặt cạnh từng EXE native, đúng quy tắc
    # tìm DLL của Windows loader.
    kits = Path("C:/Program Files (x86)/Windows Kits/10/Redist")
    candidates = [kits / "ucrt" / "DLLs" / "x64", *sorted(kits.glob("*/ucrt/DLLs/x64"), reverse=True)]
    for candidate in candidates:
        if all((candidate / name).is_file() and hashlib.sha256((candidate / name).read_bytes()).hexdigest() == digest
               for name, digest in LEGACY_UCRT_HASHES.items()):
            return candidate
    raise RuntimeError("Pinned Microsoft-signed SDK downlevel UCRT 10.0.10240.16384 x64 was not found")


def copy_ucrt(destination: Path, source: Path) -> None:
    if not destination.resolve().is_relative_to((ROOT / "artifacts").resolve()) or destination.resolve() == source.resolve():
        raise RuntimeError("UCRT staging must stay inside the generated artifacts directory")
    # Remove leftovers from a newer SDK, rather than mixing bridge generations.
    for dll in destination.glob("api-ms-win-*.dll"):
        dll.unlink()
    (destination / "ucrtbase.dll").unlink(missing_ok=True)
    for name in LEGACY_UCRT_HASHES:
        shutil.copy2(source / name, destination / name)


def find_msvc_runtime() -> Path:
    # VS 2026 drops the legacy target. Pin the installed VS 2022 v143 CRT,
    # rather than collecting unrelated newer runtimes from System32.
    base = Path("C:/Program Files (x86)/Microsoft Visual Studio/2022/BuildTools/VC/Redist/MSVC")
    for version in sorted(base.glob("14.44.*"), reverse=True):
        candidate = version / "x64/Microsoft.VC143.CRT"
        if all((candidate / name).is_file() for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")):
            return candidate
    raise RuntimeError("VS 2022 v143 14.44 app-local CRT is required for this legacy-target build")


def copy_msvc_runtime(destination: Path) -> None:
    for dll in find_msvc_runtime().glob("*.dll"):
        shutil.copy2(dll, destination / dll.name)


def build_target(source: Path, executable: str, destination_name: str, description: str, ucrt: Path) -> None:
    command = [
        sys.executable,
        "-m", "nuitka",
        "--mode=standalone",
        "--msvc=14.3",
        "--assume-yes-for-downloads",
        "--remove-output",
        f"--output-dir={NATIVE_ROOT}",
        f"--output-filename={executable}",
        "--windows-console-mode=force" if destination_name == "checker" else "--windows-console-mode=disable",
        "--company-name=StreamNexa",
        "--product-name=StreamNexa",
        f"--file-version={VERSION}.0",
        f"--product-version={VERSION}.0",
        f"--file-description={description}",
        "--copyright=Copyright 2026 StreamNexa",
        f"--windows-icon-from-ico={ICON}",
        str(source),
    ]
    subprocess.run(command, cwd=ROOT, check=True)
    matches = list(NATIVE_ROOT.rglob(executable))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {executable}, found {matches}")
    destination = RUNTIME_ROOT / destination_name
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(matches[0].parent, destination)
    copy_ucrt(destination, ucrt)
    copy_msvc_runtime(destination)
    if not (destination / executable).is_file():
        raise RuntimeError(f"Native runtime missing: {destination / executable}")


def main() -> None:
    if not ICON.is_file():
        raise RuntimeError("Run build:create-icon before build:engine")
    NATIVE_ROOT.mkdir(parents=True, exist_ok=True)
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    ucrt = find_ucrt_directory()
    ucrt_runtime = RUNTIME_ROOT / "ucrt"
    if ucrt_runtime.exists():
        shutil.rmtree(ucrt_runtime)
    ucrt_runtime.mkdir(parents=True)
    copy_ucrt(ucrt_runtime, ucrt)
    for target in TARGETS:
        build_target(*target, ucrt)
    print(f"Native runtime ready at {RUNTIME_ROOT}")


if __name__ == "__main__":
    main()
