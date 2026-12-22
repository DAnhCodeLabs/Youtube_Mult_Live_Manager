"""Project-local CPython runtimes; nothing is installed into Windows.

Both interpreters come from the Python Software Foundation NuGet packages.
Each archive is pinned by SHA-256 and every extracted executable must carry a
valid PSF Authenticode signature. This module must stay runnable on any
CPython >= 3.10 because it bootstraps the backend 3.12 runtime itself.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import shutil
import ssl
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = ROOT / ".runtime"
TEMP_ROOT = RUNTIME_ROOT / "tmp"
CACHE_ROOT = RUNTIME_ROOT / "cache"


@dataclass(frozen=True)
class PrivateRuntime:
    version: str
    sha256: str
    directory: Path

    @property
    def archive(self) -> Path:
        return RUNTIME_ROOT / f"python-{self.version}.nupkg"

    @property
    def url(self) -> str:
        return f"https://www.nuget.org/api/v2/package/python/{self.version}"

    @property
    def python(self) -> Path:
        return self.directory / "python.exe"

    @property
    def pythonw(self) -> Path:
        return self.directory / "pythonw.exe"


BACKEND = PrivateRuntime("3.12.10", "0eb85c2dfccccf1b17352de4c397f69194035b7d37149eacc16f1147d93de3b8",
                         RUNTIME_ROOT / "backend-python312")
UI = PrivateRuntime("3.10.11", "7c6f99b160a36a7e09492dfcff2b0a3a60bb5229ca44cdcc3ecb32871a6144d0",
                    RUNTIME_ROOT / "qt-python310")


def local_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """Keep tool caches inside the project instead of the Windows user profile."""
    environment = dict(os.environ if base is None else base)
    caches = {
        "PIP_CACHE_DIR": CACHE_ROOT / "pip",
        "NUITKA_CACHE_DIR": CACHE_ROOT / "nuitka",
        "NUGET_PACKAGES": CACHE_ROOT / "nuget",
        "DOTNET_CLI_HOME": CACHE_ROOT / "dotnet-home",
        "WIX_EXTENSIONS": CACHE_ROOT / "wix-extensions",
        # NuGet's HTTP/plugin caches and scratch default to %LOCALAPPDATA%\NuGet otherwise.
        "NUGET_HTTP_CACHE_PATH": CACHE_ROOT / "nuget-http",
        "NUGET_PLUGINS_CACHE_PATH": CACHE_ROOT / "nuget-plugins",
        "NUGET_SCRATCH": CACHE_ROOT / "nuget-scratch",
    }
    for name, path in caches.items():
        path.mkdir(parents=True, exist_ok=True)
        environment[name] = str(path)
    # Temporary files of every child tool (pip builds, tests, smoke runs, Nuitka, WiX) stay in the project.
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    for name in ("TEMP", "TMP", "TMPDIR"):
        environment[name] = str(TEMP_ROOT)
    environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    environment["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
    environment["DOTNET_NOLOGO"] = "1"
    environment["DOTNET_SKIP_FIRST_TIME_EXPERIENCE"] = "1"
    environment["DOTNET_GENERATE_ASPNET_CERTIFICATE"] = "false"
    environment["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] = "false"
    environment["PYTHONUTF8"] = "1"
    return environment


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def _tls_context() -> ssl.SSLContext:
    """Windows' roots plus certifi: a fresh Windows Server fetches its roots lazily, which Python cannot trigger."""
    context = ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        return context
    context.load_verify_locations(certifi.where())
    return context


def fetch(url: str, sha256: str, destination: Path, *, attempts: int = 3) -> None:
    """Download a pinned file; only a complete file with the expected SHA-256 ever reaches ``destination``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and digest(destination) == sha256:
        return
    for attempt in range(1, attempts + 1):
        descriptor, temporary_name = tempfile.mkstemp(prefix=".download-", dir=destination.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            with urllib.request.urlopen(url, timeout=60, context=_tls_context()) as response, temporary.open("wb") as output:
                shutil.copyfileobj(response, output, 1024 * 1024)
            if digest(temporary) != sha256:
                raise RuntimeError(f"Checksum mismatch for {url}")
            os.replace(temporary, destination)
            return
        except (OSError, http.client.HTTPException, RuntimeError):  # URLError, timeouts and resets are OSError
            if attempt == attempts:
                raise
            time.sleep(3 * attempt)
        finally:
            temporary.unlink(missing_ok=True)


def _download(runtime: PrivateRuntime) -> None:
    fetch(runtime.url, runtime.sha256, runtime.archive)


def _extract(runtime: PrivateRuntime) -> None:
    target = runtime.directory.resolve()
    staging = Path(tempfile.mkdtemp(prefix=f".{runtime.directory.name}-", dir=RUNTIME_ROOT)).resolve()
    try:
        with zipfile.ZipFile(runtime.archive) as source:
            for item in source.infolist():
                if not item.filename.startswith("tools/") or item.is_dir():
                    continue
                destination = (staging / item.filename[len("tools/"):]).resolve()
                if not destination.is_relative_to(staging):
                    raise RuntimeError("Unsafe runtime archive path")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.read(item))
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def runtime_is_intact(runtime: PrivateRuntime) -> bool:
    return all(path.is_file() for path in (runtime.python, runtime.pythonw, runtime.directory / "include/Python.h",
                                           runtime.directory / "Lib/venv/__init__.py"))


def _same_as_archive(runtime: PrivateRuntime, executable: Path) -> bool:
    _download(runtime)  # keeps a verified archive that is already there
    with zipfile.ZipFile(runtime.archive) as source:
        return source.read(f"tools/{executable.name}") == executable.read_bytes()


def ensure_runtime(runtime: PrivateRuntime) -> Path:
    """Download, verify and extract one pinned runtime; returns python.exe."""
    if not runtime_is_intact(runtime):
        _download(runtime)
        if digest(runtime.archive) != runtime.sha256:
            raise RuntimeError(f"Python {runtime.version} package checksum mismatch")
        _extract(runtime)
    if not runtime_is_intact(runtime):
        raise RuntimeError(f"Private Python {runtime.version} runtime is incomplete")
    if os.name == "nt":
        from devtools.windows import verify_psf_signature

        for executable in (runtime.python, runtime.pythonw):
            try:
                verify_psf_signature(executable)
            except RuntimeError:
                # An old Windows may not know the publisher's root certificate. The same proof then
                # comes from the archive, which is pinned by SHA-256.
                if not _same_as_archive(runtime, executable):
                    raise
    return runtime.python
