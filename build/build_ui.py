from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from build.build_engine import copy_ucrt, find_ucrt_directory, copy_msvc_runtime
from build.metadata import ROOT, get_version, project_metadata
from build.distribute import write_guide


def main() -> None:
    interpreter = ROOT / ".runtime/qt-python310/python.exe"
    if not interpreter.is_file():
        raise RuntimeError("Run python manage.py prepare-ui first")
    nuitka = next(value for value in project_metadata()["optional-dependencies"]["build"] if value.startswith("Nuitka=="))
    subprocess.run([str(ROOT / ".venv/Scripts/python.exe"), "-m", "pip", "--python", str(interpreter),
                    "install", nuitka, "ordered-set", "zstandard"], check=True)
    version = get_version()
    output = ROOT / "artifacts/qt-native"
    command = [str(interpreter), "-m", "nuitka", "--mode=standalone", "--msvc=14.3", "--enable-plugin=pyside2",
               "--include-qt-plugins=platforms,styles,iconengines,imageformats",
               "--nofollow-import-to=PySide2.QtWebEngine,PySide2.QtWebEngineWidgets,PySide2.QtQml,PySide2.QtQuick",
               "--assume-yes-for-downloads", "--remove-output", f"--output-dir={output}",
               "--output-filename=StreamNexa.exe", "--windows-console-mode=disable",
               "--company-name=StreamNexa", "--product-name=StreamNexa",
               f"--file-version={version}.0", f"--product-version={version}.0",
               f"--windows-icon-from-ico={ROOT / 'build/assets/streamnexa.ico'}",
               str(ROOT / "build/ui_entry.py")]
    subprocess.run(command, cwd=ROOT, check=True)
    executable = next(output.rglob("StreamNexa.exe"))
    destination = ROOT / "artifacts/package-qt/StreamNexa"
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(executable.parent, destination)
    resources = destination / "resources"
    for group in ("engine", "supervisor", "taskctl", "checker"):
        source = ROOT / "artifacts/runtime" / group
        if not source.is_dir():
            raise RuntimeError("Build the native backend runtimes first")
        shutil.copytree(source, resources / group)
    bin_dir = resources / "bin"
    bin_dir.mkdir(parents=True)
    ucrt = find_ucrt_directory()
    copy_ucrt(destination, ucrt)
    copy_msvc_runtime(destination)
    copy_ucrt(bin_dir, ucrt)
    copy_msvc_runtime(bin_dir)
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        shutil.copy2(ROOT / "bin" / name, bin_dir / name)
    assets = resources / "assets"
    assets.mkdir()
    shutil.copy2(ROOT / "build/assets/streamnexa.ico", assets / "streamnexa.ico")
    (destination / "build-metadata.json").write_text(json.dumps({"version": version, "ui": "PySide2", "qt": "5.15.2",
                   "pythonUi": "3.10.11", "pythonBackend": "3.12", "msvcToolset": "VS2022-v143-14.44",
                   "target": "Server 2012 R2 Desktop Experience and Windows 10/11 x64",
                   "targetOsValidation": "pending per-machine acceptance reports"}), encoding="utf-8")
    # Ship dynamically linked Qt/Python licensing material alongside the DLLs.
    licenses = destination / "licenses"
    licenses.mkdir(exist_ok=True)
    for relative in ("Lib/site-packages/PySide2-5.15.2.1.dist-info", "Lib/site-packages/shiboken2-5.15.2.1.dist-info"):
        info = interpreter.parent / relative
        for file in info.rglob("*LICENSE*"):
            if file.is_file():
                shutil.copy2(file, licenses / f"{info.name}-{file.name}")
    for name in ("LICENSE.txt", "LICENSE"):
        if (interpreter.parent / name).is_file():
            shutil.copy2(interpreter.parent / name, licenses / "Python-LICENSE.txt")
    write_guide(destination)
    print(f"QT_PACKAGE_READY: {destination}")


if __name__ == "__main__":
    main()
