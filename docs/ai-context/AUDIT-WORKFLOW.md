# Incremental architecture audit workflow

## Goal

Keep the architecture map trustworthy without repeatedly loading the entire repository. The manifest tracks only architecture-relevant source/config/test/build inputs; it intentionally excludes generated artifacts and live/user data.

## Normal task workflow

1. From repository root, run:

   ```powershell
   .venv\Scripts\python.exe docs/ai-context/check_map.py
   ```

2. If `ARCHITECTURE_MAP_CURRENT` is printed, use the routing table in root `AGENTS.md`. Read the selected map and only its named source modules, direct callers and tests.
3. If `ARCHITECTURE_MAP_STALE` is printed, treat each reported path as an audit seed:
   - classify it by layer/owner using `MODULE-MAP.md`;
   - inspect the changed file and direct incoming/outgoing dependencies from `DEPENDENCY-MAP.md`;
   - check whether commands/events/schemas/state flow changed in `DATA-FLOW.md`;
   - inspect matching tests/build gates;
   - update only maps affected by verified changes.
4. Validate source paths and cross-layer mirrors with the following read-only check, then run proportionate tests from `BUILD-TEST-MAP.md`:

   ```powershell
   .venv\Scripts\python.exe docs/ai-context/validate-map.py
   ```
5. Only after documentation and validation agree with source, refresh the baseline:

   ```powershell
   .venv\Scripts\python.exe docs/ai-context/check_map.py --update-manifest
   ```

6. Run the checker once more; it must report current. Run the validator again after a manifest refresh so newly added Python inputs are also parsed from the updated file list.

The update switch is an acknowledgement that a human/agent has audited the reported changes. It is not a substitute for inspection and testing.

For documentation-only changes with an unchanged source fingerprint, run both checks but retain the existing manifest/source-audit date. Record the new documentation verification date and its actual evidence in `VALIDATION.md`; do not repeat a historical test result as if it ran today.

## Checker and validator contracts

| Tool/result | Exit | Required response |
|---|---:|---|
| `check_map.py`: `ARCHITECTURE_MAP_CURRENT` | 0 | Tracked source hashes match; use routed maps |
| `check_map.py`: `ARCHITECTURE_MAP_STALE` | 2 | Audit `ADDED`, `CHANGED`, `REMOVED` paths and direct contract impact |
| `check_map.py`: `ARCHITECTURE_MAP_MISSING_MANIFEST`, `ARCHITECTURE_MAP_INVALID_MANIFEST`, `ARCHITECTURE_MAP_INCOMPLETE` | 3 | Establish/reconstruct the baseline or missing maps; do not assume freshness |
| `validate-map.py`: `ARCHITECTURE_VALIDATION_GREEN` | 0 | Selected static checks passed; retain manual review for behavior and dynamic contracts |
| `validate-map.py`: `ARCHITECTURE_VALIDATION_FAILED` | 1 | Inspect reported source/document mismatch; update affected maps or record a source limitation without silently changing application code |

The validator uses standard-library AST parsing and reads source without importing application modules. It checks local map links/source references, imports, UI/backend separation, daemon/client protocol and required capabilities, the engine/Qt command sets and documented command table, product version, declared runtime/build entry points and absence of retired frontend roots. It does not prove full parameter/result schema equality, every state/event transition, native Windows API compatibility or external service behavior.

## Impact expansion rules

| Changed seed | Minimum related scope |
|---|---|
| Engine commands/protocol | daemon, Qt client/bridge/app/dialog calls, engine/daemon/client/UI tests, data-flow map |
| Models/schema | manager/stores, UI contract/forms, model/recovery tests |
| Manager/media | models, media/manager/recovery/RTMP/resource tests, protected invariants |
| Store | matching reader/writer/schema consumers, atomic backup/recovery tests |
| Qt app/dialog/theme | bridge/client calls, actual widget/model/action tests and visual inspection |
| Qt client/runtime | daemon protocol/auth, source/compiled smoke, UI close independence, launcher and tests |
| pyproject.toml / requirements-ui.txt | metadata, independent interpreter requirements, audit, native/MSI build |
| build/ or launch/install scripts | native resource layout, UCRT, task ownership, packaging tests, MSI/artifact gates |

## Full audit triggers

Run a full audit only when at least one is true:

- `AGENTS.md`, this map set, or manifest is missing/corrupt and cannot be reconstructed incrementally;
- primary process boundaries or entry points move;
- transport protocol/authentication is replaced;
- persistence moves away from the current JSON/store model or introduces a database;
- packaging/deployment/supervision model changes fundamentally;
- a broad refactor makes dependency ownership unrecognizable from the current module map;
- more than roughly one third of tracked source files changed together and changes span at least three architectural layers;
- targeted validation reveals repeated unexplained contradictions outside the changed scope.

A version bump, dependency refresh, new Qt widget, single backend feature, or local module refactor is not by itself a full-audit trigger.

## Validation checklist

- Every documented path exists with exact casing/spelling.
- Entry points in manifests/scripts resolve to real files.
- Internal dependency arrows match imports and actual calls.
- Command lists match `StreamingEngine.execute` and UI allowlists/adapters.
- Event names and state values match producer and typed consumer definitions.
- Persistence artifacts are attributed to their real writer and secret classification is conservative.
- Build commands match `manage.py` and the mapped build entry points, not inferred artifact names.
- Changed contracts have matching tests or are explicitly recorded as a coverage gap.
- No runtime JSON values, tokens, stream keys, credentials, logs, user paths, or video metadata are copied into docs.
- Existing architecture docs are updated in place; no competing map is created.

## Scope and exclusions

The checker tracks explicitly named root manifests/operator documentation, recognized root code/config/script extensions (excluding arbitrary root JSON), and recognized source extensions under `backend/`, `streamnexa_ui/`, `tests/`, `build/`, and `devtools/`. It prunes dependency/generated/cache/log/video/temp trees before descending, skips nested reparse points, and excludes known runtime JSON filenames. Missing tracked roots produce removed-file entries instead of a directory-enumeration failure.

Coverage is deliberately bounded: a new source root, new extension, CI workflow directory, or architecture-significant file outside this selection requires explicit classification and a checker scope update. A binary-only change to FFmpeg/FFprobe will not make the map stale automatically; a task replacing those binaries must explicitly audit version/CLI behavior. Architecture Markdown and maintenance-tool contents are excluded from the source fingerprint to avoid resetting the application baseline for documentation edits; required map/tool existence is checked separately, and documentation/tool edits must run the validator. A source hash cannot prove documentation accuracy.

This working directory had no `.git` metadata at the initial audit. If Git is later initialized/restored, continue using the manifest for map freshness and use Git diff additionally to narrow semantic changes.
