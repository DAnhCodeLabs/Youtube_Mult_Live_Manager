# LiveSolis AI architecture context

Latest architecture revalidation: **2026-12-25** (incremental)  
Application version: **1.8.0**
Scope: repository source, configuration, tests, build/release scripts, and runtime boundaries. Generated artifacts and live/user data were excluded.

Current development entry: run.bat -> dev.py -> private Qt Python; on a clean clone run.bat installs every missing part itself (runtimes, libraries, pinned FFmpeg); setup, background-task control, trust checks and map maintenance are Python. Every runtime (backend CPython 3.12, UI CPython 3.10, tool caches, optional WiX) lives inside the checkout; nothing is installed into Windows. Version 1.6.0 replaces the Qt interface with the approved StreamNexa 2.0 design (same commands, protocol and invariants) on top of the 1.5.2 security/reliability release. Native package, extracted-MSI and isolated checker tests passed on Windows 11; Running from source on a real Server 2012 R2 VPS against YouTube is confirmed (VALIDATION.md, 2026-12-24/25); the MSI there, Windows 10 and reboot acceptance remain pending target reports. See BUILD-TEST-MAP.md and VALIDATION.md before release signoff.

Current topology: Python-only PySide2/Qt 5 desktop plus independent Python backend. Version 1.5 adds single-pass source playback and Drive activation/handoff without changing process topology. Version 1.8 adds batch scheduling (`backend/batch.py`, `streamnexa_ui/batch.py`), the machine window in the UI process, bulk deletion and H.265, on the same topology and protocol 4. Server 2012 R2 compatibility is the reason Qt 5 and a separate UI Python 3.10 runtime are retained. Historical audits and repair records keep their original versions/dates.

This directory is the canonical long-lived architecture memory for Codex. `AGENTS.md` is the loading policy; these files hold the facts.

The original defect review and subsequent repair evidence are indexed in [VALIDATION.md](VALIDATION.md). The 2026-11-14 migration, audit, remediation and single-pass design reviews are kept in Git history (commit `df23c85`, `docs/reviews/`). A current source fingerprint alone does not establish runtime or release readiness.

## Map index

| Document | Purpose |
|---|---|
| [SYSTEM-MAP.md](SYSTEM-MAP.md) | System purpose, process topology, trust boundaries, deployment modes, core constraints |
| [MODULE-MAP.md](MODULE-MAP.md) | Source ownership and module-by-module responsibilities with real paths |
| [DEPENDENCY-MAP.md](DEPENDENCY-MAP.md) | Internal dependency direction, external libraries/services, boundary ownership |
| [DATA-FLOW.md](DATA-FLOW.md) | Commands/events, stream lifecycle, persistence, recovery, download and notification flows |
| [BUILD-TEST-MAP.md](BUILD-TEST-MAP.md) | Development, build, test, package, MSI and release gates |
| [AUDIT-WORKFLOW.md](AUDIT-WORKFLOW.md) | Incremental audit procedure and full-audit triggers |
| [VALIDATION.md](VALIDATION.md) | Audit evidence, verified paths/contracts, test baseline and documented drift |
| [audit-manifest.json](audit-manifest.json) | Per-file SHA-256 baseline for architecture-relevant inputs |
| [check_map.py](check_map.py) | Read-only freshness checker; explicit update mode after validation |
| [validate-map.py](validate-map.py) | Read-only source/document path, Python import, protocol, command, Qt capability and Python build checks |

## Fast orientation

LiveSolis (named StreamNexa until 2026-12-25) is a Windows desktop control plane for resilient YouTube livestreams. A persistent Python engine owns all business state and FFmpeg processes. PySide2/Qt 5 Widgets is the only UI. It connects to the engine over authenticated newline-delimited JSON on loopback. The production supervisor and Windows Scheduled Task keep the engine alive independently of the UI.

There is no database server and no web application server. Durable state is stored in bounded/atomic JSON files under the selected data root. External network integrations are YouTube RTMPS output, public Google Drive file download, and Telegram Bot API notifications.

## Source of truth hierarchy

1. Executable source and manifest files.
2. Tests that exercise the contract.
3. This architecture map.
4. User-facing `README.md` and historical research notes.

If levels disagree, revalidate the narrower source path and update this map. Do not copy secrets or operational payloads into documentation.
