# Module map

## Backend domain and application layer

| Path | Responsibility | Direct collaborators | Primary tests |
|---|---|---|---|
| `backend/models.py` | `StreamConfig` persistence/API schema, `RuntimeStream`, status projection, date/duration/bitrate validation, stream-key charset (`STREAM_KEY_INVALID`: the key is an RTMP path segment) | stdlib only | `test_models.py` |
| `backend/media.py` | FFprobe parsing/sampling, hard copy-only compatibility rules, non-blocking keyframe/GOP advisories, immutable `StreamPlan`, FFmpeg argument construction | bundled ffprobe/FFmpeg | `test_media.py` |
| `backend/playlist.py` | Playlist pass order (sequential / shuffle that never repeats across a pass boundary), advance/loop, resume rewind (5 s, keyframe-safe) and end-of-video tolerance | stdlib; called by manager and session recovery | `test_playlist.py`, `test_live_playlist_speed.py` |
| `backend/single_pass.py` | Immutable source signature/frame timeline, bounded FFprobe metadata and preceding-keyframe resolution; refuses ambiguous or mismatched A/V endpoints | media types, FFprobe; called by manager and engine inspection | `backend/tests/test_single_pass.py` |
| `backend/manager.py` | Central stream aggregate/service and the serialized state machine: CRUD, preflight cache (per playlist video), start/stop, launch, playlist hand-over (immediate relaunch, skip unplayable video, nominal-end extension by the measured gap), `late_budget_seconds` (timed hard end = planned end + recovery budget), live/recovered confirmation on first accepted media, ingest failover on unreachable ingest, deadlines, retry/completion, scheduler. Composes the four mixins below | models, media, stores, resource guard, Windows Job Object, mixins | `test_manager.py`, `test_rtmp_recovery.py`, `test_live_e2e.py`, `test_session_recovery.py` |
| `backend/stream_monitor.py` | `FfmpegMonitorMixin`: FFmpeg progress/media clock and checkpoints, stderr redaction, pacing summaries (at most one a minute), progress watchdog, upload estimate and bandwidth warning | engine settings, live log | `test_manager.py`, `test_bandwidth.py`, `test_live_e2e.py` |
| `backend/speed_guard.py` | `SpeedGuardMixin`: slow-ingest protection layers 2–4 — per-attempt lag debt, diagnosis (shared uplink / busy machine / isolated connection), bounded auto-reconnect and backup-ingest escalation, CPU sampling (GetSystemTimes); layer 1 is `-readrate_catchup 1.10` in media.py | manager streams, engine settings, logs (category `speed`) | `test_speed_guard.py`, `test_live_playlist_speed.py` |
| `backend/resource_monitor.py` | `ResourceMonitorMixin`: engine-wide RAM/disk sampling, alerts, storage maintenance, telemetry | resource guard | `test_manager.py`, `test_resource_guard.py` |
| `backend/session_recovery.py` | `SessionRecoveryMixin`: persist/clear runtime intent and restore sessions after engine restart (reads `MAX_LATE_SECONDS` from manager at call time) | session store | `test_session_recovery.py`, `test_single_pass.py` |
| `backend/live_log.py` | `LiveLogMixin`: one readable, redacted file per live session (`<id>_<ascii-name>_<start>.log`): header with the videos, every operator line of that live, FFmpeg stderr, speed every 5 minutes, closing result block. Lines written before the file exists or while the disk refuses are kept (40) and written later | `RotatingBinaryLog` | `test_live_log.py` |
| `backend/stream_events.py` | `StreamEventsMixin`: state broadcasts, operator logs, lifecycle payloads, session summaries, startup log redaction | emit callback | `test_daemon.py`, `test_notifications.py` |
| `backend/stream_errors.py` | `BusinessError` (re-exported by manager), FFmpeg permanent-error markers and error classes (incl. unreachable ingest), secret/pacing patterns | none | `test_security_hardening.py`, `test_backup_ingest.py`, `test_recovery_faults.py` |
| `backend/engine.py` | Transport-independent command facade; composes `StreamManager`, Drive jobs/downloads, video library, Telegram | all application services below | `test_engine.py`, daemon/UI contract tests |
| `backend/daemon.py` | Authenticated NDJSON TCP transport, multi-client broadcast, event journaling, client backpressure, heartbeat, async/retrying/deduplicated Telegram notifications | `StreamingEngine`, notifications, operational journal | `test_daemon.py` |

Single-pass ownership: models defines playbackMode/recoveryTimeoutSeconds and source projections; manager binds SourceSnapshot, tracks unique source frames, persists terminal intent and retries Finalizing commits; engine owns inspect-video and durable Drive armed/handoff/activated transitions. Qt dialogs/contract/app expose three playback modes, asynchronous source duration, explicit save versus activation, progress/remaining/time tooltips and separate Drive Stop/cancel actions. Matching regression owners are `backend/tests/test_single_pass.py`, `backend/tests/test_notifications.py`, `tests/test_client.py`, `tests/test_qt_ui.py` and `build/smoke_ui.py`.

## Persistence and support services

| Path | Responsibility | Durable artifact/side effect | Primary tests |
|---|---|---|---|
| `backend/atomic_store.py` | Shared temp+fsync+replace JSON writer, validated `.bak`, stale-temp cleanup; protects temp and backup before secrets are written | Every store below | `test_security_hardening.py`, store tests |
| `backend/file_security.py` | Native Win32 DACL helpers: private data files, token, packaged data-root layout, SDDL diagnostics; fail-open | NTFS DACLs; no subprocess | `test_security_hardening.py` |
| `backend/secret_box.py` | Windows DPAPI (machine scope, per-purpose entropy) used for stream keys and the Telegram token | crypt32 | `test_security_hardening.py`, `test_telegram.py` |
| `backend/engine_settings.py` | Operator settings (declared upload Mbps, speed-guard mode auto/warn/off) and the per-session upload estimate | `engine-settings.json` | `test_bandwidth.py` |
| `backend/batch.py` | `BatchScheduler`: durable batch draft, row checks, key/time conflicts, peak forecast, background scheduling, Drive links of the table |
| `backend/config_store.py` | Atomic stream config load/save, legacy object/list compatibility, validated backup; stream keys sealed with DPAPI (`StreamKeyProtected`), plaintext migrated in primary and `.bak` | `streams.json`, `.bak` | `test_config_store.py` |
| `backend/session_store.py` | Atomic desired-state/session recovery journal | `runtime-state.json`, `.bak` | `test_session_recovery.py` |
| `backend/drive_fetch.py` | `DriveFetchQueue`: playlist Drive links fetched while the list is edited — link check, 2 parallel downloads with bounded retries, early header check of the first 8 MB, full inspection, disk-room check, cancel, reuse of an unchanged fetched file; `sweep_partials` at engine start | `videos/`; HTTPS Drive; `drive-fetch-state` events | `test_drive_fetch.py` (loopback `drive_lab.py`, real FFmpeg) |
| `backend/drive_job_store.py` | Atomic persistent Google Drive job queue; job stream keys sealed with DPAPI (`streamKeyProtected`) | `drive-jobs.json`, `.bak` | `test_engine.py` |
| `backend/telegram.py` | DPAPI credential store, Bot API client, setup/status/test/send service, one-time env migration | `telegram-settings.json`; HTTPS Bot API | `test_telegram.py` |
| `backend/downloads.py` | Public Drive URL validation, streaming download with timeouts/progress/cancel, `.part` cleanup, managed video listing/deletion | `videos/`; HTTPS Drive | `test_downloads.py` |
| `backend/notifications.py` | Converts lifecycle/operational payloads into operator-facing Telegram messages and dedupe keys | Pure formatting | `test_notifications.py` |
| `backend/operational_journal.py` | Whitelisted/redacted bounded JSONL audit trail independent of UI | `logs/operations.jsonl*` | `test_operational_journal.py` |
| `backend/resource_guard.py` | Windows memory sampling, admission control, disk guard/cleanup, bounded binary stream logs | Windows APIs and data-root cleanup | `test_resource_guard.py` |
| `backend/windows_job.py` | Kill-on-close Windows Job Object for owned FFmpeg children | Windows kernel handle | manager tests |
| `backend/instance_lock.py` | OS-owned exclusive engine lock per data root, released on close/crash | `engine.lock`; no business state or credentials | daemon tests |

## Supervision and installation

| Path | Responsibility | Notes/tests |
|---|---|---|
| `backend/supervisor.py` | Single-instance native supervisor; starts packaged engine, checks heartbeat/private bytes, restarts unhealthy engine, best-effort Telegram alert | `test_resource_guard.py`, `tests/test_packaging.py` |
| `backend/taskctl.py` | Creates/removes SYSTEM boot Scheduled Task via `schtasks.exe`; Task Scheduler schema 1.2 | `tests/test_packaging.py`, `build/compat_check.py` |
| `devtools/background.py` | Source/dev Scheduled Task (offered once by the first run.bat installation) ownership, XML, install/uninstall/status and Python restart loop on port 39767 | Operational source installation path; distinct from packaged `taskctl` |

## Qt desktop adapter

| Path | Responsibility |
|---|---|
| `streamnexa_ui/__main__.py` | QApplication/bootstrap, high DPI, QLockFile (source: `.runtime/tmp`) / user-local focus endpoint, isolated smoke mode |
| `streamnexa_ui/app.py` | Four workspaces (2.0 design): sidebar + engine card; batch scheduling page (`batch.py`); livestream KPIs, paged table and selected-stream detail/overview panel; video library with disk KPIs; two-column Telegram. Tick boxes and one-by-one bulk deletion for lives and videos. Engine errors (level ERROR, not technical) and failed downloads show in the banner of every page; the last events of a live are in its detail panel; there is no log page. State-dependent actions/confirmations, viewport-fitted pagination (no scrollbars), selection-preserving model |
| `streamnexa_ui/dialogs.py` | `VideoPicker` (in-app file browser, optional multi-select; QFileDialog is not used because it writes `HKCU\Software\QtProject`); `PlaylistDialog` (local videos and pasted Google Drive links side by side; per-row status with download progress and short error headline, full reason for the selected row; reorder/remove/retry, order; “Xong” only when every row is checked and local); `NetworkSettingsDialog` (upload Mbps, speed-guard mode); three-step Local/Playlist/Drive form: engine-verified media chips, masked stream key (edit leaves it blank to keep the engine-held key), playback choice cards, single HH:MM:SS.mmm duration, manual/scheduled toggle with projected end; asynchronous commit status |
| `streamnexa_ui/workbook.py` | Bounded reader for `.xlsx`/`.xlsm`/CSV with the standard library: size limits, no DTD/entities, formulas never evaluated, every failure a `WorkbookError` | `tests/test_excel.py` |
| `streamnexa_ui/schedule_file.py` | What a schedule file means: columns by title, lengths, dates, videos/folders/links; `build_plan`: the file is the whole new table, only a stored key is kept by name | `tests/test_excel.py` |
| `streamnexa_ui/schedule_book.py` | Writes the template and the exported table (lists, validation, check column, example, guide, logo); never overwrites a file | `tests/test_excel.py` |
| `streamnexa_ui/import_dialog.py` | Reads on its own thread; the window opens only for a file with mistakes or several schedule sheets | `tests/test_excel.py` |
| `streamnexa_ui/batch.py` | Batch page: one-screen table model/delegate, pickers, clipboard, autosave and engine verdicts; three buttons (Excel, add from videos, delete), the rest in the right-click menu; “Kiểm tra lại” shows only while a row has failed |
| `streamnexa_ui/sheet.py` | Text rules of its cells and pasted tables (no Qt) |
| `streamnexa_ui/machine.py` | Machine figures through native calls (CPU per core, RAM, adapter and TCP counters, per-FFmpeg CPU and busiest thread, disk, TCP connection time to `a.rtmps.youtube.com:443` every 30 s; no Qt, no child process) and their log |
| `streamnexa_ui/monitor.py` | Black terminal-style machine window: opened beside the app by `__main__`, closing hides it (sidebar "Thông số máy" reopens), app close ends it |
| `streamnexa_ui/widgets.py` | Design-system widgets: QPainter icons (no SVG plugin), elided labels, pills, KPI cards, meters, segmented/choice/chip controls (per-button `toggled` wiring: overloaded Qt signals are never connected to compiled slots) with the QComboBox/QCheckBox API subset, row delegate and fixed-row DataTable that reports page capacity and can carry tick boxes (`CheckHeader`) |
| `streamnexa_ui/bridge.py` | Exact UI command allowlist, bounded thread executors with reserved control workers, UI-thread completions, coalescing mailbox |
| `streamnexa_ui/client.py` | Correlated authenticated protocol-4 client, reconnect, preflight timeouts, technical-log throttle; no Qt/business imports |
| `streamnexa_ui/runtime.py` | Source/packaged paths, version projection, detached source daemon or packaged supervisor launch; `confine_to_project` points TEMP/TMP of the source UI and its engine at `.runtime/tmp` |
| `streamnexa_ui/contract.py` | Pure form/date/duration/pagination mirror; backend revalidates |
| `streamnexa_ui/theme.py` | Design tokens (palette, tones) and Qt Widgets stylesheet; no web assets |

No active Tkinter or browser UI remains. Main window defaults to 1060×650 with a 900×560 minimum; native tables/page controls handle larger collections. Business state stays in the backend.

## Build/release tooling

| Path | Responsibility |
|---|---|
| `manage.py` | Python-only task runner for test/verify/build/MSI/artifact/release/run |
| `build/metadata.py`, `build/check_version.py` | Product metadata from pyproject.toml and version gate |
| `build/private_runtime.py` | Pinned PSF NuGet CPython 3.12.10 (backend) and 3.10.11 (UI): SHA-256, staged safe extraction, Authenticode; project-local pip/Nuitka/NuGet/dotnet/WiX caches |
| `build/private_ffmpeg.py` | Pinned FFmpeg/FFprobe for a source checkout: verified download, atomic install into `bin/`, a working existing build is kept |
| `build/prepare_ui_runtime.py` | Private checksum/signature-verified PSF Python 3.10 runtime and exact GUI package install |
| `build/build_engine.py` | VS2022 native engine/supervisor/taskctl/checker compilation; pinned downlevel UCRT and app-local VC runtime staging; streaming business source unchanged |
| `build/build_ui.py`, `build/ui_entry.py` | Standalone Qt Widgets build, resource staging, UCRT, license notices and exclusion of WebEngine/QML |
| `build/build_msi.py`, `build/installer.wxs` | Existing per-machine MSI/UpgradeCode/task/data layout adapted to Qt payload; ICE/checksum |
| `build/test_artifact.py`, `build/compat_check.py` | Qt/native/source-browser exclusion, MSI metadata/checksum, COM schema, administrative extraction and smoke |
| `build/legacy_ucrt.py`, `build/pe_compat.py` | Exact Microsoft downlevel bridge hashes; conservative x64/PE version/selected hard-import compatibility checks with only hash-bound bridge exceptions |
| `build/target_check.py` | Standalone per-machine OS identity and isolated native Qt/supervisor/engine/FFmpeg acceptance report; optional read-only installed-task ownership check |
| `build/distribute.py` | Package the acceptance guide and portable ZIP, then MSI/ZIP SHA256SUMS after artifact gates |
| `build/smoke_ui.py`, `build/window_probe.py` | Source/compiled UI or real BAT/Python launcher smoke, native Win32 visibility scoped to owned process trees, isolated daemon/data/port and owned cleanup |
| `dev.py`, `run.bat` | Python source setup/launch/error handling; BAT health-checks `.venv`, runs `dev.py check` and, when anything is missing or changed, `dev.py setup`; it bootstraps the pinned runtime with Windows curl/tar (.NET fallback) only when no private interpreter exists, then forwards CLI to windowless backend Python and the private UI Python; `dev.py setup` rebuilds a venv whose base is missing or outside the checkout |
| `devtools/windows.py` | Native Authenticode/expected primary publisher check (PSF wrapper retained); Task Scheduler in-memory XML and WindowsInstaller metadata via Python COM |

`tests/test_packaging.py`, `tests/test_devtools.py`, `tests/test_client.py`, `tests/test_qt_ui.py`, `tests/test_machine.py`, `tests/test_batch_ui.py`, `tests/test_excel.py` own desktop/release tests. `backend/tests/test_runtime_safety.py` continues to own existing persistence/concurrency regression contracts.

## Generated/runtime paths

`.venv/`, `.runtime/`, `artifacts/`, build asset/native caches, Python caches/egg metadata, operational logs/videos/temp and mutable root JSON/token/lock files are excluded from architecture-source scans. Source smoke and visual fixtures must use isolated data, never the production root.
