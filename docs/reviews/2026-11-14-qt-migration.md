# Qt desktop migration — 2026-11-14

Status: **implemented; final source verification, native Qt, MSI/ICE/artifact and architecture gates passed on the build host**. Target-OS deployment limitations remain explicit below.
Product version: **1.4.0**, centralized in pyproject.toml.

## Scope and decisions

The user requested Python-only desktop, removal of React/Electron and unchanged backend. Server 2012 R2 remains mandatory alongside Windows 10/11; PySide2 5.15.2.1 / Qt 5 Widgets was selected because Qt 6 cannot target Windows 7/8.x kernels. The UI runs on private CPython 3.10.11 and communicates with the unchanged Python 3.12 backend through authenticated protocol 4. UI, backend and FFmpeg are separate processes.

Official compatibility/runtime references: [Qt legacy targets](https://www.qt.io/blog/qt6-development-hosts-and-targets), [PySide2 Windows/Python wheels](https://pypi.org/project/PySide2/5.15.2.1/), [PSF Python 3.10.11 release](https://www.python.org/downloads/release/python-31011/). This is a legacy compatibility bridge, not a claim that obsolete components are fully supported/security-certified today.

## Implementation

- Native compact dashboard, pagination/search, state-dependent Start/Stop/edit/delete, confirmation and calibration.
- Local/Drive configuration dialog, schedule, millisecond duration, 24/7, copy-only payload, masked keys and asynchronous save/error state. Saving never issues Start.
- Engine-owned Drive jobs, progress/selection updates, explicit finalizing-cancel restriction, video inventory and confirmed safe deletion.
- Bounded session log viewer with filters/search; Telegram verify/discovery/save/test/remove, masked token and enable flag.
- Correlated reconnecting transport, bounded ordinary/control executors, UI-thread callbacks and coalesced snapshots. Qt UI imports no backend business modules.
- QLockFile plus user-scoped focus-only named pipe enforces single UI instance. Native Windows pipe listen alone permits duplicate listeners, so the file lock is required.
- Python-only manage.py/setup/launcher. Native Qt and existing backend runtimes, app-local UCRT, MSI upgrade identity/ProgramData/task layout preserved. Version source moved from removed npm manifest to pyproject.toml.
- Runtime preparation verifies PSF package SHA-256 and Authenticode; package retains Qt/Python license notices and excludes WebEngine/QML/browser/source payloads.

## Preservation and retirement

All **20 production backend Python files retain exact pre-migration SHA-256 hashes**. Existing domain/runtime backend tests are unchanged. The former UI/packaging tests were migrated out of backend/tests and adapted to Qt; this explains the backend test count moving from 176 to 159 without removing domain regressions. Final total: **193 tests** (159 backend + 10 packaging + 24 client/Qt).

Source/docs snapshot: `C:\Users\ADMIN\AppData\Local\Temp\streamnexa-before-qt-5ypf828b`.
Retired tree: `D:\CODE\Python\StreamNexa-retired-frontend-20261114` (outside repository). It contains former React/TypeScript src, Electron, npm manifests/dependencies, Vite/TS config, browser builds/runtime, old Tk interface/launchers, Electron-only packaging/gates and old installers. These paths are absent from the active project. An automatic safety review blocked a bulk recursive deletion; reversible archival outside the repository completed the cleanup without permanently deleting the rollback copy.

No live JSON/token/credential contents, operational logs or user videos were read as migration input or used for fixtures. Real production Scheduled Tasks were not registered/replaced by testing. Generated artifacts were rebuilt.

## Verification

- Intermediate full tests: backend **159 passed in 25.293 s**, packaging **10 passed**, client/Qt **23 passed**.
- Source Qt + real isolated daemon: authentication, four pages, second-launch focus, engine availability after UI close passed.
- Actual Windows-platform synthetic widget screenshots inspected at 1060×650 and 900×560, plus stream dialog. The final compiled executable was also rendered and visually inspected (`artifacts/qa/native-compiled.png`), exercising Qt virtual model rendering from the native image. Offscreen Qt tests do not reliably load Windows system fonts, so visual QA used hidden Windows-platform widgets.
- Compiled Qt startup initially exposed an omitted gettext module due to an obsolete embeddable stdlib ZIP left alongside the full PSF NuGet runtime. The private runtime was corrected to use the full stdlib; compiled smoke then passed. Final smoke also exercises compiled model/progress/selection, guarded finalization and masked form fields.
- A final lifecycle review added forced closure/credential clearing of an in-flight save dialog when its parent UI closes, and continued authenticated reconnect after an engine launch timeout. The added regression passed before rebuilding the final Qt image.

## Final gates — final source

| Gate | Result |
|---|---|
| manage.py verify | PASS, exit 0; version 1.4.0, backend pip audit, pip check, pinned GUI package audit, 193 tests and source Qt/daemon smoke |
| Backend suite | 159 tests in 23.890 s, unchanged domain/runtime tests |
| Packaging suite | 10 tests in 0.053 s |
| Client/Qt suite | 24 tests in 0.394 s |
| Native runtimes | Backend engine/supervisor/taskctl 1.4.0.0 and standalone Qt executable built; compiled smoke includes model/progress/selection/action/masked-field assertions |
| manage.py msi | PASS; final Qt payload, WiX ICE, centralized product version and checksum |
| manage.py artifact | PASS, ARTIFACT_GATE_GREEN: Qt desktop; native smoke, Qt/UCRT/source/browser exclusion, COM schema, MSI metadata/hash and administrative extraction smoke |
| Runtime preparation | PASS; pinned PSF archive/signature, private pip 26.3 and exact PySide2/shiboken2; private runtime pip check passed |
| Architecture validation | PASS; 70 tracked inputs, 60 Python files, 21 commands, protocol 4, Qt/backend import separation; ARCHITECTURE_MAP_CURRENT |
| Maintenance fixtures | 9 checks passed in a temporary source/docs-only fixture: baseline, changed/added Qt source, bad command, backend-to-UI import, broken map path and restored baseline |
| Backend preservation / retirement | PASS; all 20 production backend file hashes unchanged; old UI/npm/browser roots and installers absent from active repository |

Final source aggregate: `a09f8d4010f4446cdfe84b5c918c1eb5a6f600c62d33ffd9afb0a67681baf06b`.

Installer: `artifacts/installer/StreamNexa-V1.4.0-Qt-x64.msi`, 101,292,611 bytes. SHA-256:
`32e39df9782da66598bbcf28bd7fdd11634de96da3e842e6d5f4a78deb3323c0`.
Adjacent `.sha256` is included. No system-wide Python 3.10 installation or production task replacement was performed.

Open `live-python.vbs` for source operation or use the Qt MSI for installation. Native portable directory: `artifacts/package-qt/StreamNexa/`. Synthetic preview: `artifacts/qa/desktop-1060.png` and `artifacts/qa/desktop-900.png`.

## Limits

The build host is not an actual Server 2012 R2/Windows 10/11 test matrix. Actual install/upgrade/reboot on those targets and long-duration real YouTube/Drive/Telegram operations remain environment validation. UI Python 3.10.11 and public Qt 5 bindings are legacy; clean pip advisory scans do not certify their bundled native libraries. Nuitka warns that standard PySide2 compilation has incomplete workarounds; source and compiled native smoke/model checks are required, and real target/soak testing remains necessary. No unconditional enterprise certification or exhaustive absence of bugs is claimed.
