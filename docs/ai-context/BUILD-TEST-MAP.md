# Build and test map

## Current development toolchain: 1.8.0

Backend and development tooling use Python 3.12.10 x64 in .venv, built from the project-local `.runtime/backend-python312` PSF runtime (no system Python). UI uses the private checksum/signature-verified PSF Python 3.10.11 plus PySide2/shiboken2 5.15.2.1 in .runtime/qt-python310. Product version remains centralized in `pyproject.toml`; Python operational tooling is under `dev.py`, `devtools/`, `manage.py`, and `build/`.

All maintained application and operational script logic is Python. `run.bat` is the sole requested thin shell entry. Legacy PowerShell/VBScript and the old setup BAT were archived outside the checkout after their replacements passed checks. XML/WiX/TOML are declarative configuration; Qt, FFmpeg and Windows system utilities are external dependencies. Version 1.5.1 now has a native/MSI/ZIP acceptance candidate; target installation/reboot acceptance is not yet complete.

## Running development

- First setup, repair or update after `git pull`: double-click `run.bat`. `dev.py check` verifies the venv, UI runtime, FFmpeg and the recorded setup fingerprint (`.runtime/setup-state.json`, written last); on Windows 8.1/Server 2012 R2 without the Universal C Runtime it first installs KB2999226 (the only component that goes into Windows itself); anything missing runs `dev.py setup`, which is resumable and locked against a second window. Manual form: `.runtime\backend-python312\python.exe -I dev.py setup`. Test/audit/build tools are not needed to run the app: `.venv\Scripts\python.exe dev.py setup --dev` adds them (required by `manage.py verify`). Packaging tools: `.venv\Scripts\python.exe dev.py setup --packaging` installs WiX 6.0.2 into `.runtime/tools/wix`.
- Normal launch: double-click `run.bat`. It starts backend Python's windowless launcher and exits; `dev.py` selects the UI Python, forwards arguments and reports startup errors. Right after an installation (never on ordinary starts, never when run.bat gets arguments or `STREAMNEXA_NO_AUTOSTART` is set) `dev.py autostart` asks once, through the Windows administrator prompt, to register the background task; the answer is remembered in autostart.txt under `.runtime/`. Before the UI starts, `replace_idle_engine` lets a running engine whose `sourceRevision` differs from the checkout exit, only when it has no live, armed schedule or Drive job; a busy engine is left alone.
- Diagnostic foreground runner: `.venv/Scripts/python.exe manage.py run`.
- Background operation (engine starts with Windows, restarted after a crash): `.venv/Scripts/python.exe -m devtools.background status` (or install/uninstall explicitly from an administrator terminal). Ordinary startup never installs, stops or replaces a task; only the first installation offers it. Task identity is checkout-specific; exact legacy ownership can be migrated, foreign/production tasks are refused or left alone.

The development data root is `<repository>/data` (mirrors ProgramData: JSON stores, token, `logs/`, `videos/`) and FFmpeg/FFprobe live in `<repository>/bin`; port 39767. `dev.py launch` migrates a pre-1.6 flat checkout into these folders once, only when no engine listens, never overwriting; with explicit CLI/environment overrides for isolated tests. Packaged mode remains ProgramData / 39765. Normal launch does not perform version maintenance on an already-running engine.

## Python task runner

Use .venv/Scripts/python.exe manage.py followed by:

| Command | Behavior |
|---|---|
| prepare-ui | Pinned PSF package checksum plus native WinTrust/PSF signer verification; exact UI dependency install |
| run | Launch native Qt through private Python; independent backend pythonw.exe |
| test | Backend discovery, packaging/devtools tests in Python 3.12, client/Qt tests in Python 3.10 |
| check-version | Product/native/MSI version configuration contract |
| smoke | Actual source Qt cold-start, authentication, no engine console, single instance and same-engine UI-close independence |
| verify | Version, package advisory/consistency checks (pip-audit cache in `.runtime/cache/pip-audit`; `local_environment()` also sets TEMP/TMP to `.runtime/tmp`, so tests and smoke runs never write to the Windows profile), all tests, source smoke and actual BAT/Python launcher smoke |
| build | Compile native engine/supervisor/taskctl/checker and Qt UI; stage resources, licenses, app-local VC runtime and exact downlevel UCRT profile |
| msi | `build/build_msi.py`: WiX build, ICE, SHA-256; x64 >= Windows 6.3 launch gate |
| artifact | `build/test_artifact.py`: metadata/checksum, Qt/UCRT/source/browser/secret exclusion, PE static check, COM XML, native checker, MSI administrative extraction and native smoke |
| release | Explicit verify -> native build -> MSI -> artifact -> portable ZIP/checksums via build.distribute. WiX comes only from `.runtime/tools/wix` (`dev.py setup --packaging`); NuGet/.NET caches are redirected into `.runtime/cache` |

## Validation ownership

`tests/test_packaging.py` covers native task ownership/XML, windowless source runtime, parent-exit lifetime and launcher boundaries. `tests/test_devtools.py` covers native signature/publisher acceptance and unsigned rejection, in-memory Task Scheduler schema, read-only task discovery, denied/foreign task handling, exact install/uninstall command identity using injected command execution, MSI metadata/hash rejection, Python launcher missing-runtime errors, native process enumeration and the Python map checker. Real task registration/unregistration is never used as a test.

`backend/tests/test_live_e2e.py` runs real sessions against a loopback RTMP receiver (the project's own bin/ffmpeg.exe in listen mode, generated H.264/AAC clip, no stream key or YouTube): media-clock completion accuracy, outage recovery that sends only the missing media (with failover enabled, proving a mid-stream drop does not switch ingest), failover to the backup ingest when the primary is unreachable, and the recovery-budget breaker. It needs the project FFmpeg and takes ~50 s. `backend/tests/test_live_playlist_speed.py` (~170 s) uses `backend/tests/rtmp_lab.py`, a loopback ingest that records every reconnect as a separate part and can pause/rate-limit the publisher's bytes: playlist single pass, timed playlist loop cut on time, hand-over gaps made up, a 70 s network loss made up to the full duration, the recovery-budget breaker, the keyframe resolver, mid-video drop resuming that video, a short stall caught up without reconnecting, an isolated slow link reconnected once with exact total, and a shared slow uplink reported once and never reconnected. `test_speed_guard.py` drives layers 2–4 with a synthetic clock; `test_playlist.py` covers order/persistence/restore. `backend/tests/test_drive_fetch.py` (~15 s) serves real H.264/AAC and 10-bit clips from `backend/tests/drive_lab.py`, a loopback stand-in for Drive's download endpoint (sign-in page, non-video name, throttling, HTTP 503s, dropped bodies, range link checks): parallel fetch to ready, instant bad-link verdicts, early stop of an unplayable file mid-download, full-check removal, bounded retries, disk-room refusal, cancel, reuse, and a saved playlist from fetched files; the startup partial sweep is covered without FFmpeg.

`backend/tests/test_batch.py` runs batch scheduling through the real engine with generated clips (draft, verdicts, conflicts, crashes, 50 lives, Drive links); `tests/test_batch_ui.py` covers the table. `tests/test_machine.py` covers the machine window (rates from fake counters, real Windows counters, log rotation, window lifetime). `tests/test_client.py` and `tests/test_qt_ui.py` retain API/forms/actions/concurrency/credential regressions. Matching backend tests retain finite/24-7/single-pass, recovery, FFmpeg/RTMP, Drive, persistence, resource and Telegram ownership. See VALIDATION.md for exact current results.

`build/smoke_ui.py` uses temporary data roots with spaces, an ampersand and Vietnamese characters, dynamic ports, owned child handles and bounded cleanup. Source smoke never pre-starts an engine, so it exercises the actual launching path. BAT smoke verifies that the short-lived shell exits while the Python UI starts, then checks focus-only single-instance behavior, a console-free owned backend, real video inspection/save/schedule/Stop and engine availability after UI close. Packaged and extracted-MSI smoke exercise the actual compiled UI/supervisor/engine and form signals; they are required by artifact acceptance.

## Packaging and environment limits

Native builds consume pyproject metadata and preserve WiX UpgradeCode, ProgramData and the application resource layout. Nuitka uses VS2022/v143, backend/checker Python 3.12 and UI Python 3.10. The exact 41-DLL downlevel UCRT profile and conservative PE static gate are described in DEPENDENCY-MAP.md. Historical 1.5.0 outputs were removed during development cleanup; current 1.5.1 outputs were regenerated at the user's packaging request.

Current deliverables: 1.7.0 MSI/ZIP only; 1.8.0 has not been packaged and native build intermediates were removed on 2026-12-22. `manage.py release` regenerates `artifacts/installer/StreamNexa-V<version>-Qt-x64.msi`, `artifacts/release/StreamNexa-V<version>-Qt-x64.zip`, artifacts/release/SHA256SUMS.txt and the app tree `artifacts/package-qt/StreamNexa/`; it needs WiX from `dev.py setup --packaging`. Evidence of the last packaged builds is kept in VALIDATION.md.

For each clean x64 target VM/machine (Server 2012 R2 Desktop Experience, Windows 10, Windows 11), unzip the whole bundle and run resources/checker/StreamNexa-Check.exe. It needs no installed Python, uses isolated fixture state and writes StreamNexa-check-*.json to Desktop (TEMP if Desktop is absent; explicit --report also supported). `--installed` adds a read-only task-ownership check in the installed tree. Follow the bundled KIEM-THU-WINDOWS.txt for normal MSI installation, reopen, reboot/startup task, uninstall/upgrade and isolated business scenarios. The checker does not automate or certify those installation/reboot/long-duration external scenarios. User confirmed access to target machines; their reports are pending.

Target Server 2012 R2/Windows 10/11 install/reboot/task behavior and long-duration external live validation remain environment checks; source tests on the current host do not certify those targets. Historical VBS/window-style and console-launch incidents are preserved as dated evidence in VALIDATION.md.
