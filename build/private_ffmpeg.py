"""Pinned FFmpeg/FFprobe for a source checkout, placed in <project>/bin.

A clone carries no binaries. Setup downloads the exact release the engine is tested with, checks
the archive and both executables by SHA-256 and replaces files only once everything is verified.
Working executables that are already there are kept, so a hand-picked build is never overwritten;
delete bin/ to move to a newly pinned version.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from build.private_runtime import ROOT, RUNTIME_ROOT, TEMP_ROOT, digest, fetch

VERSION = "9.0.1"
URL = f"https://github.com/GyanD/codexffmpeg/releases/download/{VERSION}/ffmpeg-{VERSION}-essentials_build.zip"
SHA256 = "fec81ae03971d9dd4be3ebe02e263bd2ec1d789483f931bdba5f5715e65da2e9"
EXECUTABLES = {
    "ffmpeg.exe": "72a489eccd008c2ec2c0a5856c5c75bc3d8bbfa90166c4566865c246445e6aa3",
    "ffprobe.exe": "19202b23c0043f15ad1b7bce2344f406fd52bd6efd8f995ce02e7392a1cec52f",
}
BIN = ROOT / "bin"


def runs(executable: Path) -> bool:
    if not executable.is_file():
        return False
    try:
        return subprocess.run([str(executable), "-hide_banner", "-version"], capture_output=True, timeout=60,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_ffmpeg(directory: Path = BIN) -> str:
    """Return "kept" or "installed"; raise when no working FFmpeg could be prepared."""
    if all(runs(directory / name) for name in EXECUTABLES):
        return "kept"
    archive = RUNTIME_ROOT / f"ffmpeg-{VERSION}.zip"
    fetch(URL, SHA256, archive)
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    directory.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, Path]] = []
    try:
        with zipfile.ZipFile(archive) as source:
            members = {Path(name).name: name for name in source.namelist() if "/bin/" in name}
            for name, expected in EXECUTABLES.items():
                # Stage beside the target: the final rename is then atomic on one volume.
                temporary = directory / f".{name}.new"
                staged.append((temporary, directory / name))
                with source.open(members[name]) as packed, temporary.open("wb") as output:
                    shutil.copyfileobj(packed, output, 1024 * 1024)
                if digest(temporary) != expected:
                    raise RuntimeError(f"{name} checksum mismatch")
        for temporary, target in staged:
            os.replace(temporary, target)
    finally:
        for temporary, _target in staged:
            temporary.unlink(missing_ok=True)
    if not all(runs(directory / name) for name in EXECUTABLES):
        raise RuntimeError("FFmpeg was installed but cannot run on this Windows. Install the pending Windows updates "
                           "(Universal C Runtime) and open run.bat again.")
    archive.unlink(missing_ok=True)  # 106 MB that is only needed once
    return "installed"


if __name__ == "__main__":
    print(f"FFMPEG_READY: {VERSION} {ensure_ffmpeg()}")
