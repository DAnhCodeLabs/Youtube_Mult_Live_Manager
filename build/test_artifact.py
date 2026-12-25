"""Optional existing MSI/native acceptance gate, without PowerShell or installation."""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import json

from backend.taskctl import build_task_xml
from build.compat_check import validate_package
from build.metadata import ROOT, get_version
from devtools.windows import msi_property, validate_task_xml
from build.pe_compat import validate_pe_tree


def check_msi(msi: Path, version: str) -> None:
    if msi_property(msi, "ProductVersion") != version or msi_property(msi, "ProductName") != "LiveSolis":
        raise RuntimeError("MSI metadata mismatch")
    expected = msi.with_suffix(".msi.sha256").read_text(encoding="utf-8-sig").split()[0].lower()
    with msi.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
            raise RuntimeError("MSI SHA256 mismatch")


def main() -> None:
    version = get_version()
    package = ROOT / "artifacts/package-qt/LiveSolis"
    msi = ROOT / f"artifacts/installer/LiveSolis-V{version}-Qt-x64.msi"
    check_msi(msi, version)
    validate_package(package)
    pe_report = validate_pe_tree(package)
    print("LEGACY_PE_STATIC_GREEN: " + json.dumps(pe_report))
    subprocess.run([sys.executable, "-m", "build.smoke_ui", "--package", str(package)], check=True)
    validate_task_xml(build_task_xml(package / "resources/supervisor/streamnexa-supervisor.exe"))
    reports = ROOT / "artifacts/validation"
    reports.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(package / "resources/checker/LiveSolis-Check.exe"), "--package", str(package),
                    "--report", str(reports / "build-host-target-check.json"), "--noninteractive"], check=True)
    # A unique owned temporary directory replaces destructive shared extraction.
    with tempfile.TemporaryDirectory(prefix="streamnexa-msi-image-") as temporary:
        image = Path(temporary) / "image"
        subprocess.run(["msiexec.exe", "/a", str(msi), "/qn", f"TARGETDIR={image}", "/l*v", str(Path(temporary) / "extract.log")],
                       check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        candidates = list(image.rglob("LiveSolis.exe"))
        if len(candidates) != 1:
            raise RuntimeError("Expected one extracted MSI app")
        validate_package(candidates[0].parent)
        subprocess.run([sys.executable, "-m", "build.smoke_ui", "--package", str(candidates[0].parent)], check=True)
    print("ARTIFACT_GATE_GREEN: metadata, SHA256, Qt/UCRT, COM schema, package and extracted MSI smoke")


if __name__ == "__main__":
    main()
