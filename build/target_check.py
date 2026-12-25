"""Packaged, isolated Windows acceptance check; never reads production state."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile

from backend.taskctl import task_is_owned
from build.compat_check import validate_package
from build.pe_compat import validate_pe_tree
from build import smoke_ui


def windows_identity() -> dict:
    version = sys.getwindowsversion()
    kernel = tuple(version.platform_version)
    family = "Windows Server 2012 R2" if kernel[:2] == (6, 3) and version.product_type != 1 else \
             "Windows 11" if kernel[:2] == (10, 0) and kernel[2] >= 22000 and version.product_type == 1 else \
             "Windows 10" if kernel[:2] == (10, 0) and version.product_type == 1 else "Other Windows"
    return {"family": family, "kernel": list(kernel), "productType": version.product_type,
            "pythonRuntime": sys.version.split()[0], "x64": sys.maxsize > 2**32}


def check(package: Path, installed: bool = False) -> dict:
    report = {"schemaVersion": 1, "checkedAtUtc": datetime.now(timezone.utc).isoformat(),
              "os": windows_identity(), "status": "failed", "checks": [],
              "notChecked": ["MSI install/uninstall/upgrade", "reboot/logon task launch", "long-duration external YouTube/Drive/Telegram"]}
    try:
        if report["os"]["family"] == "Other Windows" or not report["os"]["x64"]:
            raise RuntimeError("Use Windows Server 2012 R2 Desktop Experience or Windows 10/11 x64")
        metadata = json.loads((package / "build-metadata.json").read_text(encoding="utf-8"))
        report["productVersion"] = metadata["version"]
        report["checks"].append({"name": "native-package", "status": "running"})
        validate_package(package)
        report["checks"][-1]["status"] = "passed"
        report["pe"] = validate_pe_tree(package)
        report["checks"].append({"name": "legacy-static-PE", "status": "passed"})
        report["checks"].append({"name": "isolated-Qt-supervisor-engine-FFmpeg", "status": "running"})
        # Reuse the same executable acceptance gate on the target computer.
        # Explicit temporary data + random port are enforced inside this gate.
        original_argv = sys.argv
        original_root = smoke_ui.ROOT
        try:
            smoke_ui.ROOT = package
            sys.argv = [sys.argv[0], "--package", str(package)]
            smoke_ui.main()
        finally:
            sys.argv = original_argv
            smoke_ui.ROOT = original_root
        report["checks"][-1]["status"] = "passed"
        if installed:
            if not task_is_owned(package / "resources/supervisor/streamnexa-supervisor.exe"):
                raise RuntimeError("Installed engine task is absent, inaccessible or belongs to a different installation")
            report["checks"].append({"name": "installed-task-ownership", "status": "passed"})
        report["status"] = "passed"
    except Exception as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)[:1000]}
        for item in report["checks"]:
            if item["status"] == "running": item["status"] = "failed"
    return report


def main() -> int:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, default=Path(sys.executable).resolve().parents[2])
    parser.add_argument("--report", type=Path)
    parser.add_argument("--installed", action="store_true")
    parser.add_argument("--noninteractive", action="store_true")
    args = parser.parse_args()
    print("LiveSolis Windows check: isolated data only; production live sessions are not controlled.")
    report = check(args.package.resolve(), args.installed)
    destination = args.report or Path.home() / "Desktop" / ("LiveSolis-check-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json")
    if not destination.parent.is_dir():
        destination = Path(tempfile.gettempdir()) / destination.name
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"RESULT={report['status'].upper()}\nREPORT={destination}")
    if not args.noninteractive and sys.stdin is not None and sys.stdin.isatty():
        input("Press Enter to close...")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
