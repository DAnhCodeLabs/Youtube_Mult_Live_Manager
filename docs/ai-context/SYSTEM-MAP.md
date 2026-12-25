# System map

## Purpose and topology

LiveSolis is a Windows native desktop control plane for scheduled, finite and 24/7 YouTube livestreams. Version 1.8.0 uses **PySide2 / Qt 5 Widgets only**; on top of the single-pass (`once`) mode it has playlists (several local videos per live, which can be fetched from Google Drive links while the list is edited) slow-ingest speed protection and batch scheduling, all owned by the engine; the machine window measures the host inside the UI process. The independent Python backend owns all business state and FFmpeg processes.

```text
run.bat -> dev.py (Python launcher; installs missing parts first)
Qt Widgets desktop (streamnexa_ui/__main__.py -> app.py)
    -> bridge.py: bounded worker dispatch + UI-thread callbacks/mailbox
    -> client.py: authenticated NDJSON/TCP on loopback
    -> backend/daemon.py -> backend/engine.py
         -> manager.py -> media.py -> FFprobe / FFmpeg -> YouTube RTMPS
         -> downloads.py / Drive jobs / drive_fetch.py (playlist links) -> drive.google.com
         -> telegram.py -> api.telegram.org

Windows Scheduled Task -> native supervisor -> native engine
UI may close/reconnect without stopping schedules, downloads or livestreams.
```

## Processes and ownership

| Component | Entry/source | Ownership |
|---|---|---|
| Desktop UI | `streamnexa_ui/__main__.py`, `streamnexa_ui/app.py`, `streamnexa_ui/dialogs.py` | Native widgets, forms, confirmations, view state; no FFmpeg or durable business writes |
| Desktop transport | `streamnexa_ui/bridge.py`, `streamnexa_ui/client.py` | Bounded background requests, correlation, authentication, protocol/capability validation, reconnect |
| Desktop launch paths | `run.bat`, `dev.py`, `streamnexa_ui/runtime.py` | Source backend interpreter selection / packaged supervisor launch; never uses UI Python to run backend |
| Daemon | `backend/daemon.py` | Loopback authentication, fan-out/backpressure, heartbeat, operational journal, notifications |
| Application/domain | `backend/engine.py`, `backend/manager.py` | Commands, stores, scheduler, preflight, FFmpeg, media-clock completion, retry/recovery |
| Supervision | `backend/supervisor.py`, `backend/taskctl.py` | Packaged engine liveness and SYSTEM Scheduled Task |

The BAT is the sole requested shell entry and contains only bootstrap/launch forwarding. All application and operational logic is Python. Optional source supervision is devtools/background.py; the first installation offers its Scheduled Task once (administrator prompt), normal startup never touches it. WiX XML/TOML remain declarative configuration, and FFmpeg/Qt/Windows are external native dependencies.

## Deployment

| Mode | UI Python | Backend | Data root / port |
|---|---|---|---|
| Source | Private `.runtime/qt-python310/` CPython 3.10.11 + PySide2 5.15.2.1 | `.venv/Scripts/pythonw.exe` Python 3.12.10, venv built from the project-local `.runtime/backend-python312/` PSF runtime; independent windowless daemon | `data/` in the repository / 39767 (FFmpeg in `bin/`) |
| Packaged x64 | Nuitka standalone Qt executable, no installed Python needed | Separate Nuitka engine/supervisor/taskctl | ProgramData StreamNexa / 39765 |

`STREAMNEXA_DATA_ROOT` / `STREAMNEXA_ENGINE_PORT` and explicit UI CLI arguments provide isolated test overrides. The visible name (window, Telegram, MSI, `LiveSolis.exe`) changed; install folder, ProgramData folder, registry key, task name, `streamnexa*` modules and engine files, environment variables, lock name and encryption labels keep the first product name, because changing them would orphan data, keys or the task (`test_packaging.py` pins them). Program files install under `C:\Program Files\StreamNexa`; mutable production data stays under `C:\ProgramData\StreamNexa`. One Qt package replaces both former Electron packages. It targets Server 2012 R2 and Windows 10/11 through Qt 5 and app-local UCRT, but build-host checks do not certify those OS installations.

The packaged resource layout remains `resources/engine`, `resources/supervisor`, `resources/taskctl`, `resources/bin` and `resources/assets`, so backend path resolution and task actions are unchanged. The additional `resources/checker/LiveSolis-Check.exe` runs explicit isolated acceptance checks with temporary data/ports and writes a diagnostic JSON; it is not an application service. The source task remains checkout-namespaced; packaged task remains StreamNexaEngine with action-ownership checks.

## Trust and compatibility boundaries

- Qt is a native process with the user's OS permissions; there is no renderer/preload/Node/browser boundary. `UI_COMMANDS` in the bridge exposes exactly the 25 business commands and excludes daemon shutdown.
- Both clients and daemon use protocol 4, token authentication and loopback only. Qt never imports backend business modules. Stream keys may enter masked edit fields, but are not put into table cells, request logs or persistent UI logs. Telegram token stays masked and clears after successful save/close.
- Backend remains authoritative for validation, active-state restrictions, deletion safety, media admission and secrets. Config/Drive files and backups are sensitive; maps never read their live contents.
- Since 1.5.2 sensitive data files (and their `.bak`) carry a protected DACL (SYSTEM, Administrators, engine account, data-root owner); `engine.token` adds interactive read only when the engine runs as SYSTEM. The packaged SYSTEM supervisor replaces the legacy Users-write data-root ACL (root list-only, `videos/` modify, `logs/` read for interactive users). Client projections never contain a saved stream key; unauthenticated sockets are bounded (10 s hello, 16 pending).
- Single UI instance uses QLockFile plus a user-scoped QLocalServer endpoint exposing focus only. Windows named-pipe listen alone is not exclusive. Engine independence uses the existing OS-owned engine lock.
- Qt 6/PySide6 cannot target the legacy OS. PySide2 requires a separate Python <=3.10 runtime; it must not be installed into or downgrade backend Python 3.12. Qt 5 and Python 3.10 are legacy components; native-library/OS security and actual target validation remain deployment limitations.

## Protected invariants

Saving never starts/arms a stream; explicit Start or Save & activate activates it. Closing UI never stops engine/FFmpeg. H.264/H.265 video stays copy-only with existing AAC normalization, no source mutation/transcoding. Timed loops use cumulative media completion; interruptions are made up within the live's recovery budget (default 30 minutes), which is their only hard cap. Once uses source-frame cursors and verified clean EOF, with a separate cap of source duration plus configured recovery allowance from actual first launch (default 30 minutes; 1 minute–24 hours). Persist intent before spawn and a terminal marker before reporting once completion; atomic JSON/backups and stable UIDs remain. Automatic storage maintenance never deletes completed user videos.

Once recovery may replay the checkpoint/GOP seam; it never intentionally seeks forward past the cursor. EOF refers to the encoder output, not confirmation of YouTube broadcast lifecycle. The new client requires single-pass-playback-v1; an already-running older engine needs an operator maintenance restart/upgrade. Never stop active production services as part of feature validation.

No database server, YouTube Data API, OAuth Drive/folder support, clustering or infrastructure failover is introduced. Existing external-integration limits remain.
