# Data flow and runtime contracts

## Engine transport

The daemon listens on loopback and exchanges one compact JSON object per line.

1. Client connects to `127.0.0.1:<port>`.
2. Client sends `{"type":"hello","token":"..."}` from the local `engine.token` file.
3. Daemon compares the token and emits a `ready` event containing protocol version, capabilities, source revision, and shutdown capability.
4. Requests use `{"id":N,"command":"...","params":{...}}`.
5. Responses preserve correlation: success has `ok:true,result`; failure has `ok:false,error:{code,message}`.
6. Unsolicited messages use `{"event":"...","payload":...}` and may be broadcast to multiple UI clients.

Unauthenticated sockets must send `hello` within 10 seconds and at most 16 may be pending; excess or silent connections are closed before any state is sent.

Current protocol version is `4`. Qt requires the capabilities declared in `streamnexa_ui/client.py`: stream-control-v1, drive-download-v1, telegram-settings-v1, telegram-lifecycle-v1, super-light-output-v3, dual-clock-hard-cap-v2, media-clock-v1, operational-journal-v1 and single-pass-playback-v1. The additive once capability rejects old running engines before the new UI sends commands. Daemon additionally advertises resource-guard-v1; required capabilities must be a subset.

Requests are dispatched independently and responses may arrive out of order; correlation IDs remain authoritative. The daemon permits 32 pending requests per client and 128 engine-wide, with 8 reserved slots for `stop`, `list` and `list-drive-jobs`. Excess work is rejected with `ENGINE_BUSY`. Accepted requests may finish after UI disconnect; daemon shutdown cancels/tracks them before closing the engine. Mutating transitions for the same stream serialize under a task-reentrant lock, while control of other streams remains independent. Business broadcasts enqueue to every client before awaiting parallel bounded drains, preserving event order across clients.

## Command map

Canonical router: `backend/engine.py:StreamingEngine.execute`. Qt exposes the same business commands through `UI_COMMANDS` in the bridge and calls `EngineClient.request` from background workers.

| Group | Commands | Owner/result |
|---|---|---|
| Streams | `list`, `add`, `update`, `delete`, `start`, `stop` | `StreamManager`; projected `StreamView`/state |
| Video library | `list-videos`, `delete-video`, `inspect-video` | managed/configured video projection, safe deletion; actual single-pass metadata/preflight preview |
| Batch table | `batch-load`, `batch-save`, `batch-schedule` | `BatchScheduler`: sealed draft, row verdicts, background scheduling; keys are never returned |
| Drive jobs | `list-drive-jobs`, `queue-drive-stream`, `cancel-drive-job`, `dismiss-drive-job` | durable queue + downloader; finalization adds/updates stream config |
| Playlist Drive fetch | `drive-fetch-add` (≤200 links), `drive-fetch-cancel`, `drive-fetch-list` | `DriveFetchQueue` (in memory): link check, parallel download, early + full media check; ready items carry the local path the playlist stores |
| Settings | `get-settings`, `update-settings` | `EngineSettingsStore` (`engine-settings.json`): declared upload capacity used for bandwidth warnings |
| Telegram | `telegram-status`, `telegram-verify`, `telegram-discover-chats`, `telegram-save`, `telegram-test`, `telegram-set-enabled`, `telegram-remove` | `TelegramService`; saved token is never returned |
| Daemon lifecycle | `shutdown-engine` | daemon-only, accepted only when launched with `--allow-shutdown`; not exposed by Qt UI allowlist; used by `dev.py launch` for an idle engine still running old code |

OS intents stay local to the UI: the in-app VideoPicker selects video paths, QDesktopServices opens the managed folder or fixed BotFather URL. They do not enter the engine command router.

The Qt bridge allows 24 ordinary pending requests with capacity up to 32 for control, four ordinary worker threads and two dedicated Stop/List threads. Qt's 50 ms timer drains bounded logs (512 mailbox entries), coalesced state/progress and worker results on the UI thread. The view retains at most 1,000 log entries and refreshes filtered log text at 200 ms intervals. Same-row commands are not submitted twice while pending. Stale initial list replies cannot overwrite newer state/job events. Error/credential text is not derived from request dumps.

## Event map

| Event | Producer | Consumers/side effects |
|---|---|---|
| `ready` | daemon/client bridge | UI connection state; protocol/capability check |
| `state` | manager | Qt stream view refresh; deliberately not written to operational journal |
| `log` | manager/engine | UI detail panel and error banner, per-live log file, whitelisted operational journal record |
| `lifecycle` | manager | daemon journal and Telegram formatter/queue; not a direct UI projection |
| `telemetry`, `session_summary` | manager | operational journal/observability |
| `drive-job-state` | engine | pending Drive task UI |
| `download-progress`, `download-complete`, `download-error`, `download-cancelled` | downloader | job progress/event consumers |
| `backend-exit`, `protocol-error` | UI clients/bridge | disconnected/error UI states |

The daemon drops burst technical events for slow clients but does not throttle state or business events. The UI client separately forwards at most 20 technical log events per second to protect the bounded UI mailbox; complete stream logs remain on disk.

## Stream state machine

```text
                       schedule future
Ready --Start----------------------------> Waiting
  |                                          |
  | immediate / schedule due                 | due (20 ms scheduler tick)
  v                                          v
Live <---------------- retry due -------- Retrying
  | \                                      ^
  |  \ recoverable failure / stall /      |
  |   \ resource restart -----------------+
  |                                      
  +-- user Stop --> Stopping --> Stopped
  +-- media target reached ----------> Ended
  +-- hard deadline reached ---------> Ended (degraded)
  +-- permanent/preflight/spawn error -> Error

Waiting --Stop--> Stopped
Retrying --Stop--> Stopped
```

`Ended` and `Error` cannot be started directly; update resets the stream to `Ready`. Active statuses (`Live`, `Waiting`, `Retrying`, `Stopping`, `Finalizing`) block update/delete. Saving a config only preflights and persists it.

Scheduled/retry activations are individually tracked tasks; the tick loop does not await an entire activation batch. A pending scheduled preflight retains its active status, so Start cannot claim it again. Stop cancels that tracked activation before taking the transition lock. Canceled FFprobe/spawn operations reap their owned child; stopping one stream does not wait for another stream's probe. Video-library deletion also respects files currently referenced by preflight, before their configuration has committed.

## Start, schedule and FFmpeg flow

1. UI sends Start for an existing runtime ID.
2. Manager creates one session identity and resets transient counters.
3. Timed-loop sessions use exactly the requested media microseconds. 24/7 sessions have no media target. Once derives its target from source frames/FPS.
4. Scheduled starts are validated with a 60-second late grace window. Future starts are preflighted immediately and an `armed` intent is committed.
5. Before launch, the manager validates config, probes media (or reuses cache only if file size+mtime match), creates a copy-only plan, and applies disk/RAM admission checks for new starts. H.264 or H.265 8-bit `yuv420p`/`yuvj420p` (H.265 is published as enhanced RTMP, `-rtmp_enhanced_codecs hvc1`), progressive CFR up to 60 FPS, valid timestamps and AAC remain hard gates. Incomplete middle/end keyframe sampling, a missing initial keyframe, or an observed GOP over four seconds is logged as a non-blocking advisory; these observations do not silently enable transcoding or mutate the source.
6. A `running` recovery intent is committed **before** FFmpeg spawn.
7. FFmpeg loops the source in legacy modes; once uses stream_loop=0, no output -t, strict decode-error handling and a verified preceding-keyframe input seek on recovery. Both pace with `-re`, copies video, re-encodes AAC audio, emits progress to stdout, technical log to a bounded file, and sends FLV to YouTube RTMPS.
8. Progress updates cumulative `session_media_sent_us` across attempts and periodically checkpoints it. A clean exit/progress end does not imply completion unless the target media clock has been reached.
9. Recoverable exit/stall schedules backoff `(2,5,10,20,30,60)` seconds plus jitter. Permanent media/auth/config failures terminate as Error. A momentary machine problem is never permanent: ffprobe timeouts/start failures (`TRANSIENT_PROBE_CODES`), a failed Job Object assignment, a log file that cannot be created during a session and any unexpected error in a hand-over or recovery all retry the same video. FFmpeg's log tail covers the whole attempt, so once media has been sent only a source that became unreadable (`Error during demuxing` with a data/access reason) is permanent; old decode warnings never condemn a later network drop. Single pass runs with `-xerror`, so there a decode error is the cause of the exit and stays permanent.
10. Stop attempts FFmpeg `q`, then terminate, then kill. A Windows Job Object removes orphaned owned FFmpeg processes if the engine exits.

Timed-loop sessions maintain three distinct time concepts:

- requested/target media duration: completion source of truth;
- planned wall end: nominal schedule/telemetry reference;
- hard wall end: planned end plus the live's recovery budget (`recoveryTimeoutSeconds`, default 30 min), fixed across retries/restarts; a last-resort breaker only — interruptions are made up by playing longer so the media total equals the entered duration. Progress is reported every 1 s and the media position is checkpointed every 2 s, so a power loss replays about 2 s.

## Single-pass source timeline and completion

`backend/single_pass.py` binds size/mtime, frame count/rational FPS and start timestamps. Selected A/V endpoints must agree within max(100 ms, two frames); missing audio timeline or invalid metadata is rejected before save/activation. Frame count comes from metadata or a bounded packet-count fallback. Frame progress advances a unique source cursor, never double-counting GOP replay. Completion requires exit 0, progress=end and all frames remaining from the actual attempt seek, without watchdog/resource/deadline termination. A failed tail with cursor at EOF seeks to a preceding keyframe, never a fresh whole-file loop. Source changes fail recovery. `replay_surplus_us` (persisted as `replaySurplusUs`) counts media sent beyond the source once an attempt really delivers it; when a resume would push it over 2 s, the following keyframe is used if that brings the total closer to the real length, so any number of drops stays within about one keyframe interval instead of adding up.

Once planned wall end is an estimate from the current seek; hardEnd is first actual launch + source duration + recoveryTimeoutSeconds (default 1800, accepted 60–86400), preserved across restart. Late Drive starts receive their full source duration. Exhaustion is Error, not degraded Ended. In every mode a completion or permanent failure whose state write fails enters Finalizing (`pending_terminal`), retries the write every 5 s and never respawns in that process; a due activation that failed without rescheduling itself also waits 5 s. Stop disarms Finalizing. Durable completed/stopped/failed intents restore terminal states without spawning; activation tokens fence Drive handoff retries. Replay at checkpoint/GOP seams remains possible. Local output cannot prove delivery to viewers or YouTube broadcast lifecycle.

## Engine recovery flow

The manager loads `streams.json` and `runtime-state.json`, links them by stable config UID, discards orphan intents, and restores only desired `armed`/`running` sessions. Future armed sessions return to Waiting. Running 24/7 sessions recover immediately. Timed-loop sessions restore cumulative media progress without extending hardEnd. Once restores its validated snapshot/cursor; expired once recovery persists failed/Error, and terminal markers never spawn. The supervisor restarts a dead/unhealthy engine; it does not decide which streams resume.

## Drive download flow

1. UI submits stream input plus a public Google Drive file URL.
2. Engine validates stream fields without requiring a local video and persists a queued job with a short countdown.
3. Single background worker changes state to downloading, streams into a unique `.part` file, reports progress and repeatedly enforces disk reserve.
4. Completion atomically exposes the final managed video, preflights it, then adds or updates the target stream config.
5. Cancel/error removes partial data as applicable; durable queued/in-progress jobs return to queued after engine restart.

Queue and session-intent RAM state changes commit only after the atomic store write succeeds. The Drive worker pauses/retries a failed journal transition (2-second retry interval), and does not advance the side effect ahead of that transition. Drive jobs carry a `resultUid` in the version-2 envelope (version-1 jobs remain readable), committed before config finalization; restart reconciles an already-created config UID instead of creating a duplicate after interrupted queue removal. Existing jobs without the field remain readable.

Cancellation is supported during queue/download. Once `finalizing` commits, `cancel-drive-job` returns `DRIVE_JOB_FINALIZING`; Qt disables that action through handoff/activated. A cancellation failure is displayed as a command error, without falsely turning the underlying job into an errored download. Partial cleanup uses the exact owned `.part` path, never a filename-derived glob. Disk admission checks the 5 GiB reserve even when Content-Length is unknown. Qt progress events update bytes/name/total and preserve selected dashboard rows.

Optional per-stream `backupIngest` is ingest failover, not parallel sending: each attempt publishes to one ingest. When `INGEST_FAILOVER_AFTER` (2) consecutive attempts never deliver media (no FFmpeg progress) and the failure is network-related, the session switches to YouTube's backup ingest (`b.rtmps.youtube.com/live2?backup=1`) and logs an operations WARN; the same rule switches back if the backup becomes unreachable. A drop after media flowed resets the count and retries the same ingest; key/source/storage/RAM/process failures never switch. Each session starts on the primary; the projection reports `ingestServer`. At the first launch of a session the engine compares the upload estimate of all streaming sessions (source bitrate + AAC 128 kbps) with the declared `uploadMbps` and logs an operations WARN above 80% (never blocks).

Display-only fields (1.6.0, same protocol): `inspect-video` adds `media` (codec, size, fps, pixel format, audio, bitrate), stream projections add `media` once preflight ran, and `list-videos` adds `disk` (total/free bytes of the video volume, omitted on error). None carries a key or path beyond what the projection already had.

Local and downloaded files use the same media preflight. The Qt client allows 120 seconds for legacy add/update, 300 seconds for inspect-video and once add/update/start, and 30 seconds for other commands. A timeout is not cancellation of an accepted backend request; UI errors preserve the saved/activation-unconfirmed distinction.

Automatic storage maintenance may remove bounded logs, crash/cache/temp data under controlled roots. It never removes completed user videos. Explicit video deletion is restricted to unused files inside the managed video directory.

### Once Drive activation and handoff

Ordinary saves queue unarmed jobs. Explicit Save & activate sends activate=true plus activationId in queue-drive-stream, committing job and armed intent atomically before replying; it cannot lose activation to a download that completes before a second request. Explicit Start(jobId, activationId) can separately arm an existing pending job. Finalizing commits downloadedPath/resultUid, then config, then handoff/configCommitted, then Start with the same activationId, then activated. Handoff retry checks the exact expected config and durable session token. Stop(jobId) durably stops any matching active session and disarms the download; cancellation remains separate. Activated aliases are hidden and reconciled at restart. Save-only once jobs commit config and remove the job without Start, including when late. Local Save & activate performs save then explicit Start; activation failure clearly states that config was saved but activation is unconfirmed. Drive Save & activate commits both intentions in one queue transaction.

## Playlist flow (1.7.0)

A stream with 2–200 local videos (`playlist`, `playlistOrder` sequential|shuffle; `video` mirrors the first) plays one FFmpeg attempt per video (`-stream_loop 0`, optional `-ss`). At save and at Start every video is preflighted (copy-only rules, durations); at launch only the current one (the others are not even required to exist), and a missing, unreadable or changed video is skipped with an operations WARN (all unplayable ends the session in Error). The pass order is fixed per pass (shuffle never repeats the previous pass's last video first). A clean exit at the end of a video (exit 0, progress end, position within 1.5 s of its duration) is a *transition*: status stays Live, the next video launches immediately through the scheduler, it is not a retry or an outage, and it emits no `started`/`recovered`. The silence between two videos (process exit to first media, minus media already reported) moves `plannedEnd` forward (clamped to `hardEnd`); a timed session makes the gap up by playing longer within its recovery budget (its `hardEnd` stays put); `playlist_once` moves its `hardEnd` by the measured gap. A failure inside a video retries that video from its real preceding keyframe: the recorded position (which only lags what was sent, progress every 1 s) minus 0.5 s is resolved with ffprobe (`keyframe_at_or_before_us`, `-read_intervals T%+#1`) and the attempt starts and is accounted from that keyframe (`-ss` + 1 ms), so a drop replays about a second instead of ~6 s; a playlist single pass balances accumulated replays like single-file once, and an attempt that never connects leaves the recorded position untouched; if the keyframe cannot be resolved the old 5 s margin is used (replay, never skip). Timed playlists complete by cumulative media like single-file timed loops (cutting the last video on time); `once` with a playlist (`playlist_once`) completes only when the last video of the pass ends — never by a media total that replays would inflate — and its hard end is list duration + `recoveryTimeoutSeconds` (single-file `once` keeps the frame-cursor machinery). The intent persists `playlistOrder`, `playlistPosition`, `playlistPass`, `playlistOffsetUs`; restore validates them and otherwise restarts the list. Projections add `playlistIndex`, `playlistCount`, `playlistCurrent`, `playlistNext`.

### Drive links in a playlist (1.8.0)

The playlist editor takes Google Drive links pasted (or typed, then Enter/“Tải về”) into its link box; there is no separate download step and nothing waits for the live. `drive-fetch-add` returns one item per link at once (malformed and folder links are errors immediately) and each item runs: link check (`Range: bytes=0-0`, ~1 s: shared publicly, video file name, size, and disk room for everything still queued while keeping the 5 GB reserve) → download (2 at a time, 3 bounded retries 5/15/30 s for timeouts, dropped connections, HTTP 429/5xx) → early check (after 8 MB, ffprobe reads a copy of the first bytes; a codec/pixel format/resolution/FPS/interlace/rotation/audio-codec blocker stops the download there) → full `inspect-video` check of the finished file. A file that fails the full check is deleted (our copy; the original stays on Drive). Ready files live in the managed `videos/` folder and the playlist stores their local paths, so playback is the ordinary local playlist flow. `drive-fetch-state` snapshots (≤ every 0.4 s, coalesced in the Qt mailbox) drive per-row status and progress; “Xong” is enabled only when every row is a checked local file. Removing a busy row or cancelling the editor (after confirmation) cancels its downloads; closing the whole app does not ask and lets running downloads finish into the library. Items are in memory: after an engine restart the editor marks lost rows for “Thử lại”, and the engine sweeps `*.<id>.part[.head]` leftovers from `videos/` at startup. Results are logged at INFO (category downloads), never as Telegram alerts. The same link fetched again while its file is unchanged is reused without a download. Capability `drive-playlist-v1` is required by the Qt client.

## Speed protection flow (1.7.0)

Send buffer (always): `-send_buffer_size` holds 0.2 s of the video (at least 64 KB, `send_buffer_bytes`), because Server 2012 R2 kept each connection at 18-19 Mbps by itself. FFmpeg passes this option through RTMPS; it ignores `-tcp_nodelay` there. Layer 1 (always): `-readrate_catchup 1.10` lets FFmpeg repay real-time debt after short stalls (bounded so a recovering link is not flooded). Layer 2: every 10 s the engine computes each Live attempt's lag debt = wall time since first accepted media − media sent, keeps 4 minutes of history and projects `speed`, `lagMs`, `slow`. Layer 3 (after 90 s warm-up, confirmed on two consecutive evaluations): ≥2 lives and ≥60% of them slow, or the upload estimate above the declared `uploadMbps`, is a shared slowdown (one `uplink` alert that names uplink, CPU and per-connection limits as possible causes, one `uplink_ok`, never a reconnect; a live that joins later gets no alert of its own); CPU ≥ 90% or a RAM alert is a machine problem (alert only); otherwise the connection is isolated. Layer 4 (`speedGuard` auto; `warn` alerts only; `off` silent): an isolated live with debt ≥ 30 s that never fell from its peak over 2 minutes is reconnected (for a single pass the rest is still played in full; for a timed live the debt counts as airtime, see below) through the transition path (same video/position, no retry count, no failure alerts); at most one live per machine per minute, 10-minute cooldown, 3 per hour, never with < 3 minutes of content left or < 2 minutes to the hard cap; the third reconnect within 30 minutes moves to the backup ingest when enabled; exceeding the budget pauses the guard for that live for 60 minutes with an ERROR. Airtime of timed lives: `attempt_lag_us` (from 2 s up) counts as time on air; the lag left when an attempt ends is added to `slow_airtime_us` (persisted as `slowAirtimeUs`), and `_track_airtime` stops FFmpeg about 2 s before media + airtime reach the entered duration. State and lifecycle `mediaSentMs` include it; the session summary keeps real media and `slowAirtimeMs` apart. Speed logs use category `speed` with a `kind` (`slow`, `slow_reconnect`, `slow_recovered`, `uplink`, `uplink_ok`, `slow_exhausted`) that selects a dedicated Telegram template. Capabilities `playlist-v1` and `speed-guard-v1` are required by the Qt client.

## Deleting many rows (1.8.0)

The livestream and video tables carry tick boxes (`DataTable(checkable=True)`). Only rows the ordinary delete accepts can be ticked (editable lives, unlocked Drive jobs, `deletable` videos); ticks survive paging but drop when a row is hidden by the search, gone or in use. After one confirmation the desktop sends the ordinary `delete`, `cancel-drive-job`, `dismiss-drive-job` or `delete-video` one at a time, goes on past a refusal, reports what stayed and stops when the engine is gone. There is no bulk engine command; the engine's own guards decide for each item.

## Batch scheduling flow (1.8.0)

`batch-save` replaces the draft (`batch-draft.json`, at most 100 rows and 2000 videos; keys sealed like in `streams.json`). A blank key keeps the stored one, `keyFrom` copies another row's, `keyCleared` removes it. After each save the engine judges every row in the background and emits `batch-state` (coalesced in the Qt mailbox): `ok`, `warn`, `error`, `busy` (downloading) or `todo`, plus the busiest moment (source bitrate x 1.37, the network use measured on the VPS). Verdicts carry the table's `revision`; the desktop ignores verdicts about an older table. Checking creates nothing.

`batch-schedule` is an explicit Start command: it answers at once and works through the rows by start time, checking again right before each one, then `add` and, for rows with a time, `start`. A row leaves the draft only after its live is stored and armed; a configuration whose arming fails is deleted again. The row id is the configuration id, so a repeat, a crash or a late autosave cannot create a live twice; rows found armed (or saved, when they have no time) are dropped from the draft at load. Rows without a time are only saved. The draft cannot be changed meanwhile (`BATCH_BUSY`).

Google Drive links in a row are fetched by `DriveFetchQueue` and replaced by the local file in the draft; downloads resume from the draft after an engine restart. Library deletion refuses videos the draft uses.

One key, one live: `StreamManager.start` (`STREAM_KEY_IN_USE`) and the row check refuse a live whose time overlaps an active live, or an earlier row, with the same key.

The table (`streamnexa_ui/batch.py`) never scrolls: rows that do not fit are on the next page. Cells that open a window (video, start) are drawn as buttons; lists and windows open by click only on a line that has a name. Keys leave the desktop's memory once the engine confirms them and never reach the clipboard.

Downloaded Drive files are remembered in `drive-library.json` (`DriveLibrary`: Drive file id -> name, size, modification time in the video folder), so a link used again by another live, an edited row, a repeated import or after a restart takes the existing file once it passes the usual check, without asking Drive. A file downloaded before the index existed is recognised by the exact name and size Drive reports. A changed or deleted file, or a lost index, only means a new download beside it; existing files are never overwritten or removed. Links to one file wait for each other, so it is downloaded once. A single live started from a link uses the same index.

A table changed between a reconnect and the arrival of the stored draft wins as a whole; the two are merged only before the very first draft of the window has arrived.

Excel import and export live in the UI alone; the engine has no command for them. File -> `workbook.read` -> `schedule_file.understand` -> `build_plan` -> (window only when a line is wrong) -> the table is replaced as one undoable change -> the usual `batch-save`, so the engine judges and seals imported rows like typed ones, and nothing starts before `batch-schedule`. Nothing is merged with the old table except the stored key: a live without a key in the file takes over the row uid, hence the sealed key, of the live of that name. An export carries a key mask, never a key. Files are kept in `data/excel`.

## Machine window (1.8.0)

The UI process measures the machine every 2 s on its own thread and writes one line to `logs/thong-so-may_YYYYMMDD.log` every 10 s while FFmpeg runs, else every 60 s (newest 14 files kept; the engine's storage maintenance does not touch them). It exists only while the UI is open; the engine neither needs nor feeds it. Live names, speed and lag come from the UI's last `state`: `speedNow`/`lagNowMs` cover the last 10 s of media (`RuntimeStream.pace_now`), are sent about every 2 s, also while a connection hangs (`_watch_health`), and lead the window; `speed`/`lagMs` stay the slower figures of the speed guard. The on-screen log is hidden until "Hiện log"; the file is always written.  keys, links and FFmpeg command lines are never read. An unreadable figure shows "?" and hides nothing else. Failures never reach the lives.

## Telegram notification flow

Setup is automatic in the Qt client: a complete token (format-checked client-side, debounced) runs `telegram-verify` then `telegram-discover-chats`; discovery returns chats newest first, drops chats the bot was removed from, follows group-to-supergroup migration, and names a `recommended` chat (newest group/supergroup/channel, else newest private). The client fills Chat ID and enables alerts, re-polls every 3 s for up to 120 s while no chat is visible, and still requires an explicit `telegram-save`. Lookups use their own request key so typing is never disabled.

Messages use Telegram HTML (bold/italic only, every dynamic value escaped, link previews off) in one layout: icon + bold status · stream name; one or two facts; a 👉 next step for failures and safe stops; an italic `LiveSolis · host · time` footer. A markup rejection is resent as plain text so no alert is lost. Templates live in `backend/notifications.py` (lifecycle, operational, engine restart, connection test).

Lifecycle events are safe structured metadata emitted by manager. `started`/`recovered` are emitted only when the attempt's first media is accepted by ingest (first FFmpeg progress with output time > 0), never at process spawn; an attempt that cannot reach or is refused by ingest produces only `retrying`, and recovery downtime is measured to that first media. Daemon writes them to the operational journal, formats a user message, deduplicates by event/session key, and queues delivery. A dedicated worker rate-limits sends and retries transient Telegram errors with bounded delays; streaming never waits for Telegram. Supervisor alerts use the same stored configuration on a best-effort basis.

## Durable data map

All paths below are relative to the active data root.

| Artifact | Writer/reader | Content/sensitivity | Durability |
|---|---|---|---|
| `drive-library.json` | Drive fetch queue | Which video in the library belongs to which Drive file; may be lost without harm |
| `batch-draft.json` | batch scheduler | Rows not scheduled yet; keys sealed with machine-scope DPAPI |
| `streams.json` | config store | Stream config; keys sealed with machine-scope DPAPI (`StreamKeyProtected`), legacy plaintext migrated on load in primary and `.bak`; **sensitive**; protected DACL on primary/`.bak` | temp+fsync+replace; validated `.bak`; legacy schema accepted |
| `runtime-state.json` | session store | desired state, session IDs, deadlines, media checkpoints; no stream key/process handles | atomic replace + `.bak` recovery |
| `drive-jobs.json` | drive job store | queued job metadata and stream configuration with the key sealed (`streamKeyProtected`); **sensitive**, including `.bak` (protected DACL); UI projections blank the key | atomic replace + `.bak` recovery |
| `telegram-settings.json` | Telegram config store | machine-bound DPAPI ciphertext and nonsecret metadata; **sensitive** | atomic write, restrictive ACL attempt, tombstone on remove |
| `engine.token` | daemon | local authentication secret; **sensitive** | generated atomically with a protected DACL; re-protected at each start; interactive read only for a SYSTEM engine |
| `engine.heartbeat` | daemon/supervisor | atomic monotonic heartbeat value | replaced periodically; ephemeral |
| `engine.lock` | daemon instance lock | process-owned exclusive data-root lock; no sensitive payload | OS releases lock after close/crash; file may remain |
| `logs/operations.jsonl*` | daemon journal | whitelisted/redacted lifecycle, operations and telemetry | 10 MiB file, 5 backups |
| `logs/engine-daemon.log*` | daemon | daemon transport/delivery diagnostics | 10 MiB file, 2 backups |
| `logs/<live-session>.log*` | `live_log.py` | one file per live session over videos, reconnects and engine restarts (its name is `logFile` in the session intent); `_log(..., stream=...)` routes a line to it, stream key redacted | 10 MiB each, 5 backups; 7 days/512 MiB maintenance, which also removes empty files left by older versions |
| `videos/` | downloader/user | managed completed media and temporary `.part` files | completed video not auto-deleted |

This repository has no relational/document database and no migration framework. JSON readers plus tests are the compatibility layer.

## Schema and identity ownership

| Contract | Authoritative implementation | Shape/identity rule |
|---|---|---|
| Persisted stream configuration | `backend/models.py:StreamConfig.to_persisted`, `backend/config_store.py:ConfigStore._read` | List of PascalCase records (`Id`, `Name`, `Video`, `StreamKey`, `Schedule`, `StartAt`, `Duration`, `Run247`, `Mode`, `Bitrate`); legacy single-object input is accepted; `Id` is stable config UID |
| API configuration/view | `backend/models.py:StreamConfig.to_api`, `backend/models.py:RuntimeStream.to_api`, `backend/manager.py:snapshot` | camelCase configuration plus numeric runtime `id`, status, timing/progress projections; numeric runtime IDs are distinct from persisted UIDs |
| Session journal | `backend/session_store.py:SessionStore.save`, `backend/manager.py:_persist_intent` | Version 4 envelope keyed by config UID; armed/running plus once completed/stopped/failed; sourceSnapshot/sourceCursorFrame/activationId/requestedStartAt; existing deadlines/media/telemetry remain; older records readable |
| Drive job journal | `backend/drive_job_store.py:DriveJobStore.save`, `backend/engine.py:queue_drive_stream` | Version 2 envelope keyed by job ID; stream config, queue/target/result identity plus armed/activationId/downloadedPath/configCommitted and handoff/activated; older jobs readable |

Client projections (`list`, `state`, add/update results) use `StreamConfig.to_view`: `streamKey` is always empty, plus `streamKeyConfigured` and a 4-character `streamKeyHint` for keys of 12+ characters. `update` and Drive replacement (`targetId`) with a blank key keep the stored key; new configurations still require one.

Once persisted configs add PlaybackMode and RecoveryTimeoutSeconds; legacy persisted key sets remain unchanged. API configs expose playbackMode and recoveryTimeoutSeconds; views add sourceDurationMs/sourcePositionMs/completionPending/requestedStartAt/actualStartedAt. Qt consumes dictionary projections, including attempts and recovery downtime. Command-name checks alone are not full parameter/result-schema validation. The numeric runtime ID must not replace the stable UID used to associate recovery intents after restart.
