# Architecture validation and migration evidence

## Current version: 1.8.0 — 2026-12-25 (source; not packaged yet)

### 1.8.0 real VPS and YouTube — 2026-12-24/25

Operator's VPS: Windows Server 2012 R2 Datacenter on QEMU, 4 vCPU 2.4 GHz, 8 GB RAM, running from source. Lengths are what YouTube shows; engine figures come from its logs. This supersedes the "not verified" notes below for the points it covers.

| Live | Wanted | YouTube |
|---|---|---|
| Timed, one 4K H.265 video | 10:00 | 10:00 |
| Single pass, one 1080p 20.5 Mbps video | 10:00 | 10:02 |
| 24/7 list, stopped by hand after 15:52 | - | 15:51 |
| Timed list mixing 4K and 1080p | 15:00 | 14:42 |
| Single-pass list mixing 4K and 1080p | 16:00 | 14:40 |
| Timed list, two 1080p videos (batch) | 25:00 | 24:59 |
| Single-pass list, three 4K videos (batch) | 6:00 | 5:58 |
| Six at once: timed list, five 1080p videos | 1:00:00 | 59:58 |
| Six at once: single-pass list, five 1080p videos | 50:00 | 49:59 |
| Six at once: timed list, three 4K videos | 45:00 | 45:01 |
| Six at once: single-pass list, three 4K videos | 6:00 | 6:03 |
| Six at once: 24/7 lists, 1080p / 4K, stopped after 2:34:50 / 2:34:46 | - | 2:34:50 / 2:34:43 |

- With the send buffer sized from the bitrate, five lives of 20-24 Mbps ran together at 0.99-1.01x; the same 20.5 Mbps video had run at 0.89x before it. H.265 as enhanced RTMP `hvc1` was accepted.
- Five lives: 25% CPU on average (32% peak), 145 Mbps on the wire for 106 Mbps of source, at most 0.02% of segments sent again. The network use is about 1.37 times the source bitrate (small RTMPS records).
- Mixed lists came out 18 s and 80 s short on YouTube although all media was sent without a reconnect; lists of one kind were within 2 s. Mixing is the likely cause, seen in one run each, not proven. The app warns and does not refuse.
- Batch scheduling armed two lives that started on their minute; eight Google Drive videos were downloaded and checked on that host.

- Six lives: 26% CPU on average (47% peak, when several 4K lives change video in the same second), 149 Mbps on average, 186 at most; no reconnect in 125 hand-overs of 0.16-0.23 s.

Not verified there: network loss and reboot during a live, more than six lives at once, the MSI. Telegram delivery failed on that host because its token is rejected.

### 1.8.0 Excel replaces the table, Drive files are remembered — 2026-12-25

- Tier 1 in parallel groups: 346 backend (6 new), 50 packaging/devtools, 130 client/Qt, audits, both smokes; nothing skipped. The client/Qt group and both smokes were repeated after the last fix below.
- Tier 2, real window and real engine, cuts of the operator's videos over a local Drive stand-in: a schedule imported, corrected and imported again, then a third time after the engine was killed and restarted. Every import became the whole table, keys were kept by name, and each video was downloaded once in all. The third import first showed four lives instead of two: a table changed right after a reconnect was merged with the old draft (older than this feature, manual edits too). Fixed with a test; repeated with the right result.

Not verified: Server 2012 R2, real Google Drive with this version.

### 1.8.0 Excel import for batch scheduling — 2026-12-25

The choice between adding, updating and replacing described by this entry's first version no longer exists.


- Tier 1 in parallel groups: 340 backend, 50 packaging/devtools, 126 client/Qt (27 new, with 400 randomly damaged workbooks; a longer run of the same test, 24,000 workbooks, found nothing after the one gap it had shown was closed), audits, both smokes (now with an Excel import); nothing skipped. After the last cosmetic edits the client/Qt and packaging groups and both smokes were repeated.
- Real Excel (Office 16) on this machine: the template opened without repair, its formulas calculated to the stored results, lists and validation accepted typed values. A template filled by Excel (typed cells and date/time formulas) was imported in the real window with the real engine over loopback ingest: 4 good lines imported, 1 bad one refused; 3 lives started 0.05-0.12 s after their time and played (timed 8 s, a folder 24/7 stopped by hand, a two-video single pass), 1 was saved for a manual start; no key in any file of the engine. The CSV saved by Excel gave the same rows except seconds, which that format drops when the cell does not show them.
- Toolbar reduced to three buttons afterwards (interface only): 127 client/Qt (1 new), 50 packaging/devtools and both smokes repeated; the engine was not touched.

Not verified: Server 2012 R2, Google Sheets and LibreOffice exports (only hand-made files in their style), a packaged build.

### 1.8.0 LiveSolis name and logo, no log page — 2026-12-25

- Tier 1 in parallel groups: 340 backend, 50 packaging/devtools (1 new), 99 client/Qt (3 new; the 2 tests of the removed log page went with it), audits; nothing skipped. Both smokes first failed because they expected 5 pages; with the expected number set to 4 they pass.
- Tier 2: a configuration with a sealed stream key written by the previous commit opened in this version with the key intact; the smokes open the real window from source and through `run.bat`.
- Logo: own 3D render, `build/assets/livesolis.ico` (9 sizes, the ones up to 40 px drawn separately for legibility) and `livesolis.png` (512 px).

Not verified: a packaged build (new `LiveSolis.exe`, MSI upgrade over an installed StreamNexa 1.7), Server 2012 R2. The name was only looked up quickly on the web; no trademark search.

### 1.8.0 one log file per live — 2026-12-25

- Cause: every FFmpeg start had its own file, so six real lives left 131 stream logs, all but one empty (78 from one 4K 24/7 list of 2-minute videos). Now one file per session.
- Wrong or misleading reports corrected on the way: a slow live blamed the upload; "Đường truyền quá tải" for a cause that is only likely; a promised reconnect the limits rule out; 0 reconnects after a manual stop; a deviation of minus one hour when merely scheduled; a stall logged up to a whole video late; the time the engine was off left out of the interruption; the announced end not moved after an interruption; a live that expired while the engine was off ended silently; empty `requestedStartAt` after a restart.
- Tier 1 in parallel groups: 340 backend (16 new), 49 packaging/devtools, 98 client/Qt, audits, both smokes; nothing skipped. In the full run `test_timed_live_on_a_slow_link_ends_on_time` missed its 1.0 s tolerance by 3 ms and passed alone. Four runs each side by side: this version 4/4, the previous commit 3/4 (31.17 s), so it is existing jitter on a busy machine; the tolerance is unchanged.
- Tier 2, real daemon process on temporary data with cuts of the operator's 1080p videos, six lives in the three modes over loopback ingest, one connection dropped and the engine killed once: six stream logs, each continued after the restart, no key in any file. The interruption shown includes the seconds the engine was off.

Not verified: Server 2012 R2, a packaged build.

### 1.8.0 deleting many rows — 2026-12-25

- Tier 1 in parallel groups: 324 backend, 49 packaging/devtools, 98 client/Qt (7 new), audits, both smokes; nothing skipped.
- Tier 2, real window and real daemon on temporary data, five runs: of 12 lives the 2 armed ones could not be ticked and stayed, 10 were deleted; of 5 videos the 2 in use stayed on disk, 3 files were removed.

Not verified: Server 2012 R2.

### 1.8.0 live speed in the machine window — 2026-12-25

- Tier 1 in parallel groups: 324 backend, 49 packaging/devtools, 89 client/Qt, audits, both smokes; nothing skipped. A later wording threshold in `monitor.live_state` was covered by the client/Qt group and the native smoke only.
- Real FFmpeg on copies of the operator's videos, three lives, a report every 1.4-1.6 s: smooth 1.00x; throttled to 0.8x read 0.77x; hanging fell to 0.01x with 12.8 s of lag; recovery read 1.10x. A slowdown was visible after 4.2 s (before: a figure every 20 s, frozen while the connection hung).

Not verified: Server 2012 R2.

### 1.8.0 batch scheduling — 2026-12-25

- Tier 1 (all `manage.py verify` steps as parallel groups): 323 backend (18 new), 49 packaging/devtools, 87 client/Qt (21 new), audits, both smokes; nothing skipped.
- Tier 2, real window against the real daemon on copies of the operator's videos: 20 rows pasted, one key conflict found, app closed after 4 of 19; all 19 were armed, the conflicting row stayed in the draft, no key in any JSON or log; same state after the engine was killed. This ran before the airtime change below.
- Tier 2, on air: five batch rows after an engine restart, loopback ingest: started 0.08-0.24 s after their time, full length; the one throttled to 0.89x stayed on air 39.9 of 40 s.
- Found on the way: a speed reconnect did not count the 1-2 s a working connection stays open while FFmpeg sends its queue (`_bank_airtime`).
- `test_isolated_slow_link…` failed intermittently on a busy machine (up to 43.3 s for 40 s). A trace showed 40.07 s of media time: `RtmpLab.connected_seconds` counted the handshake (1.4 s per connection under load) and overlapping connections twice. It now starts at the first media and takes the union; the tolerance is unchanged. 8/8 failures under load became 9/9 passes.
- Three existing tests let two simultaneous lives share one key, which `STREAM_KEY_IN_USE` now refuses; each live there has its own key.
- Known, cosmetic: `requestedStartAt` in the session summary is empty for a timed live whose schedule was restored after an engine restart.

Not verified: Server 2012 R2, real YouTube with batch-created lives, a real Google Drive download from the table, a packaged build.

### 1.8.0 machine window — 2026-12-24

Evidence (Windows 11): all `manage.py verify` steps as parallel groups — 305 backend, 49 packaging/devtools, 66 client/Qt (11 new), audits, and both smokes; the smokes open the window with the app through Qt and `run.bat`, check a written log record and reopen it from the sidebar. Rendered on a 1920x1032 work area beside the app without overlap. One reading took about 80 ms of CPU before the thread walk was trimmed (every 2 s). Not verified: Server 2012 R2 (only documented calls that exist there are used), a packaged build.

### 1.8.0 slow connections on the real VPS — 2026-12-24

Operator logs of four real lives (Server 2012 R2 on QEMU, 4 vCPU, 8 GB; YouTube): no drops. While a 20.5 Mbps video played, each of three lives was held at 18-19 Mbps for the whole 10 minutes (0.89x, 0.89x, 0.94x); videos up to 16.1 Mbps ran at 1.00x. YouTube's lengths equal the connected wall time: 1:01:16, 1:01:17 (entered 1:00:00) and 50:36 (a 50:00 list); an undisturbed 10:00 single pass shows 9:59.
- It was not the shared uplink: four lives at 57 Mbps ran cleanly, the two others did not speed up when the third moved to a lighter video, and the host uploads 416-456 Mbps to Cloudflare. A 64 KB send buffer over the measured 23 ms round trip gives about 19 Mbps after RTMPS overhead. That cause fits but is **not proven** until the same video runs at 1.00x there.
- FFmpeg writes RTMP in chunk-sized pieces (64-byte average TLS records against its own listener). Coalescing patches (Justin.tv 2012) need a private FFmpeg build and were not merged; `send_buffer_size` is FFmpeg's own option. Checked over RTMPS: with 4 MB, FFmpeg hands over about 3 MB more to a peer that stopped reading.
- A fixed 1 MB buffer was tried and rejected: with low-bitrate video it held seconds of media that is lost when a slow connection closes.
- Changed expectations: `test_short_stall…` and `test_isolated_slow_link…` used to require the full media however long it took; they now require the connected time to equal the entered duration.
- Tier 1 (all `manage.py verify` steps as parallel groups): 305 backend, 49 packaging/devtools, 55 client/Qt, audits and both smokes, nothing skipped.
- Tier 2 (copies of the operator's real videos, loopback ingest, five lives at once): timed 70 s lives at a throttled 0.89x stayed connected 70.7 s and 70.3 s (list), 70.2 s at full speed; single passes delivered the whole 26.1 s video, taking 26.2 s at full speed and 32.0 s throttled.

Not verified: the new buffer on the VPS and against YouTube; how YouTube counts a disconnection.

### 1.8.0 exact lengths, H.265 — 2026-12-24

Operator decisions: lengths must be right without any manual step, so the "Hiệu chỉnh" button, its commands, store and hidden offset are gone; H.265 8-bit is accepted (copy, enhanced RTMP `hvc1`). The operator's sources: 1080p H.264 High 20 Mbps CBR, 4K H.265 Main 5.1 `hvc1` 23/25 Mbps; both 30 fps CFR, closed GOP 60, 2 B-frames, AAC 384 kbps 48 kHz stereo, MP4 faststart; target host is a Server 2012 R2 VPS.

- Defect: single-pass replays added up (8 drops in 50 s: +6.4…+15.9 s) and every failed playlist reconnect stepped back one more keyframe interval. `balanced_resume_us` and a position that only delivered media can move fix both.
- Clips encoded to that specification (NVENC p7, 50 s of content), loopback ingest, every mode × {no fault, 8 drops, 15 s outage} × {1080p, 4K}: 18/18 within −1.4…+1.7 s; without a fault ≤ 0.24 s. Timed lives lose about 0.18 s per drop (media in flight when the connection dies).
- Real daemon, FFmpeg pacing removed so full lengths fit a test: a 30-minute source looped to 01:25:00 in H.264 and H.265 (+0.14/+0.03 s), a mixed 60-minute list (+0.11 s), and copies of real 10-minute 1080p videos looped to 25 min, as a 30-minute list and once (≤ 0.21 s).
- VPS profile: engine, FFmpeg and receivers confined to 2 CPU cores, 3 lives with 8 drops each: 1080p and 4K within 1.3 s. PE scan: FFmpeg, backend runtime and venv declare nothing newer than Server 2012 R2; in the UI runtime only PySide2's own `d3dcompiler_47.dll` and `ucrtbase.dll` are flagged.
- Tier 1: 301 backend, 49 packaging/devtools, 55 client/Qt, audits and both smokes, nothing skipped.

Not verified: YouTube itself (its displayed length, H.265 acceptance for this account, whether an outage counts in the archive), a real Server 2012 R2 host, a packaged build.

### 1.8.0 recovery faults — 2026-12-24

Each defect was reproduced on the old code first (`test_recovery_faults.py`, plus two real-FFmpeg sessions in `test_live_playlist_speed.py` that end in Error on the old code):
- A video missing anywhere in a playlist ended the whole live at the next hand-over; now only the next video is checked and a missing one is skipped. FFmpeg's working folder is the current video's, not the first one's.
- A harmless decode warning left in FFmpeg's log tail turned a later network drop into a permanent error; see the rule in DATA-FLOW.md.
- One failed state write while a live ended left it "Live" without FFmpeg forever; the verdict is now kept in Finalizing and committed when the file is writable.
- A single-pass activation that could not write its state was retried every 20 ms; it now waits 5 s.
- Smoke tooling: `process_tree` trusted parent PIDs, which Windows reuses, so cleanup could terminate an unrelated process. The likely (not proven) cause of one verify run that was silently terminated after its last smoke had finished; children must now be younger than their parent.

Evidence (Windows 11): all `manage.py verify` steps as parallel groups — 302 backend, 49 packaging/devtools, 54 client/Qt, both audits, both smokes, nothing skipped. Real daemon on copies of real 1080p 13-14 Mbps videos, loopback ingest: engine killed at 15 s with the list's other video deleted → 40.50/40 s received; `runtime-state.json` locked by another process while a 20 s live ended → Finalizing, then Ended after release, 20.2 s in one part. Not verified: real YouTube, Server/Windows 10 targets, a packaged build.

### 1.8.0 first real VPS (Windows PowerShell 4 era, taken for Server 2012 R2) — 2026-12-22

- Failure reported by the operator: run.bat printed only "The system cannot find the path specified." and then could not find `.venv\Scripts\pythonw.exe`. Cause: without the Universal C Runtime the extracted python.exe ends with 0xC0000135; `if errorlevel 1` does not catch negative codes (reproduced), so setup was taken for finished.
- Fix: exit codes are compared with 0; when `System32\ucrtbase.dll` is absent run.bat installs Microsoft's KB2999226 (pinned SHA-256, administrator prompt) before anything else and says when a restart is needed. A publisher root unknown to an old Windows falls back to comparing the interpreter with the pinned archive.
- Simulated on Windows 11 with the real run.bat (restart needed, update refused, unloadable Python, install without curl/tar). The VPS then confirmed the missing runtime, and wusa.exe failed with 1058 (Windows Update service disabled), so the package is now extracted and installed with DISM, which does not use that service; its manifest requires only 6.3.9600.16384, not KB2919355. The DISM installation itself still has to be confirmed there.

### 1.8.0 endurance — 2026-12-22

- Soak 1 (60 min, 5 lives, 14 drops, real daemon/FFmpeg, loopback ingest): two timed lives 3600.1/3600 s, engine private memory 32–37 MB with no growth, no traceback. **It found a defect:** at minute 47 the machine stalled during a playlist hand-over, FFmpeg exited before `AssignProcessToJobObject` (error 5), and the live was ended as a permanent error.
- Fix: momentary launch problems always retry (Job Object assignment, ffprobe timeout/start, log file during a session, unexpected errors in hand-over or recovery); a busy probe no longer skips a playlist video. A finished playlist video also resets the retry back-off, which short videos could never do (seen in soak 2: waits had climbed to 60 s).
- Soak 2 (after the first fix, before the back-off change; 30 min of media in 38 min, 6 lives, 997 connections, 40 killed FFmpeg, 11 drops, 9 CPU bursts): every live ended normally, none went to Error. Timed lives +1.0…+5.7 s; a 28-video single pass +12.8 s over its many interruptions (about a second replayed each time). Engine private memory at most 39 MB.
- Regressions: `test_manager.py` (unprotected FFmpeg, early exit, busy machine, log file, unexpected error, back-off reset).

### 1.8.0 unattended operation from source — 2026-12-22

- The first run.bat installation offers the background task once (`dev.py autostart`, elevation through `shell_execute_elevated`). Trial on a clean copy: the supervisor started the engine in 3 s, a killed engine was back in 1.4 s, the app attached to that same engine and closing it left the engine running. The elevation prompt, the registered SYSTEM task and a real reboot were **not** exercised (they change Windows and need the operator); the task XML is validated by Task Scheduler in memory.
- After an update, an idle engine with old code is replaced when the app opens (`replace_idle_engine`; trial: new engine, one listener, app connected in 3.3 s; the next start changed nothing). A live, schedule or Drive job keeps the old engine.
- Pillow and the icon generator were removed; the icon is a tracked file.
- All `manage.py verify` steps passed as parallel groups: 280 backend, 46 packaging/devtools, 54 client/Qt, both audits clean, both smokes.

### 1.8.0 one-click setup on a clean machine — 2026-12-22

A clone carries no runtimes and no FFmpeg. Before this change `run.bat` prepared both Pythons but never FFmpeg, so a fresh clone ended in "Missing development runtime. Run: run.bat" forever; it also installed the audit/build tools everywhere and could not see a half-finished setup or libraries changed by `git pull`. Now `dev.py check` (about 0.1 s before each start) compares the checkout with `.runtime/setup-state.json`, and setup installs only what running needs, FFmpeg included (`build/private_ffmpeg.py`, archive and executables pinned by SHA-256).

Evidence (Windows 11, copies of the source without `.venv`/`.runtime`/`bin`, path with a space, PATH reduced to System32, own engine port): the real `run.bat` installed everything in 167 s and started the UI window and engine; a second start took 0.3 s and installed nothing; deleting `ffprobe.exe` after an interrupted setup was repaired by the next `run.bat`, which then started the app; with curl and tar unavailable the .NET fallback fetched and unpacked the runtime. Regressions: `FirstInstallTests` in `tests/test_devtools.py`.

All `manage.py verify` steps were run as parallel groups: 280 backend, 43 packaging/devtools, 54 client/Qt tests, version gate, pip check, UI-runtime audit, source and BAT smokes passed. The backend audit step was red that day (Pillow 13.0.0, CVE-2026-137940, no fix released); Pillow only drew the icon, so the icon is now a tracked file, the generator and Pillow are gone, and the audit is clean without an exception.

Not verified: a real VPS or Windows Server edition (the fallback path was simulated on Windows 11; Server Core lacks AVICAP32.dll that FFmpeg imports).

Cleanup in the same change: `docs/reviews/` and the 1.6.0 screenshots were removed (Git history keeps them) along with unused imports and definitions.

### 1.8.0 pre-packaging acceptance (real run) — 2026-12-21

Black-box (each scenario its own real daemon process and data root under `.runtime/tmp`, real protocol, real FFmpeg, loopback RTMP receivers and loopback Drive; lengths = what the receiver got):
- Save/validation/CRUD: saving leaves the live Ready with no FFmpeg; the key is never returned (hint only) nor stored/logged in clear text anywhere under the data root; bad key characters, missing video, yuv444p video and a malformed duration are refused at save with their codes; an edit with a blank key keeps the saved key; delete works.
- All modes at once on one engine: timed single 45 s → 45.10 s, timed shuffled playlist 50 s → 50.13 s, single-pass video 20 s → 20.00 s, playlist single pass 30 s → 29.98 s; lifecycle exactly 4 started / 4 completed.
- Schedule: an armed schedule survived an engine kill, started +0.6 s after its time and lasted 15.12/15 s.
- Guards: editing, deleting or double-starting a running live is refused; Stop ends it at once; a new Start is a fresh full 20 s session.
- 24/7 keeps running through a drop and loops the source. Single-video Drive job armed before download: downloaded, saved, streamed 20.00/20 s, job left the queue.
- Incidents: production speed-guard thresholds over 9 min (one live at ~55 % bandwidth) — slow → one reconnect → recovered, slow live delivered 540.2/540 s (made up instead of the 523.6 s cut of 1.7.0), healthy live 540.1 s, no uplink misdiagnosis; power loss (engine killed, down 20 s) in every mode +1.5…+2.4 s; Drive playlist end-to-end (private link verdict 0.44 s, 10-bit stopped after 12.4/50.7 MB, crash leftovers swept).

Real UI (the Qt app driven with mouse and keyboard against an isolated engine on port 39891): pasting 5 Drive links with Ctrl+V showed every verdict within a second (3 ready with durations, "Link chưa chia sẻ công khai", "Định dạng không phát được" with the full reason under the list), "Xóa các video lỗi" enabled "Xong", the form showed "✓ Đủ điều kiện phát · 3 video · 00:00:45", Save & start streamed 44.98/45 s with the current/next video in the detail card; a local video chosen in the in-app picker (engine-verified chips) was saved without starting, started from the table, the window was closed mid-live and the live still delivered 30.25/30 s; Stop, delete (files kept, now deletable), library delete, log page, Telegram page and the network dialog behaved as designed. No file outside the checkout and no StreamNexa registry key was written (an existing `HKCU\Software\QtProject` key belongs to another Qt 6.12 tool, not to the Qt 5.15 app).

Defects found and fixed: the "Đã phát" counter and progress bar stayed at 00:00:00 during a steady live because the engine pushed state only on status changes (now a state at most every 2 s while media flows; regression `test_progress_reaches_the_ui_while_a_live_runs`); confirmation dialogs showed English "Yes/No" (shared `ask()` with "Đồng ý/Hủy", default "Hủy"); technical events showed ISO timestamps and called every playlist hand-over a connection attempt ("lần thử N"); "đã lên sóng trong 00:00:30" read like a delay (now "— phát đủ 00:00:30"); the Telegram card still described the removed +50 s cap.

### 1.8.0 Google Drive links in playlists

Scope: the playlist editor takes pasted Google Drive links and the engine fetches and checks them while the list is edited (`DriveFetchQueue`, commands `drive-fetch-add/cancel/list`, event `drive-fetch-state`, capability `drive-playlist-v1`; protocol unchanged at 4). The playlist editor was redesigned: local videos and Drive links side by side, one table with per-row status/progress, a short error headline plus the full reason for the selected row, retry/remove/remove-failed, “Xong” only when every row is checked and local.

Evidence: `manage.py verify` exit 0 — version gate 1.8.0, pip-audit clean (both runtimes), **273 backend, 37 packaging/devtools, 53 client/Qt tests**, source and BAT smokes (both now paste Drive links in the compiled-path smoke). `test_drive_fetch.py` (13 tests, loopback Drive serving real clips): parallel fetch to ready with engine-checked durations, malformed/folder links refused without network, sign-in page and non-video name refused at the link check with no body downloaded, a 10-bit file stopped by the header check long before its end, a small 10-bit file with its index at the end refused by the full check and deleted, two HTTP 503s and a dropped body retried to success, retries bounded at 3, low disk refused before any download, cancel leaves nothing, at most 2 concurrent downloads, an unchanged fetched file reused, fetched files saved as a playlist, startup sweep removes only partial names. Qt (`test_qt_ui.py`): a paste (not a button) starts the download and ignores non-link lines, progress/queued/verifying/ready rendering, gating of “Xong”, error headlines and detail, retry and cancel of busy rows, confirmation before stopping downloads (none while the whole app closes — that path crashed Qt in the first test run and was fixed), engine restart marks rows lost, a late reply after close cancels what it started, offline engine. Source smoke drives the paste path too.

Black-box acceptance (real daemon, protocol, FFmpeg; loopback Drive and ingest): a folder link failed instantly; the private link's error and both small good files' ready state reached the UI 0.47 s after the paste; a 6 s lossless 10-bit file was stopped after 12.4 MB of 50.7 MB; the two good files became the only files in `videos/`, were saved as a single-pass playlist and streamed 3.08 s + 4.08 s in order; results were journaled at INFO; killing the engine mid-download left a `.part` that the next start removed while keeping the finished videos, and the restarted engine reported the lost item as unknown.

Defects found and fixed while testing: closing the main window asked the editor's stop-downloads question during shutdown and crashed Qt; the skipped-text note counted words instead of lines; error reasons were elided mid-sentence in the table; a crash could leave `.part` files forever; a reply arriving after the editor closed would have updated a closed window and left its downloads running.

Exact-length rule (same version, operator decision): in every mode the live must last the intended length within a few seconds whatever happens, so interruptions are made up instead of cut. The fixed +50 s timed cap (which cut a live short after any interruption longer than ~50 s, and which 1.7.0 had also moved with every playlist hand-over) is replaced by planned end + the live's recovery budget (default 30 min) as a last-resort breaker; progress is reported every 1 s and the position checkpointed every 2 s (was 2 s / 5 s). Evidence (loopback ingest, real FFmpeg): a 70 s network loss (ingest refusing connections) in a 20 s timed live → 20.14 s received; slow hand-overs (gaps 8.7 s) in a 12 s timed playlist → 12 s received, normal completion; the breaker still ends a live that cannot recover at its fixed hard end (budget shrunk to 4 s/3 s in tests); a restart 5 min after the planned end with 8/10 min sent resumes the remaining 2 min. Black-box power loss (real daemon killed hard mid-live, down 20 s, restarted): timed 40 s → 41.53 s, single video 30 s → 32.16 s, playlist single pass 23 s → 25.16 s (the ~2 s replay since the last checkpoint; nothing skipped). The speed-guard live tests once flaked (1 in 3) because their shrunk 2 s slow threshold sat inside the 2 s progress noise of a healthy live; their thresholds now sit above it (production thresholds 15/30 s are unaffected) and passed 5/5.

Duration accuracy audit (same version; loopback ingest, real FFmpeg, received media = sum of parts − 0.08 s FLV overhead each, drop = ingest connection cut at 45 % with production-like 2 s backoff). Before the fix: timed single +0.06/+0.09 s (no drop/drop), timed playlist −0.03/+0.79 s, once single −0.01/+0.16 s, playlist single pass −0.02/**+5.40 s** (the fixed 5 s resume rewind replayed ~6 s per drop). After resolving the real preceding keyframe: timed single +0.06/+0.03 s, timed playlist −0.03/+0.10 s, once single −0.01/+0.43 s, playlist single pass −0.02/+1.41 s; the drop regression (12 s video cut at 8.8 s) now replays 0.72 s instead of 5.9 s and still skips nothing. Wall time exceeds media by the outage/hand-over time (≈3 s per drop, ≈0.3–0.45 s per hand-over); whether YouTube's archive counts that wall time is not documented by YouTube and is not verifiable on loopback — the media clock (what YouTube actually receives) is the controlled quantity.

Not verified here: real Google Drive (quota pages, very large files, the `Range` answer of the real endpoint — a server ignoring ranges is handled by reading only headers), a packaged build of 1.8.0.

### 1.7.0 playlists and speed protection

Scope: playlists of 2–200 local videos (sequential/shuffle; timed, 24/7, single pass) and four-layer slow-ingest protection (bounded FFmpeg catch-up, lag debt, cause diagnosis, bounded auto-reconnect with backup escalation; operator mode auto/warn/off in `engine-settings.json`, edited from the Upload KPI → Đường truyền). Capabilities `playlist-v1`/`speed-guard-v1`; protocol unchanged (4).

Evidence (Windows 11, project FFmpeg 9.0.1): `manage.py verify` exit 0 — version gate 1.7.0, pip-audit clean (both runtimes), **259 backend tests incl. 10 loopback live sessions, 37 packaging/devtools, 48 client/Qt**, source and BAT smokes. Loopback measurements (`test_live_playlist_speed.py`, receiver parts include ~0.08 s FLV overhead each): single pass 3.08/4.08/5.08 s with hand-over gaps 0.34–0.38 s at the relay and deadlines extended by 0.76 s in total; timed 12 s list loop 3/4/3/2 s cut on time; a drop 8.8 s into a 12 s video resumed inside it (9.09 s) then the next video (3.08 s); an 8 s full stall in a 45 s session caught up to end at 48.3 s wall with 1 attempt; an isolated link at ~half bitrate produced slow → one reconnect → recovered with 40 s delivered over 2 parts while the healthy neighbour was untouched; two throttled lives produced exactly one uplink alert and its all-clear, no reconnect.

Black-box acceptance (real daemon process over the protocol, loopback labs): playlist single pass projected 1/3→3/3 with next-video names and hand-over gaps of 0.06 s at ingest, lifecycle `started, completed` only; a hard engine kill 14 s into a 20 s video restored the session on the same video and resumed within the replay bound (checkpoint 5 s + rewind 5 s; parts 14.1/14.08/3.08 s, nothing skipped); settings survive a restart and reject unknown modes; a missing playlist video is rejected at save naming its position. Production thresholds over 9 minutes (one live on a link at ~55 % of its bitrate, one healthy): slow alert at 113 s, reconnect at 164 s, recovered at 174 s, healthy live 540.2/540 s untouched, Telegram notifications queued. The throttled timed live still reached its +50 s cap (523.6/540 s delivered): a link at 55 % accumulates more debt than the cap allows before any reconnect can help; shortening the stuck window from 3 to 2 minutes (and requiring the debt to stay ≥ 15 s for that whole window) raised delivery from 512.8 s in the first run.

Release (`manage.py release`, exit 0): 260 backend + 37 packaging/devtools + 48 client/Qt tests, source and BAT smokes, Nuitka engine/supervisor/taskctl/checker and Qt UI, WiX MSI with ICE validation, artifact gate (legacy PE scan of 451 files, packaged and extracted-MSI smoke, checker `passed`). The compiled smoke now also drives the playlist source switch and save, the playlist editor (reorder, order toggle) and the network settings dialog. The compiled engine itself (black-box): armed a shuffled playlist (intent order persisted), cancelled it, round-tripped the speed-guard mode, and ran two speed-guard evaluations (ctypes CPU sampling) with no error. Artifacts: StreamNexa-V1.7.0-Qt-x64.msi (SHA-256 f409eb5c…5c87), StreamNexa-V1.7.0-Qt-x64.zip (d89c012e…f0ce). Not verified here: real YouTube ingest, Telegram delivery of the new templates, per-machine install/upgrade/reboot and Server 2012 R2/Windows 10 targets, Authenticode signing.

Defects found and fixed while testing: per-stream "slow" noise before a shared-uplink diagnosis and a false "slow" while debt was being repaid (alerts now need two consecutive evaluations and growing or un-repaid debt); deadline extension counted media already sent (now only the silence); a playlist single pass could end early after a reconnect replay (it now ends only at the last video, with its own recovery budget); the shared-uplink all-clear could flap during one quiet evaluation (found by the release gate; it now waits until every live is within 5 s of real time, and an episode with no live left closes silently); the journal dropped the speed `kind`; `QButtonGroup.buttonToggled` bound the wrong overload in the compiled UI (per-button `toggled`); playlist sessions and speed reconnects are excluded from duration calibration. `-readrate_catchup` had once been removed to avoid bursts; it returns bounded to 1.10.

## Earlier: 1.6.0 (source only) — 2026-12-21

### 1.6.0 native package and MSI — 2026-12-21

`manage.py release` completed green: version gate, pip-audit (both runtimes), 226 engine + 37 packaging/devtools + 44 Qt/client tests, source and BAT smokes, Nuitka engine/supervisor/taskctl/checker and Qt UI, WiX 6.0.2 MSI with ICE validation, artifact gate (SHA-256, metadata, Qt/UCRT, legacy PE static scan of 451 PE files, Task Scheduler XML, packaged smoke, isolated `StreamNexa-Check.exe` report `passed` for native-package/legacy-static-PE/isolated Qt-supervisor-engine-FFmpeg, administrative MSI extraction plus smoke of the extracted app) and the acceptance ZIP with its SHA256SUMS.txt (MSI `eaedc345…ea91`, ZIP `c4305acd…42dc`). Package folder 387 MB, MSI 107 MB, ZIP 154 MB.

Defect found only in the compiled UI: the first packaged smoke failed ("Compiled single-pass form contract failed") because `_Choices` connected the overloaded `QButtonGroup.buttonToggled` to a Nuitka-compiled method; PySide2 cannot introspect compiled callables and bound the wrong overload, so mode/source/schedule choices never emitted `currentIndexChanged`. Each button's `toggled(bool)` is now connected through an index-capturing lambda and the Telegram chat combo uses `currentIndexChanged[int]`. The rebuilt package passed. Regressions: `test_qt_ui.py` forbids `buttonToggled/buttonClicked.connect` and unindexed overloaded combo signals and checks `ChoiceCards` index emission. Build footprint: WiX is only taken from `.runtime/tools/wix` (installed with `--tool-path`), NuGet HTTP/plugin/scratch caches are redirected into `.runtime/cache`; a scan over the build window found no StreamNexa/toolchain files outside the checkout and no `HKCU\Software` change. Not yet run: a real per-machine MSI install/upgrade/uninstall and reboot (needs elevation), target-OS installs, Authenticode signing.

### Development footprint confined to the checkout — 2026-12-21

Development writes nothing outside the project: `local_environment()` (manage.py, dev.py setup and `dev.py launch`) sets TEMP/TMP/TMPDIR to `.runtime/tmp` next to the pip/Nuitka/NuGet/WiX caches; pip-audit gets `--cache-dir .runtime/cache/pip-audit`; the source UI (`confine_to_project`) moves its QLockFile and the engine it launches to `.runtime/tmp`; the video chooser is an in-app `VideoPicker` because Qt 5.15's QFileDialog destructor always writes `HKCU\Software\QtProject\OrganizationDefaults\FileDialog` (native or not) and the Windows dialog adds recent-folder MRU. Evidence: after restarting the dev app and a full `manage.py verify` (304 tests, smokes green), a scan of the user profile, ProgramData, Windows\Temp and D:\ for files written in the window found none from StreamNexa (all belonged to browsers, NVIDIA, Telegram Desktop, Google Updater and other projects), `HKCU\Software` had 0 key changes and `QtProject` stayed absent; the UI lock was in `.runtime/tmp`. Leftovers of earlier versions were removed (`%LOCALAPPDATA%\pip-audit`, the Electron-era `%APPDATA%\StreamNexa`, `HKCU\Software\QtProject`, the `%TEMP%` lock). Still outside by design: the packaged product (Program Files/ProgramData), the opt-in dev background Scheduled Task registration, and programs the user opens from the app (browser for BotFather, Explorer for folders). Regressions: `test_devtools.py` (TEMP/caches, launch environment, UI confinement, pip-audit cache) and `test_qt_ui.py` (picker filters videos and creates no QtProject key).

### Pre-release acceptance (source only, not packaged) — 2026-12-21

Black-box acceptance drove the real daemon process over the authenticated loopback protocol, with real FFmpeg publishing to loopback RTMP receivers standing in for YouTube ingest (only the ingest address was redirected; no stream key, no YouTube). Each scenario used an isolated data root and port; the operator's development engine was not touched. Results (all PASS):

| Scenario | Evidence |
|---|---|
| Protocol/auth | wrong token and pre-hello commands rejected and closed; silent socket dropped at 10.0 s; `shutdown-engine` refused without `--allow-shutdown`; malformed JSON, unknown command, bad params and unknown id return errors without killing the session or engine; 400 KB line and a 40-socket flood leave the engine serving (new clients are served once the flood ends) |
| Save never starts | a schedule saved 5 s ahead stays `Ready` and nothing reaches ingest; API never returns the key; `streams.json`/`.bak` hold only `StreamKeyProtected` |
| Timed 1080p30 6 Mbps, 60 s | receiver 60.16 s, `Ended`, no key in any log |
| 4 concurrent sessions, 45 s | 45.14–45.15 s each |
| Scheduled start | started 0.04 s after the target; 20.14 s delivered |
| Manual stop | `Stopped` in 0.2 s, no FFmpeg left, restartable |
| Ingest drop | `Retrying` then recovery; 12.82 + 27.48 = 40.30 s for 40 s (no replay), 2 attempts |
| Engine hard crash (TerminateProcess) | FFmpeg dies with the engine (Job Object); session restored on restart; 15.57 + 47.58 = 63.14 s for 60 s — the replay bound is one media checkpoint interval (5 s), never under-delivery |
| Backup failover | primary unreachable → backup after 2 attempts; 20.14 s; lifecycle `retrying, retrying, recovered, completed` |
| Rejected media | 10-bit, no-audio and non-media files rejected at inspect and save with specific codes; missing file, malformed key and duration rejected |
| Once mode | full 20 s source delivered (20.08 s) |
| Corrupt `streams.json` | recovered from `.bak`; missing token regenerated |
| Soak: 3 × 1080p for 5 min | 300.17 s each, 1 attempt each, engine working set 38 MB flat across 30 samples |
| Qt UI against a live engine | real window rendered at 1120×680, 1280×760, 1600×900, 1920×1040 on all four pages plus add/edit dialogs: no scrollbars, no clipped label/button text |

Defects found and fixed during acceptance:

- `started`/`recovered` lifecycle (and the Telegram "Đang phát trực tiếp"/"Đã phục hồi" alerts) fired at FFmpeg spawn, so an unreachable ingest produced alternating "lost/recovered" alerts with nothing on air. They now fire on the attempt's first accepted media; downtime is measured to that point; the spawn line is a technical "đang kết nối" log. Regression: `test_live_e2e.py` asserts one `started` before the first retry and exactly one `recovered`, and no `started` when the first attempts never reach ingest.
- A stream key containing whitespace, `/`, `?`, `#` or non-ASCII was accepted and became part of the RTMP path. Validation now allows `[A-Za-z0-9._~-]` only (`STREAM_KEY_INVALID`). Regression: `test_models.py`.
- Log page at the minimum window: the "Cảnh báo & lỗi" chip overlapped/clipped (row 18 px too wide) and the level pill was elided to "THÔNG …". The search box is 260 px, chips keep their full width, the level column is wider. Regression: `test_qt_ui.py` chip geometry test (fails on the previous layout).
- Telegram event tiles elided their descriptions; they now show title and description on two lines when the tile has the height, title only (description in the tooltip) at the minimum size. Edit dialog shows the start of long names/paths.

Not covered by this acceptance (requires the operator or target machines): publishing to real YouTube with a real key (primary and backup ingest, YouTube-side acceptance of the stream), real Telegram delivery of the new templates, the packaged MSI on Windows Server 2012 R2/Windows 10 including DPAPI under the SYSTEM service account, and code signing.

### Reliability and security increment (source only, not packaged)

- Real-network end-to-end tests (`test_live_e2e.py`) drive the real manager against a loopback RTMP receiver built from the project's FFmpeg: a 6 s timed session delivers 6.0 ± 0.4 s; after an ingest drop the second attempt carries only the missing media (no replay); with failover enabled an unreachable primary completes on the backup after 2 attempts while a mid-stream drop stays on the primary; the hard cap ends a session whose ingest never returns. Three consecutive runs were stable (the pre-existing `test_rtmp_recovery.py`/single-pass loopback tests also still pass).
- Stream keys are sealed with machine-scope DPAPI in `streams.json` and `drive-jobs.json`; legacy plaintext is migrated in the primary and `.bak` on load; a blob from another machine keeps the stream with an empty key and an operator warning. The Telegram token uses the same `secret_box` module with its original flags/entropy (existing tokens still decrypt).
- Optional YouTube ingest failover (replacing an earlier parallel tee design at the operator's request): after 2 consecutive attempts that never deliver media on a network failure, the session switches to the backup ingest and warns; mid-stream drops keep retrying the same ingest; no extra bandwidth. A new `NETWORK_UNREACHABLE` class names refused/unresolvable ingest in Telegram.
- Declared upload capacity (`get-settings`/`update-settings`, `engine-settings.json`) and a never-blocking bandwidth warning at session start (operations WARN, so it reaches Telegram); the Qt Upload KPI shows used/declared and the Start confirmation shows the forecast.
- 106 legacy "CODE CŨ/CODE MỚI" comment blocks were reduced to their rationale; every file still parses and behaves identically.
- Workspace layout: the development data root moved from the repository root to `data/` (mirroring ProgramData) and FFmpeg/FFprobe to `bin/`; the live dev data was migrated with `dev.py migrate_legacy_layout` while the engine was stopped (13 items, Telegram configuration and token still valid). Bundled-FFmpeg tests that silently skipped when FFmpeg moved now resolve `bin/`; the backend suite runs with 0 skips.
- `manager.py` (≈2,050 → 1,248 lines) was split, verbatim, into `stream_monitor`, `resource_monitor`, `session_recovery`, `stream_events` mixins and `stream_errors`; serialized transition methods stayed in the manager; tests that patched moved names now patch the module that uses them.

Evidence: `manage.py verify` exit 0 — version gate 1.6.0, pip-audit clean for both runtimes, `pip check` clean, **292 tests (222 backend incl. 4 loopback live sessions, 30 packaging/devtools, 40 client/Qt)**, source and actual `run.bat` launcher smoke; `validate-map.py` green (24 commands, protocol 4). Not verified: real YouTube ingest (primary or backup), DPAPI behaviour of the SYSTEM-run packaged engine, and no 1.6.0 package was built (deliberately deferred).

The Qt interface was rebuilt to the approved StreamNexa 2.0 design (sidebar with engine card; Livestream KPIs, paged table and detail/overview panel; Kho video with disk KPIs; filterable paged Nhật ký; two-column Telegram; three-step add/edit dialog). Commands, protocol `4`, the UI allowlist and every invariant are unchanged. The engine only adds display fields to existing results (`media` on inspect-video and stream projections after preflight, `disk` on list-videos); see DATA-FLOW.md.

Evidence (source build, Windows 11): `manage.py verify` exit 0 — version gate 1.6.0, pip-audit clean for both runtimes, `pip check` clean, **265 tests (200 backend, 30 packaging/devtools, 35 client/Qt)**, source and actual `run.bat` launcher smoke. New tests cover the display fields, detail/KPI rendering, short pills for armed Drive jobs, disk KPIs, single-field millisecond duration and schedule toggle, and that every page fits the 1120×680 minimum window without scrollbars (offscreen tests use the Windows font folder so text is measured as on the desktop). Screens at 1280×760 and 1120×680 were rendered and reviewed; the 1.6.0 screenshots are in Git history (`df23c85`). The smoke harness cleanup now treats a child that exits during TerminateProcess as success (a pre-existing race seen once). No 1.6.0 MSI/ZIP was built: packaging was deliberately deferred while development continues, so the native build, artifact gate and target-OS checks for 1.6.0 remain open.

## Packaged acceptance candidate: 1.5.2 — 2026-12-21

Security/reliability release built on the 1.5.1 packaging model; no protocol, command or persistence-schema change (protocol `4`, journals v4/v2).

Remediated findings (each with a regression test in `test_security_hardening.py`, `test_qt_ui.py` or `test_devtools.py`):
- Packaged data root no longer grants Users inheritable write/delete: the MSI grants read/traverse only and the SYSTEM supervisor applies a protected layout (root list-only, `videos/` modify, `logs/` read for interactive users). Sensitive JSON files, their `.bak` and temp files get a protected DACL through `atomic_store.py`/`file_security.py` (native Win32, no icacls subprocess); legacy files are re-protected at engine start; `engine.token` is created atomically with a protected DACL.
- Saved stream keys no longer leave the engine: `list`/`state`/add/update results carry an empty key plus `streamKeyConfigured`/`streamKeyHint`; blank key on edit or Drive replacement keeps the stored key.
- Unauthenticated sockets: 10 s hello timeout, at most 16 pending.
- FFmpeg error classification uses word-boundary patterns (no MEMORY_PRESSURE for "frame=", no PROCESS_START_FAILED for "restarting").
- Completed Drive downloads never overwrite a file that appeared during download.
- Runtime/tooling is project-local: backend CPython 3.12.10 in `.runtime/backend-python312` (SHA-256 + PSF Authenticode), `.venv` rebuilt when its base is missing or foreign, pip/Nuitka/NuGet/dotnet/WiX caches in `.runtime/cache`, WiX 6.0.2 in `.runtime/tools/wix`. Map tools run on the private Python 3.10 runtime.

Evidence on the Windows 11 build host: `manage.py release` exit 0 — version gate 1.5.2, pip-audit clean for both runtimes, `pip check` clean, **255 tests (195 backend, 30 packaging/devtools, 30 client/Qt)**, source and actual `run.bat` launcher smoke, Nuitka engine/UI build (Nuitka cache written only under `.runtime/cache`), MSI build/validate with project-local WiX, legacy PE static gate, artifact gate (package and extracted MSI smoke) and acceptance ZIP/checksums. The `run.bat` bootstrap block was exercised separately in a temporary folder: a correct archive extracts a working 3.12.10 runtime; a tampered archive is rejected and nothing is extracted. Workspace cleanup after the release removed the retired Electron-era stdio adapter backend/main.py (no caller; only `daemon.py` serves the Qt UI), Nuitka/WiX intermediates, the superseded 1.5.1 MSI/ZIP, Python bytecode caches, editable-install egg metadata, the pip cache and the already-extracted runtime archives (re-downloaded and re-verified on demand). Not verified: target-OS install/upgrade/reboot, a real SYSTEM supervisor applying the ACL layout on an installed machine (the layout itself is tested on temp folders), live RTMPS ingest.

## Previous packaged acceptance candidate: 1.5.1 — 2026-11-14

The user explicitly requested packaging for Windows Server 2012 R2 and Windows 10/11 and confirmed access to target machines. An MSI and portable acceptance bundle now exist. Native build-host acceptance passed on Windows 11; execution on Server 2012 R2 and Windows 10, and ordinary MSI install/uninstall/upgrade/reboot acceptance on all targets, remain pending user reports. No cross-OS production certification or completed target signoff is claimed. This section supersedes the earlier development-only packaging status below.

Packaging retains UI Python 3.10.11 / PySide2 5.15.2.1 and backend Python 3.12.10, with Nuitka 4.1.3 and explicit VS2022/v143. The package adds a standalone diagnostic checker, app-local VC143 14.44 runtime, exact downlevel UCRT staging, conservative PE compatibility checks and a portable ZIP/checksum step. The MSI launch condition requires x64 Windows >=6.3. No application business source changed: all 21 backend production Python files match the pre-release snapshot at C:/Users/ADMIN/AppData/Local/Temp/streamnexa-before-release-151-d4o3_ay2. No real credentials/configuration/logs/videos were read; no existing app/engine/task/live session was controlled, no normal MSI install/task registration was performed, and no computer UI automation was used.

The first candidate failed the new PE gate because latest SDK UCRT bridges declare PE 10.0. Investigation confirmed that Microsoft's official downlevel 10.0.10240.16384 bridges also declare 10.0. The correction selects the installed downlevel SDK profile, verifies all 41 DLLs with native WinTrust and primary publisher Microsoft Corporation, and pins their exact SHA-256 in build/legacy_ucrt.py. Only those exact bridge bytes are exempt from the declared-version rule; AMD64 and selected hard-import checks still apply. No PE header is patched and there is no blanket version bypass. Final package static checks cover 451 PE files / 141 unique hashes, 41 unique pinned bridges and maximum non-bridge declared Windows 6.0. A separate read-only bundled CRT import/export comparison found no unresolved CRT imports. These checks are not a complete Windows API compatibility proof.

Final source verification (`manage.py verify`) returned exit 0: **235 tests (181 backend, 25 packaging/devtools, 29 client/Qt)**, advisory/consistency checks, source cold-start and actual BAT launcher smoke. Both smoke paths passed authentication, native visibility, single-instance focus, form/actions, real synthetic-video inspection/save/schedule/Stop and engine availability after UI close. The final staged package and extracted MSI image passed real compiled Qt/supervisor/engine/FFmpeg smoke. MSI metadata/SHA-256, WiX/ICE, Task Scheduler COM schema, license/UCRT and source/browser/sensitive-file exclusions passed. The native target checker report at artifacts/validation/build-host-target-check.json is passed on Windows 11 (reported kernel 10.0.26100); artifacts/validation/source-verify.txt records the final source run. The artifact pipeline completed exit 0 after replacing the rejected UCRT candidate.

Deliverables and independently rechecked SHA-256:

- MSI: artifacts/installer/StreamNexa-V1.5.1-Qt-x64.msi, 107241944 bytes; `e9c49781449f663a32c48b277cd8b01ce9a7f250abcc538bcece91e093718e2f`.
- ZIP: artifacts/release/StreamNexa-V1.5.1-Qt-x64.zip, 153894549 bytes; `7b2e8f429346c0c50e374cff0f034fd73e32721261b73d273225e8f776dddeeb`.
- artifacts/release/SHA256SUMS.txt matches both files. ZIP CRC and required app/checker/guide paths passed (469 files). Neither package is Authenticode-signed; integrity checksums do not establish publisher trust.

The bundled KIEM-THU-WINDOWS.txt describes clean-target testing. Run resources/checker/StreamNexa-Check.exe from the complete unzipped tree and return its StreamNexa-check-*.json report. It uses temporary fixture state/random ports and never controls production sessions. The report explicitly excludes ordinary MSI install/uninstall/upgrade, reboot/logon startup and long-duration external YouTube/Drive/Telegram. Optional --installed checks exact installed task ownership read-only. Record actual install/reboot/uninstall and isolated local/Drive/once/recovery outcomes separately for each OS before final acceptance. Target machines need x64 Windows, GUI/Desktop Experience for Server 2012 R2 and appropriate OS updates; static checks cannot establish those prerequisites.

Primary compatibility references: [Python 3.12 Windows support](https://docs.python.org/3.12/using/windows.html), [VS2022 target platforms](https://learn.microsoft.com/en-us/cpp/overview/supported-platforms-visual-cpp?view=msvc-170), [Microsoft UCRT deployment](https://learn.microsoft.com/en-us/cpp/windows/universal-crt-deployment?view=msvc-170), [official downlevel UCRT update and Server 2012 R2 prerequisites](https://www.microsoft.com/en-us/download/details.aspx?id=48234). Legacy OS/Qt security limits remain; pip scans do not certify them.

Architecture validation passed 175 path references, 74 Python files, 22 commands, protocol 4 and Qt 5. Updated source baseline: 80 inputs, aggregate `da10470dafde1e9be01137faf43b32a3fde928f6d1b6ee0afc379539c928d166`; freshness returned CURRENT. Existing maps were updated in place; business/data-flow contracts are unchanged by packaging.

## Development workspace cleanup — 2026-11-14

The user explicitly requested deletion of unused project files/directories. Reference checks and read-only process/application-task checks found no active use of the old artifacts tree. Cleanup removed generated native/Qt runtime copies, portable packages, MSI/install intermediates/admin images/QA outputs, the unreferenced .codex-research scratch report, empty build/bdist.win-amd64 and temp directories, the unused generated PNG and first-party Python bytecode caches. The UI-referenced ICO was retained. The removal plan contained **1,304 files / 1,502,524,502 logical bytes**; each final absolute target was checked within the exact workspace and reparse points were refused before recursive deletion.

Required .venv and private Qt runtime, the checksum-pinned setup archive, editable-install egg metadata, FFmpeg/FFprobe, source/tests/build gate definitions, canonical/historical documentation, application icon and run.bat were retained. User video, configuration/backups, authentication/Telegram files and operational logs were neither opened nor removed. No existing engine, UI, task or live session was stopped. Git ignore now covers temporary research and operational temp directories.

Older release sections below record historical evidence; their generated artifact paths no longer identify deliverables present in this cleaned development tree. Packaging remains opt-in and was not run during cleanup. Post-cleanup manage.py verify passed all 232 tests (181 backend, 22 packaging/devtools, 29 client/Qt), dependency scans/checks, source cold start and actual run.bat cold-start/single-instance/UI-close independence/video inspection/schedule/Stop acceptance. Verification used temporary fixture data with bytecode writes disabled so it did not repopulate the removed first-party caches. Static architecture validation passed; the refreshed 76-input source baseline is c71c512c286db6eb3e1005e02c32063652d4bd4613c381a275c36a58b792278e. Only .gitignore and README.txt (now README.md) changed among tracked inputs; no application source was changed or removed.

## Current development baseline: Python operations 1.5.1 — 2026-11-14

The user requested all maintained application/operational code in Python, one BAT development entry and no app packaging. The source entry is now run.bat -> dev.py -> private Qt Python -> independent backend Python. Setup is dev.py setup. PowerShell/VBScript scripts and the former setup BAT were preserved in the task backup outside the repository, then retired after replacement checks. Only run.bat remains as the explicitly requested thin batch entry. XML/WiX/TOML are declarations; FFmpeg/Qt/Windows utilities remain external native dependencies.

Converted owners: dev.py (setup/windowless launch/error reporting), devtools/background.py (checkout-owned Scheduled Task XML/control and restart loop), devtools/windows.py (native WinTrust + primary PSF signer, Task Scheduler/WindowsInstaller COM), Python build_msi/test_artifact tooling and check_map.py. backend/taskctl.py now enumerates runtime PIDs using Toolhelp32 instead of a PowerShell subprocess; retained executable-path/handle validation still gates termination. Python comtypes 1.5.0 is pinned in Windows build/development dependencies. Legacy PowerShell task action strings are compared for exact ownership only, never executed.

Boundary revalidation covered the changed primary entry, operational tools, setup, process ownership and architecture maintenance. Per-file comparison against the pre-change snapshot confirmed **20 other backend source files unchanged**, including engine/daemon, manager, models, media, stores, downloads, Telegram and streaming/recovery code. UI business/widgets/client protocol were retained; runtime setup guidance changed. No actual task installation/uninstallation, live control, real token/config/video read, existing engine shutdown or computer UI automation was performed for this migration.

Validation completed: dev.py setup installed/verified both runtimes successfully using Python and native Authenticode checks. The final manage.py verify run passed **232 tests: 181 backend, 22 packaging/development operations, 29 client/Qt**, package advisory scans and dependency consistency. Source smoke and the actual BAT/Python chain passed cold engine creation without a console, authentication, a visible Qt window, focus-only second launch, compiled-compatible form/actions, source inspection/save/schedule/Stop and the same engine after UI close. Temporary data paths include spaces, an ampersand and Vietnamese characters; only fixture child processes were controlled. BAT startup returns while Python continues; retained fixture process handles make cleanup independent of PID reuse.

Native PSF signature acceptance and unsigned rejection, Task Scheduler COM XML parsing without registration, missing-task discovery versus denied access, foreign-task refusal, exact task install/uninstall identity through injected command execution, MSI metadata/hash refusal and architecture checker missing/current/stale/removed/corrupt/exclusion cases passed. An existing 1.5.0 MSI's ProductVersion was read successfully through Python COM as a read-only port check. A dynamic COM missing-task error was found during validation and corrected by enumeration rather than interpreting generic IDispatch exceptions as absence.

No EXE/MSI/native application build or MSI extraction/install was run for 1.5.1. The optional packaging gates have been ported and targeted contracts checked, but a future packaged release still requires its complete native/MSI/ICE/artifact run. Existing generated artifacts were preserved. Actual Server 2012 R2/Windows 10/11 and boot/logon task behavior require target-environment validation. The dev run is validated on the current host; this is not an unconditional target-OS certification.

The Python freshness checker covers the new devtools root, keeps operational/generated data excluded, and root AGENTS now points to it. Existing maps were updated in place. Source/docs preservation snapshot: C:/Users/ADMIN/AppData/Local/Temp/streamnexa-before-python-dev-bhjuvw9j; retired scripts are inside its retired directory. Final static validation passed 167 path references, 70 Python files, 22 engine/UI commands and protocol 4. Manifest refresh and recheck returned CURRENT for 76 inputs, aggregate 0316909983035653ce0f36d2992eaa4f606268ae0d9c58ac878144042f696a42. The documented py -3.12 setup interpreter was verified as x64; background status remained NOT_INSTALLED.

## Source backend console correction — 2026-11-14

The user reported a black terminal created by live-python.vbs; closing it disconnected the UI. This is distinct from the earlier stale-capability incident. Reproduction used an isolated temporary data root and port with the original ensure_engine implementation: the actual listener accepted authentication and a separate AttachConsole probe returned true. The outer launcher used the venv console python.exe and combined DETACHED_PROCESS with CREATE_NO_WINDOW. The venv redirector's base interpreter acquired a console. Windows documents that CREATE_NO_WINDOW is ignored with DETACHED_PROCESS ([Microsoft process creation flags](https://learn.microsoft.com/en-us/windows/win32/procthread/process-creation-flags)).

Fix: Windows source startup selects `.venv/Scripts/pythonw.exe` from the backend Python 3.12 venv, preserves DEVNULL standard handles and CREATE_NEW_PROCESS_GROUP, and uses CREATE_NO_WINDOW without DETACHED_PROCESS. The UI runtime remains Python 3.10. Missing pythonw fails with the existing setup error instead of silently falling back to a console executable. No backend business code, persistence schema or stream controls changed.

The earlier smoke pre-started a daemon and missed this exact branch. Source/VBS smoke now cold-launches through the real UI, verifies listener ownership and lack of a console, then verifies that UI close leaves the same authenticated engine alive. Probe and cleanup are limited to the owned fixture process; shutdown acknowledgement is followed by a bounded process-exit wait before temporary data cleanup.

Validation: `manage.py verify` passed **223 tests** (181 backend, 13 packaging/runtime, 29 client/Qt), dependency scans/checks, source cold-start and actual VBS cold-start smoke. Three new runtime regressions cover console-free parent-exit independence, no console fallback when pythonw is missing and no replacement of an existing listener. The original reproducer returned console=true; corrected source/VBS smoke returned no console. No native/MSI rebuild was performed for this source hotfix; the existing 1.5.0 native GUI package/release evidence below remains historical.

Actual user-machine check: no source listener or StreamNexa window was running before launch. The actual VBS started the backend's Python 3.12 pythonw.exe and a client authenticated successfully. The engine had no console. The real Qt window showed “Engine đã kết nối”; closing and reopening only the UI retained the same backend listener PID and successful authentication. No active live, schedule, download, configuration or video was stopped/edited. Narrow authentication diagnostics did not print credentials or configuration payloads. The real UI was left connected.

## Source runtime maintenance after 1.5 launch — 2026-11-14

A reported live-python.vbs launch showed ENGINE_UPDATE_REQUIRED. A narrowly scoped authenticated diagnostic confirmed protocol 4 but no single-pass-playback-v1 capability: the prior daemon remained loaded in memory. Both fresh stream and Drive snapshots were empty. The verified source endpoint accepted graceful shutdown; the source launcher then started the current daemon. A new client authenticated with all required capabilities and confirmed empty stream/job state. Launching the actual VBS and observing the real Qt window confirmed “Engine đã kết nối”, no incompatibility banner and an enabled Add action. No configuration, video or application code was changed for this maintenance; no active live/schedule/download was stopped. Authentication material and returned configuration payloads were not printed or recorded.

This was an old running process, not a VBS import/window-visibility failure. Closing Qt leaves the independent engine alive; code replacement alone does not reload it. Perform upgrade/restart as maintenance after checking actual engine activity; the UI's disconnected/empty table is not evidence that the engine has no sessions. Existing clients that stop reconnecting after capability mismatch must also be reopened.

## Historical single-pass Qt desktop baseline: 1.5.0 — 2026-11-14

Implementation and original decisions: the 2026-11-14 single-pass design review, kept in Git history (commit `df23c85`, `docs/reviews/`). Source changes cover models/media/source-frame inspection, manager completion/recovery, durable Drive activation/handoff, protocol capability, Qt controls/projections and notifications. Existing duration-loop and 24/7 modes remain regression targets. No external library or process boundary was added.

The final release verification passed **220 tests**: 181 backend, 10 packaging, 29 client/Qt. Both pip advisory scans and dependency consistency passed. Source Qt and real VBS/pythonw smoke passed native visibility, authentication, four pages, single-instance focus, compiled-compatible form/model guards and engine availability after UI close. Smoke additionally runs actual synthetic-video inspection, save-only Ready, future once Waiting and durable Stop through the real daemon without publishing externally.

Real FFmpeg checks cover EOF without looping/output duration, B-frames, nonzero PTS seek, changed source and mismatched A/V rejection, engine restart retaining the same session and a local RTMP receiver outage followed by source-cursor recovery and verified EOF. Failure-injection checks cover durable completion Finalizing, premature EOF/Error, expired cap/Error without rearm, Drive download late start/save-only, Stop during preflight, config-commit restart reconciliation, failed activated-marker writes without duplicate sessions, and atomic Drive Save & activate acceptance/retry/disk failure. These fixtures isolate fault conditions; application code executes real probes/download orchestration/process handling.

The new form was visually inspected on the Windows Qt platform at 680x580 with once + scheduling selected; footer/actions are within bounds. Build-host evidence does not certify target OS install/upgrade or long-duration external broadcast behavior. No real user state, secrets, logs or video content was read; existing engine/UI/live processes were not stopped or upgraded.

The native artifact gate discovered a Qt signal/callable mismatch unique to Nuitka compilation. Signal adapters now accept emitted arguments explicitly and the button helper consumes checked before dispatching a zero-argument action. Source/VBS and compiled/extracted-MSI smoke exercise actual mode changes, schedule toggles and both Save and Activate button clicks. Final `manage.py release` completed with exit 0: all verification, native engine/supervisor/taskctl and Qt builds, MSI/ICE/checksum and artifact gates passed. The package and a second launch from the MSI administrative image passed real authenticated Qt/supervisor/engine smoke, including the new form button dispatch and real inspection/save/schedule/Stop. Qt/UCRT/licenses/source-browser exclusion, metadata and in-memory Task Scheduler COM XML checks passed; no production task or ordinary MSI installation was performed.

Installer: artifacts/installer/StreamNexa-V1.5.0-Qt-x64.msi. SHA-256: `aa46b7292c92ed74ab87ef6295c2b4bc5239c4c1e01fa9112bf4b8f0645053a8`. The checksum sidecar was independently compared after the final gate. Original 71 tracked inputs remain present; the task adds two source/test inputs, with no tracked source removals. The pre-feature source/docs snapshot is outside the repository in the task temporary backup.

Final static validation: 163 path references, 63 Python files, 22 engine/UI commands, protocol 4, Qt 5. Manifest: 73 inputs, aggregate `67a0ed935812bd11862b1384a988380fddd4fc5f6e1d680ce96bfc81117414e6`; freshness returned CURRENT after the incremental map update. New once behavior and the build-only signal defect are recorded above; historical 1.4 claims below describe their dated baseline.

## Historical Qt migration baseline: 1.4.0 — 2026-11-14

The user requested a Python-only desktop and removal of React/Electron while preserving backend behavior. Because Server 2012 R2 is mandatory, PySide2/Qt 5 Widgets was selected instead of incompatible Qt 6. This changes the primary UI and packaging boundary, so the current maps and maintenance checks were revalidated across the new topology.

Migration implementation/evidence: the 2026-11-14 Qt migration review, kept in Git history (commit `df23c85`, `docs/reviews/`). The review records source preservation, retired paths, target limitations and final executable gates. The production backend's 20 Python files are checked against the pre-migration source snapshot. UI/packaging tests formerly stored in backend/tests were migrated into tests; domain/runtime tests remain unchanged.

## Migration-verified contracts (historical 1.4)

- Qt is the only active UI; no React/Electron/Node source or runtime is needed in the repository.
- Independent Python engine, stores, FFmpeg/session logic and external integrations retain their existing implementation.
- Protocol 4 and all 21 engine commands match the Qt capability surface; daemon shutdown is not a UI capability. Required client capabilities remain a supported subset.
- UI uses masked credential fields, atomic backend commands, bounded request/log handling, separate control workers, selection-preserving model updates and QLockFile + focus-only named pipe ownership.
- Saving never starts a session; closing UI disconnects only the client. Packaged mutable data remains in ProgramData and code in Program Files.
- Product version is centralized in pyproject.toml; separate UI/backend Python runtimes are deliberate.

## Migration test evidence (historical 1.4)

The final `manage.py verify` run passed **193 tests**: 159 backend (23.890 s), 10 packaging (0.053 s), 24 client/Qt (0.394 s). Both public Python package advisory scans and backend/private-UI dependency checks passed. Source Qt/daemon and final compiled Qt/supervisor/engine smoke passed authentication, all four pages, single-instance focus, compiled model/progress/selection/action guards, masked form fields and engine availability after UI close. Accepted in-flight saves do not leave an orphaned disabled modal when the UI closes; delayed engine startup retains authenticated reconnect.

Final native/MSI/ICE/artifact gates passed on the build host, including metadata/SHA-256, Qt/UCRT/license/source-browser exclusions, Task Scheduler COM schema and a second native smoke from the MSI administrative image. The linked review records the exact final installer checksum.

The source baseline contains **70 inputs**, aggregate `a09f8d4010f4446cdfe84b5c918c1eb5a6f600c62d33ffd9afb0a67681baf06b`; AST validation covered **60 Python files, 21 commands and protocol 4** and returned green. Freshness returned CURRENT. Nine isolated maintenance-fixture checks passed for source additions/changes, command/boundary/path defects and baseline restoration.

Synthetic widget screenshots were inspected at 1060×650 and minimum 900×560, plus the stream dialog. Live tokens, real logs, runtime JSON and user videos were excluded. Source/artifact smoke uses temporary data and dynamic ports. No production task or MSI was installed during testing; administrative MSI extraction does not execute an ordinary install.

## Historical audit evidence

Initial architecture audit: 2026-10-12 (141 tests); incremental media audit: 2026-10-27 (144 tests); architecture/defect review and repairs: 2026-11-14. The historical defect report and 1.3.2 repair record, both kept in Git history (commit `df23c85`, `docs/reviews/`), describe the former Electron/Tk baseline, including F01–F18 and its 176-test release gates. Their deleted-source links and npm/Electron commands refer to that historical snapshot, not the current checkout. Historical audit probes intentionally reproduce old failures and must not be used as current acceptance tests.

Original source/docs snapshot before migration: outside the repository under the task's temporary backup. Retired frontend/dependencies/artifacts are also outside the repository. There is no Git metadata; preservation relies on per-file fingerprints and snapshots, not Git provenance.

## Remaining limits

- Qt 5/PySide2 and UI Python 3.10.11 are legacy compatibility choices. Public pip advisory scans do not certify Qt/CPython native libraries or obsolete OS security. No unconditional enterprise/security certification is claimed.
- Actual Server 2012 R2 and Windows 10/11 install/reboot/upgrade tests and long-duration real YouTube/Drive/Telegram runs need those target environments. Build-host native smoke, UCRT/schema checks and MSI extraction are narrower evidence.
- Single-host/VPS availability remains a backend infrastructure limit. No cluster or network/encoder failover was added.
- UI result/parameter shape compatibility is protected by targeted tests/manual source matching; a static command set match is not complete schema equivalence.
- Freshness scope is bounded to selected source roots/extensions. Binary replacements and new roots require explicit maintenance classification.

## Integrity rules

Source plus executable tests are authoritative. Update existing maps in place, mark uncertainty, preserve dated evidence, validate links/imports/contracts and then refresh the manifest. Do not record secrets, live operational payloads or hashes of sensitive runtime files.

## Source launcher correction — 2026-11-14

A user launch through live-python.vbs revealed a gap in the earlier source/compiled smoke: it did not exercise WScript's window-style flag. A narrowly scoped native query confirmed the existing Qt UI process had a StreamNexa main window with IsWindowVisible=false. The VBS used SW_HIDE (0), which suppresses the Qt window as well as any console. pythonw already has no console.

The launcher now requests normal visibility (1), quotes forwarded CLI arguments, waits for the UI process and displays launch/nonzero-exit errors. A Win32 probe scoped to the smoke process tree protects native visibility in source/compiled/VBS smoke; the verify command includes the actual VBS path. No UI/business/backend production code or native/MSI payload changed.

Validation: real VBS/pythonw + temporary daemon smoke passed visibility/authentication/four pages/single-instance focus/UI-close independence; two synthetic Qt startup fixtures confirmed style 0 is hidden and style 1 visible; 10 packaging tests passed. Source and compiled smoke were rerun with the visibility assertion. The already-running user UI was restored using only its verified interpreter path/window/PID, without stopping any process or issuing engine control commands. Freshness baseline is refreshed after these tool/launcher/map changes; the earlier aggregate above is historical migration evidence.
