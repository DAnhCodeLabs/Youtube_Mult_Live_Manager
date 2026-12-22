# StreamNexa remediation — 2026-11-14

Status: **F01–F18 repaired; all repository release/artifact gates passed on the build host**. This is evidence for the tested scope, not certification of an actual production deployment or exhaustive absence of defects.

Original source/documentation snapshot (no runtime data): `C:\Users\ADMIN\AppData\Local\Temp\streamnexa-before-repairs-z54smnfq`.

| Stage | Findings | Gate/result |
|---|---|---|
| 1. Durable state | F01, F02, F03, F07, F17 | `npm test`: both TypeScript projects and 152 backend tests passed (22.721 s); 8 new regression cases |
| 2. Engine concurrency/lifecycle | F04, F05, F06, F10, F16, F18 | Full suite 163 tests passed (23.741 s), then 29 targeted durability/daemon/concurrency checks passed including two added cross-impact cases. Finalizing Drive jobs now explicitly reject cancel; both UIs reflect that rule. |
| 3. Installation/dependencies | F13, F14, F15 | Packaging tests: 10 passed; npm audit 0 vulnerabilities, pip-audit no known vulnerabilities, pip check passed; version gate 1.3.2. Both Electron renderer smokes and both rebuilt MSI/artifact gates passed. |
| 4. Downloads/UI/protocol | F08, F09, F11, F12 | 35 targeted checks passed, including real hidden Tk widget progress/selection, exact owned partial cleanup, reserve checks and correlated daemon errors. |

Current source version: **1.3.2**. The final modern release gate passed with **176 tests in 24.712 s**; the legacy gate passed with **176 tests in 24.670 s**. Both include clean npm/pip audits, pip check, typecheck/build and real Electron smoke. Earlier 174-test release checks are superseded by these final-source checks.

## Final gates and artifacts

| Gate | Final result |
|---|---|
| `npm run verify:release` | PASS, exit 0; Electron 43.8.10 smoke |
| `npm run verify:release:ws2012r2` | PASS, exit 0; Electron 22.3.27 smoke |
| Icon and native builds | PASS; engine/supervisor/taskctl **1.3.2.0**. Engine rebuilt after final manager edits; runtime copy succeeds only after compilation. |
| Both target `build:package` and `build:msi` variants | PASS; WiX ICE validation and SHA-256 generation |
| `npm run test:artifact` | PASS, `ARTIFACT_GATE_GREEN: modern`; packaged and MSI-extracted smoke, fuses, ASAR source inspection, metadata/checksum, tamper rejection |
| `npm run test:artifact:ws2012r2` | PASS, `ARTIFACT_GATE_GREEN: ws2012r2`; equivalent smoke/content/metadata/checksum gates, missing-ASAR rejection, Electron/UCRT compatibility and Windows Task Scheduler COM schema validation |
| Architecture validation | PASS; 97 tracked inputs, 49 Python files, 21 engine commands, 26 preload methods, protocol 4; freshness `ARCHITECTURE_MAP_CURRENT` |

Built installers under `artifacts/installer/`:

- `StreamNexa-V1.3.2-x64.msi` — SHA-256 `ed11a3a69bb349da3484df8a0664e71d5a494676905e5442f6551cc40efe4095`.
- `StreamNexa-V1.3.2-WS2012R2-x64.msi` — SHA-256 `5413f13a9db715c81e92cbc1f33c063b0169c83374b2d537ee27acce33d31b5e`.

Each MSI has an adjacent `.sha256`. The final source aggregate is `39ce0c78171c0d0914c696f5a8acf9e5785432531ef8e698d3e30d7b158862b7`. Generated build outputs were rebuilt; production Scheduled Tasks and runtime data were not replaced.

Limits: the legacy gates executed on this build host, not an actual WS2012R2 VM. Installation/reboot/upgrade on that OS and long-duration real YouTube/Drive/Telegram integration require target-environment validation. No live credentials were used. The obsolete Electron 22 compatibility target retains its documented security limitations. Clean audits apply to the installed dependency graph at scan time; the private local `streamnexa-engine` package is not on PyPI and is reported as skipped by pip-audit, while its public dependencies are scanned. These results do not prove that every possible bug has been eliminated.

## Repair-to-regression traceability

Test names below are methods in `backend/tests/`; acceptance tests assert corrected behavior, rather than the historical audit probes.

| Finding | Implemented behavior | Primary executable evidence |
|---|---|---|
| F01 | Missing primary loads valid backup; corrupt backup fails closed rather than initializing empty | `test_config_store.py`: `test_missing_primary_recovers_backup_without_overwriting_it_on_save`, `test_missing_primary_and_corrupt_backup_fail_closed` |
| F02 | Persist candidate intent before publishing RAM state or spawning; repeated write failures cannot bypass admission | `test_runtime_safety.py`: `test_repeated_failed_start_never_reaches_spawn_or_caches_uncommitted_intent` |
| F03 | Stop commits intent removal before changing stop flags/state; failed Stop remains retryable | `test_runtime_safety.py`: `test_failed_stop_preserves_health_and_retry_commits_stop_durably` |
| F04 | Serialize same-stream transitions with task-reentrant locks; reap a child if spawn is canceled | `test_runtime_safety.py`: `test_concurrent_starts_only_one_reaches_spawn`, `test_canceled_spawn_reaps_created_child_before_releasing_transition` |
| F05 | Update/delete share the transition lock; protect pending media paths during preflight | `test_runtime_safety.py`: `test_delete_waits_for_update_and_never_invalidates_inflight_object`, `test_video_deletion_is_blocked_while_add_preflight_references_it` |
| F06 | Explicitly reject cancellation during finalization; both UIs disable that action; reconcile already committed config on restart | `test_runtime_safety.py`: `test_drive_finalization_rejects_cancel_without_reporting_false_success`, `test_restart_after_drive_config_commit_does_not_duplicate_configuration` |
| F07 | Queue/cancel/dismiss commit candidate data before RAM/wakeup; worker retries failed journal commits before side effects | `test_runtime_safety.py`: `test_failed_queue_commit_does_not_publish_or_schedule_job`, `test_failed_cancel_and_dismiss_preserve_jobs_until_successful_commit`, `test_drive_worker_waits_for_durable_transition_before_starting_download`, `test_failed_drive_removal_after_config_commit_retries_without_second_add` |
| F08 | Retain and unlink exact owned partial path; no filename-derived glob or speculative completed-file deletion | `test_downloads.py`: `test_cancel_bracket_filename_removes_only_owned_partial`, existing cancellation/atomic-download cases |
| F09 | Check admission reserve before reading response body even without Content-Length | `test_downloads.py`: `test_unknown_length_download_checks_reserve_before_reading_body`, `test_download_refuses_to_fill_vps_disk` |
| F10 | Acquire data-root OS lock and bind port before token/store/recovery side effects; cleanup on initialization failure | `test_daemon.py`: `test_second_daemon_cannot_read_token_or_initialize_same_data_root`, `test_port_collision_fails_before_loading_business_state_and_releases_lock`, `test_initialization_failure_preserves_corrupt_config_and_releases_lock` |
| F11 | Merge download-progress into Tk jobs and preserve row selection/focus when rerendering | `test_tk_interface.py`: `test_download_progress_updates_real_widgets_and_preserves_selection` |
| F12 | Preserve known request correlation ID for parameter errors without echoing internal details | `test_daemon.py`: `test_parameter_error_keeps_correlation_id_without_echoing_details`, existing internal-error correlation case |
| F13 | Patch runtime/build/audit dependencies and lockfile; modern packager reads the manifest's Electron version | npm audit, pip-audit, pip check, version gate, both target release/artifact gates |
| F14 | Namespace development task by canonical checkout hash; verify task action ownership before replacement/removal; native cleanup verifies executable paths through retained process handles | `test_packaging.py`: source-launcher isolation, task install/uninstall, foreign-action refusal and UTF-16 ownership cases |
| F15 | Match forbidden ASAR contents per line for both LF and CRLF | `test_packaging.py`: `test_asar_gate_detects_sources_on_every_line_with_lf_and_crlf`; real artifact inspection |
| F16 | Dispatch bounded concurrent correlated requests, reserve control capacity, retain accepted work after client disconnect; same-stream lock does not block other streams | `test_daemon.py`: `test_slow_request_does_not_block_stop_on_same_connection`; `test_runtime_safety.py`: `test_other_stream_control_remains_available_during_slow_update` |
| F17 | Clear durable intent before terminal Error/Ended publication; failed terminal commit preserves retryable state | `test_runtime_safety.py`: terminal source/preflight failure cases plus `test_failed_permanent_error_commit_does_not_publish_terminal_state`, `test_failed_completion_commit_does_not_publish_ended_state` |
| F18 | Track per-stream scheduled activation tasks independently of scheduler ticks; cancel scheduled preflight before Stop awaits its transition lock | `test_runtime_safety.py`: `test_slow_activation_does_not_block_later_schedule_or_duplicate_dispatch`, `test_stop_cancels_slow_scheduled_preflight_before_waiting_for_transition` |

Cross-impact verification includes existing real bundled FFmpeg/media tests and local RTMP outage/recovery tests in the full suite. Copy-only media, explicit Start, cumulative media-time completion and protocol 4 remain unchanged.

Source repairs also protect files referenced by in-flight media preflight, reap canceled FFprobe/FFmpeg spawn children, preserve broadcast order across clients and reconcile a Drive config committed just before interrupted queue removal using optional `resultUid` in the existing v1 job envelope. Drive finalization explicitly refuses cancellation rather than returning a false cancellation success. Legacy task migration removes only an action exactly owned by that checkout; production task ownership and executable paths are checked before runtime cleanup.

Dependencies: modern Electron 43.8.10, Vite 8.3.8, concurrently 10.0.7, ASAR 4.3.2; runtime certifi 2026.10.23 and urllib3 2.8.0; build Pillow 13.0.0; audit-tool msgpack floor 1.2.3. Existing unused legacy tooling dependencies in the local venv were patched too (filelock 4.2.10, soupsieve 4.1). Modern Electron now comes from `package.json` in the packager; legacy Electron stays 22.3.27. Upstream release references: [Electron](https://github.com/electron/electron/releases/tag/v43.8.10), [certifi](https://github.com/certifi/python-certifi/releases/tag/2026.10.23).

Application changes are authorized by the user. Production runtime data, credentials, operational logs and user videos remain excluded from fixtures and inspection. Historical audit probes assert old defects; executable regression tests belong under `backend/tests/` and assert corrected behavior.
