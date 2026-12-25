"""Check packaged Qt/runtime invariants; this is not an actual legacy-OS test."""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from backend import taskctl


def validate_package(package: Path) -> None:
    metadata = json.loads((package / "build-metadata.json").read_text(encoding="utf-8"))
    if metadata["ui"] != "PySide2" or metadata["qt"] != "5.15.2" or metadata["pythonUi"] != "3.10.11":
        raise RuntimeError("Incorrect Qt/Python compatibility runtime")
    for directory in (package, *(package / "resources" / group for group in ("engine", "supervisor", "taskctl", "bin"))):
        for name in ("ucrtbase.dll", "api-ms-win-crt-runtime-l1-1-0.dll", "api-ms-win-crt-stdio-l1-1-0.dll"):
            if not (directory / name).is_file():
                raise RuntimeError(f"Missing UCRT: {directory / name}")
    if not list(package.rglob("Qt5Widgets.dll")) or not list(package.rglob("qwindows.dll")):
        raise RuntimeError("Qt Widgets/platform plugin missing")
    forbidden_extensions = {".py", ".pyc", ".pyo", ".ts", ".tsx", ".mjs", ".map", ".asar"}
    sensitive_names = {"engine.token", "streams.json", "runtime-state.json", "drive-jobs.json",
                       "telegram-settings.json", "duration-calibration.json", "batch-draft.json"}
    for file in package.rglob("*"):
        if file.is_file() and (file.name.lower().removesuffix(".bak") in sensitive_names or
                              file.suffix.lower() in forbidden_extensions or
                              any(name in file.name.lower() for name in ("electron", "webengine", "qt6core"))):
            raise RuntimeError(f"Unexpected source/browser payload: {file.relative_to(package)}")
    if not (package / "licenses").is_dir() or not list((package / "licenses").iterdir()):
        raise RuntimeError("Qt/Python license notices missing")
    supervisor = package / "resources/supervisor/streamnexa-supervisor.exe"
    definition = ET.fromstring(taskctl.build_task_xml(supervisor))
    namespace = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    if definition.attrib["version"] != "1.2" or not 1 <= int(definition.findtext(".//t:Count", namespaces=namespace)) <= 255:
        raise RuntimeError("Incorrect Scheduled Task schema")
    print("QT_COMPATIBILITY_GREEN: Qt 5, UCRT, source/browser exclusion, Task Scheduler XML")


if __name__ == "__main__":
    validate_package(Path(sys.argv[1]).resolve())
