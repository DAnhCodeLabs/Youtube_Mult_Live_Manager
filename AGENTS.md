# Codex repository guide

This file applies to the entire repository. It is the stable entry point for AI work; detailed facts live in `docs/ai-context/` and must not be duplicated here.

## Context-loading protocol

1. Read `docs/ai-context/README.md` first.
2. Run the read-only freshness check:
   `.venv\Scripts\python.exe docs/ai-context/check_map.py`
3. If the result is `CURRENT`, open only the map(s) selected by the routing table below, then inspect only the source files named by those maps and their direct callers/tests.
4. If the result is `STALE`, use the reported added/changed/removed files to perform an incremental audit. Update only affected maps, run `.venv\Scripts\python.exe docs/ai-context/validate-map.py` to validate paths and static contracts, run proportionate tests, then refresh the manifest with:
   `.venv\Scripts\python.exe docs/ai-context/check_map.py --update-manifest`
5. Perform a full-system audit only when the map/manifest is missing, the checker cannot establish a baseline, or a fundamental boundary changes (process topology, engine protocol, persistence model, primary entry point, packaging/deployment model, or a broad cross-layer refactor).

Checker exit codes: `0` = `ARCHITECTURE_MAP_CURRENT`; `2` = `ARCHITECTURE_MAP_STALE`; `3` = missing/invalid manifest or incomplete map set. `CURRENT` confirms the tracked source fingerprint, not semantic correctness of documentation. Documentation-only edits require `validate-map.py`; do not renew a source baseline just to change its date. Validation parses source without importing application code. Read `AUDIT-WORKFLOW.md` for coverage limits before adding a new source root or file type.

If the backend venv has not been prepared, these standard-library maintenance tools can run with the project's private runtime (`.runtime\backend-python312\python.exe` or `.runtime\qt-python310\python.exe`) instead; no system Python is required or installed. Development starts through `run.bat` / `dev.py`; operational script logic is Python. Do not reintroduce PowerShell/VBScript launchers (run.bat uses PowerShell only for steps that precede Python: the download/unzip fallback without curl/tar and starting the KB2999226 installer). Native packaging remains explicit and is not part of ordinary development startup.

Do not rescan generated or operational content: `.venv/`, `node_modules/`, `.runtime/`, `dist/`, `dist-electron/`, `artifacts/`, `chromium/`, `data/` (development data root: config, keys, token, logs, videos), `bin/` (FFmpeg binaries), `temp/`, `*.egg-info/`, caches, binaries, or user data JSON. Never read or reproduce `engine.token`, stream keys, Telegram credentials, real logs, or video content unless the task explicitly requires a narrowly scoped diagnostic and the user authorizes it.

## Map routing

| Task area | Read first | Typical source scope |
|---|---|---|
| Product/process topology, boundaries, deployment | `SYSTEM-MAP.md` | Entry points named there |
| Python engine, scheduler, streaming, recovery | `MODULE-MAP.md`, `DATA-FLOW.md` | `backend/` plus matching `backend/tests/` |
| Qt desktop, forms, actions, theme | `MODULE-MAP.md`, `DATA-FLOW.md` | `streamnexa_ui/` plus matching `tests/` |
| UI transport/auth/reconnect/lifecycle | `DEPENDENCY-MAP.md`, `DATA-FLOW.md` | Qt client/bridge/runtime and daemon contract/tests |
| Storage/schema/config | `DATA-FLOW.md` | Store modules, `models.py`, recovery tests |
| Dependencies or integrations | `DEPENDENCY-MAP.md` | Manifests plus owning modules |
| Build, tests, release, MSI, WS2012R2 | `BUILD-TEST-MAP.md` | `pyproject.toml`, `requirements-ui.txt`, `dev.py`, `run.bat`, `manage.py`, `devtools/`, `build/` |
| Bug triage, reliability or security hardening | `VALIDATION.md` plus the relevant area map above | Current remediation evidence, affected owners and matching regression tests; distinguish historical reproductions from acceptance tests |
| Map maintenance/audit evidence | `AUDIT-WORKFLOW.md`, `VALIDATION.md` | Only changed paths reported by checker |

All paths above are relative to `docs/ai-context/`.

## Architectural invariants to protect

- Saving a stream configuration never starts or arms it; only an explicit Start command (`start`, or `batch-schedule` for the rows the operator confirmed) creates a session.
- The Python engine is UI-independent. Closing Qt must not stop schedules or FFmpeg.
- Qt is a native client with a fixed business-command allowlist and authenticated loopback protocol. Keep UI requests/launch outside the widget thread; callbacks and widget updates stay on the UI thread. UI imports no backend business modules.
- Streaming remains copy-only for video: accepted H.264 or H.265 (as enhanced RTMP `hvc1`) 8-bit `yuv420p`/`yuvj420p`, progressive CFR up to 60 FPS and 8K, with required AAC audio normalized by FFmpeg. Do not silently add video transcoding, scaling, FPS conversion, deinterlacing, rotation, or source-file mutation.
- Operator rule for every mode: the live on YouTube must last the intended length — the entered duration (timed), the video's length (once), the sum of the videos (playlist single pass) — within a few seconds, whatever happens (network loss, power loss, slow link). Completion is by media actually sent (timed lives also count slow airtime, below), interruptions are made up by playing longer, and the only stop before that is the live's recovery budget (`recoveryTimeoutSeconds`, default 30 min) as a last-resort breaker. Timed-loop sessions complete by cumulative FFmpeg media time plus connected time a slow link never repaid (`slow_airtime_us`; YouTube counts it, measured on the VPS 2026-12-24), so they end on time; single passes are never cut for slowness; their hard end is planned end + that budget, fixed across retries/restarts (there is no +50 s cut-off any more). Single-pass (`once`) sessions complete only on clean EOF plus all remaining source frames; recovery seeks to a keyframe using a bound source snapshot/cursor: the preceding one, or the following one when earlier replays would make the live more than 2 s too long (`balanced_resume_us`). There is no manual duration calibration and no hidden offset. Preserve the separate once recovery budget and durable terminal/activation fence; never count replay as new source progress or restart a completed activation.
- Playlists play one FFmpeg attempt per video: a hand-over is not a retry; its silence is made up by playing longer (a playlist single pass also moves its recovery cap by the gap); a failure resumes the same video at its real preceding keyframe (replay about a second; only a single pass balances accumulated replays as above, and failed reconnects never move the position); a playlist single pass ends only at the end of its last video. Speed protection never reconnects when the cause is the shared uplink or the machine, and its reconnects are bounded (one per machine at a time, cooldown, hourly budget, not near the end).
- Persist desired runtime intent before spawning FFmpeg. Recovery files never contain process handles; stream keys must be redacted from logs/journals.
- Runtime JSON writes remain atomic with bounded backup/recovery behavior. User videos are never removed by automatic storage maintenance.
- Packaged operation keeps code under Program Files and mutable data under `C:\ProgramData\StreamNexa` (the product is called LiveSolis; internal identifiers keep the first name on purpose); development uses the repository's `data/` folder as data root (same layout as ProgramData) and `bin/` for FFmpeg; `dev.py` moves a legacy flat checkout there once, never under a running engine. Packaged and development engine ports remain separated. Development writes nothing outside the checkout: tool/test/UI temp files go to `.runtime/tmp` via `local_environment()`/`confine_to_project`, caches to `.runtime/cache`, and the UI uses no QSettings/QFileDialog (both write the registry).
- Server 2012 R2 compatibility requires PySide2/Qt 5 and a separate UI Python 3.10 runtime. Backend/build Python stays 3.12; never downgrade it to satisfy UI dependencies. Ship app-local UCRT and preserve the resources layout. Do not introduce Qt 6/Electron/WebEngine or claim legacy-OS certification without target tests.
- Product version is centralized in `pyproject.toml`. Preserve Python verification, native/Qt smoke, MSI/ICE/checksum, source/browser exclusion and task-ownership gates.

When source code and a map disagree, source plus executable tests are authoritative. Mark uncertainty explicitly; never turn an inference into a fact. Update an existing map instead of creating parallel architecture documentation.
