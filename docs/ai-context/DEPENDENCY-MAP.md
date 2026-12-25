# Dependency map

## Internal direction

```text
streamnexa_ui/__main__.py -> app.py -> dialogs.py / contract.py / theme.py
     -> runtime.py (paths and independent windowless launch only)
app.py -> bridge.py -> client.py -> authenticated backend daemon
backend/daemon.py -> engine.py -> manager.py / downloads.py / stores / telegram.py
manager.py -> models.py / media.py / single_pass.py / resource_guard.py / windows_job.py / stores
stores, telegram.py -> atomic_store.py -> file_security.py (Win32 advapi32)
daemon.py, supervisor.py -> file_security.py
engine.py -> single_pass.py / media.py (inspect-video)
supervisor.py -> native engine + resource_guard.py + telegram.py
taskctl.py -> supervisor through Windows Task Scheduler
```

Backend production modules do not import the UI or Qt. The UI does not import backend modules. Build and test tools may compose both sides. Version 1.5 adds single_pass.py and changes the owning backend modules for once mode; the unchanged-backend hash statement applies only to the historical 1.4 UI migration.

Source launch on Windows requires the backend venv's Python 3.12 pythonw.exe, not its console python.exe or the UI Python 3.10 runtime. runtime.py uses CREATE_NO_WINDOW plus CREATE_NEW_PROCESS_GROUP without DETACHED_PROCESS; stdio goes to DEVNULL and the backend lifetime is independent of UI exit. A missing pythonw is a runtime setup error rather than a silent console fallback.

Development tooling: build/private_runtime.py pins both PSF NuGet runtimes inside `.runtime/` and redirects pip/Nuitka/NuGet/dotnet/WiX caches there; dev.py launches private UI Python and prepares runtimes; devtools/background.py uses native Task Scheduler COM/XML and schtasks, while devtools/windows.py uses WinTrust/crypt32 and Python comtypes for Windows COM. backend/taskctl.py enumerates native processes with Toolhelp32 and still verifies executable paths through retained process handles. build/private_ffmpeg.py pins the FFmpeg 9.0.1 essentials build (GyanD/codexffmpeg GitHub release) by SHA-256 and installs it into bin/. No PowerShell/WSH process is invoked by the Python tooling (run.bat uses PowerShell's .NET classes only to download/unpack the first runtime where Windows lacks curl/tar); legacy action strings are compared only to recognize exact owned task definitions for migration.

## Manifest ownership

| Input | Versions / owner |
|---|---|
| `pyproject.toml` | Single product version (see the file); backend Python >=3.12; requests 2.34.2, certifi 2026.10.23, urllib3 2.8.0 |
| `requirements-ui.txt` | Separate UI Python 3.10; PySide2 5.15.2.1 and shiboken2 5.15.2.1; Widgets/Core/Gui/Network only |
| Python audit extra | pip-audit 2.10.1, msgpack >=1.2.3 |
| Python build extra | Nuitka 4.1.3, pefile 2024.8.26, Windows-only comtypes 1.5.0 |
| `build/prepare_ui_runtime.py` | PSF NuGet CPython 3.10.11, immutable SHA-256 and Authenticode check; private runtime with pip 26.3 |
| `build/metadata.py` | Reads product version from pyproject.toml; native build, UI metadata and MSI consume it |

No Node/npm, React, Electron, Vite, TypeScript, Tailwind or browser runtime is required by the active project. Retired source/dependencies/artifacts were archived outside the repository; historical audit documents retain the original context.

## Native/OS dependencies

Qt 5 Widgets DLLs and qwindows platform plugin are dynamically linked; Qt/Python license notices ship with the package. QML/Quick/WebEngine/browser payloads are excluded. Native builds explicitly select VS2022/v143 (`--msvc=14.3`); the build host stages the VS2022 14.44 x64 CRT app-locally. WiX 6.0.2 generates/validates MSI. Windows DPAPI, Job Objects, Task Scheduler and existing process APIs remain backend dependencies.

`build/legacy_ucrt.py` pins the SHA-256 of 41 Microsoft-signed downlevel UCRT 10.0.10240.16384 x64 DLLs from the installed Windows SDK unversioned Redist/ucrt/DLLs/x64 directory. `build/build_engine.py` requires those exact bytes and removes older staged bridge DLLs before copying; the profile accompanies UI, engine, supervisor, taskctl, checker and FFmpeg loader directories. `build/pe_compat.py` checks AMD64, non-bridge declared PE OS/subsystem <=6.3, and selected Windows-10-only hard imports. Only those 41 pinned bridge hashes are exempt from the PE version limit: their official headers declare 10.0 despite their downlevel purpose. No binary headers are modified. Static checks are deliberately incomplete API evidence; target execution is mandatory. Windows 10/11 use their system UCRT ([Microsoft deployment rules](https://learn.microsoft.com/en-us/cpp/windows/universal-crt-deployment?view=msvc-170)).

## External services

| Service | Protocol/direction | Owner |
|---|---|---|
| YouTube ingest | Outbound RTMPS; fixed base plus sensitive stream key | `backend/media.py`, `backend/manager.py` |
| YouTube ingest latency | TCP connect to `a.rtmps.youtube.com:443` every 30 s while the UI is open; nothing is sent | `streamnexa_ui/machine.py` |
| Public Google Drive file | HTTPS with connect/read timeout, disk guard and cancel; playlist link check uses `Range: bytes=0-0` | `backend/downloads.py`, `backend/drive_fetch.py`, `backend/engine.py` |
| Telegram Bot API | HTTPS; DPAPI settings, bounded notification retries | `backend/telegram.py`, `backend/daemon.py`, supervisor alerts |
| BotFather help | Fixed HTTPS URL opened in system browser on explicit click | `streamnexa_ui/app.py`; no embedded browser |

## Change rules

Protocol/command changes require checking daemon, engine router, `UI_COMMANDS`, client capabilities, app/dialog calls and contract tests. Model/schema changes require form/contract, stores and recovery tests. Qt/runtime changes require source and compiled UI smoke, Widgets/model/action tests, native package exclusion/UCRT checks and target-OS validation. A public Python package audit does not scan all bundled Qt/CPython C/C++ vulnerabilities. Never claim that a clean pip audit certifies legacy OS security.
