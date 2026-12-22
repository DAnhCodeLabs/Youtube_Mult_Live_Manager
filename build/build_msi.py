"""Preserved MSI/ICE/SHA-256 release gate, implemented in Python; opt-in only."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess

from build.metadata import ROOT, get_version
from build.private_runtime import CACHE_ROOT, local_environment

WIX_VERSION = "6.0.2"


def find_wix() -> Path:
    """Prefer the project-local tool (dev.py setup --packaging)."""
    # Only the project-local tool: a WiX installed in the user profile is never used.
    candidate = ROOT / ".runtime/tools/wix/wix.exe"
    if candidate.is_file():
        return candidate
    raise RuntimeError("WiX 6.0.2 is required: run .venv\\Scripts\\python.exe dev.py setup --packaging")


def main() -> None:
    version = get_version()
    package = ROOT / "artifacts/package-qt/StreamNexa"
    destination = ROOT / "artifacts/installer"
    wix = find_wix()
    environment = local_environment()
    # Extensions go to a project-local .wix folder (no --global user profile state).
    workspace = CACHE_ROOT / "wix"
    workspace.mkdir(parents=True, exist_ok=True)
    for relative in ("StreamNexa.exe", "resources/engine/streamnexa-engine.exe",
                     "resources/supervisor/streamnexa-supervisor.exe", "resources/taskctl/streamnexa-taskctl.exe"):
        if not (package / relative).is_file():
            raise RuntimeError(f"Missing MSI payload: {relative}")
    for directory in (package, *(package / "resources" / name for name in ("engine", "supervisor", "taskctl", "bin"))):
        for name in ("ucrtbase.dll", "api-ms-win-crt-runtime-l1-1-0.dll"):
            if not (directory / name).is_file():
                raise RuntimeError(f"Missing UCRT: {directory / name}")
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"StreamNexa-V{version}-Qt-x64.msi"
    for extension in ("Util", "UI"):
        subprocess.run([str(wix), "extension", "add", f"WixToolset.{extension}.wixext/{WIX_VERSION}"],
                       check=True, cwd=workspace, env=environment)
    subprocess.run([str(wix), "build", str(ROOT / "build/installer.wxs"), "-arch", "x64", "-d", f"ProductVersion={version}",
                    "-ext", f"WixToolset.Util.wixext/{WIX_VERSION}", "-ext", f"WixToolset.UI.wixext/{WIX_VERSION}",
                    "-bindpath", f"Payload={package}", "-intermediatefolder", str(destination / "obj-qt"), "-out", str(output)],
                   check=True, cwd=workspace, env=environment)
    subprocess.run([str(wix), "msi", "validate", str(output)], check=True, cwd=workspace, env=environment)
    with output.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    output.with_suffix(".msi.sha256").write_text(f"{digest}  {output.name}\n", encoding="utf-8")
    print(f"MSI_READY: {output}\nSHA256: {digest}")


if __name__ == "__main__":
    main()
