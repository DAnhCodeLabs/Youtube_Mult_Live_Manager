# Rà soát lỗi StreamNexa — 14-11-2026

**Historical baseline: source 1.3.1.** The user subsequently authorized repairs. Current implementation and verification status are tracked in [the 1.3.2 remediation record](2026-11-14-remediation.md). The defect-asserting probes below are historical evidence, not an acceptance suite for repaired source; use the regression tests named in that record.

Phiên bản nguồn: **1.3.1**. Kết luận: **có lỗi cần sửa trước khi mở rộng nghiệp vụ**. Ghi nhận 18 phát hiện: 8 mức P1, 9 mức P2, 1 mức P3. Nhiều phát hiện có chung nguyên nhân; đây không phải 18 nguyên nhân độc lập. Chưa xác nhận lỗi P0.

P1: ưu tiên xử lý vì có thể mất cấu hình, phát trùng, phục hồi sai ý định, ảnh hưởng lịch hoặc chặn phát hành. P2: lỗi có điều kiện hoặc chức năng phụ cần sửa có kiểm thử. P3: lỗi hợp đồng gây phản hồi/diagnostic sai trong trường hợp tham số lỗi.

## Phạm vi, bằng chứng và giới hạn

- Dùng baseline kiến trúc còn hợp lệ; đối chiếu mã ứng dụng, các caller và test của engine/manager, media, stores, download, Telegram, daemon, supervisor, Electron/preload/React, Tkinter và scripts cài đặt/build/release. Phân tích cấu trúc/import của 47 tệp Python được manifest theo dõi; đọc các scenario/assertion liên quan và chạy toàn bộ suite hiện có. Typecheck bao phủ hai project TypeScript.
- `npm test`: **pass**, cả hai project TypeScript và **144 test Python**, thời gian suite Python **25,506 giây**. Kết quả này không bao phủ các lỗi mới tìm được bên dưới.
- [Bộ probe cô lập](2026-11-14-system-bug-audit-probes.py): **17/17 tái hiện được hành vi lỗi hiện tại**. Các probe cố ý assert hành vi sai để lưu bằng chứng; sau khi sửa phải đổi chúng thành regression test assert hành vi đúng. Không được hiểu chữ `OK` của probe là ứng dụng đã hết lỗi.
- `npm audit --json`: exit 1. `pip-audit`: exit 1. `pip check`: pass. Không gọi `verify:release`/đóng gói/cài đặt; hai bước security độc lập đã không đạt điều kiện của release gate.
- Kiểm tra Electron **22.3.27 / Chromium 108.0.5359.215** bằng cửa sổ ẩn và dữ liệu CSS giả trong thư mục tạm. Vite build ở chế độ `write:false`, không ghi vào `dist/`. Nghi vấn “mọi màu OKLCH đều hỏng trên legacy” đã được **loại trừ**: output build chuyển theme sang RGB; màu theme, padding, border và alpha background đại diện hiển thị đúng. Tài liệu [Tailwind compatibility](https://tailwindcss.com/docs/compatibility) chỉ là lý do để kiểm tra, không đủ để kết luận lỗi của bundle này.
- Không sửa mã ứng dụng, lockfile hoặc cấu hình vận hành. Không đọc token, stream key thật, Telegram credentials, log vận hành hay video người dùng. Probe chỉ dùng dữ liệu giả; spawn FFmpeg và network được mock. Test hiện có có chạy media/RTMP nội bộ bằng dữ liệu do test tạo.
- Chưa thử cài mới/nâng cấp/gỡ MSI thật, chạy trên WS2012R2 thật, soak test nhiều ngày, filesystem/power-loss thật, YouTube/Drive/Telegram thật hoặc xác nhận khả năng khai thác của từng advisory. Không có bằng chứng để khẳng định đã tìm được mọi lỗi có thể tồn tại.

Fingerprint của **95 đầu vào nguồn** trước/sau vẫn là `761643c03f92c70606efba2ee9428a63f8811e8f61e1418f94cb91e6a029f53a`. Repository hiện không có Git metadata; hash xác nhận các đầu vào được theo dõi giữ nguyên, không cung cấp lịch sử thay đổi trước đó.

## Các lỗi cần ưu tiên

### F01 — P1: mất cấu hình khi primary không còn nhưng backup hợp lệ

Vị trí: [ConfigStore.load](../../backend/config_store.py#L21), nhánh dòng 26–28; [StreamManager.initialize](../../backend/manager.py#L118).

Khi `streams.json` không tồn tại, loader lập tức `save([])` và trả danh sách rỗng, không thử `.bak`. Lệnh `_save()` trong initialize sau đó sao lưu primary rỗng lên backup, làm mất cả bản dự phòng tốt. Probe F01 xác nhận chuỗi này bằng cấu hình giả.

**Sửa:** đọc primary rồi backup theo cùng một quy trình, kể cả primary bị thiếu; chỉ khởi tạo rỗng khi không có dữ liệu có thể phục hồi. Không overwrite backup tốt trong thao tác khởi tạo/phục hồi. **Regression:** primary missing + backup hợp lệ; primary lỗi + backup hợp lệ; cả hai không có; không mất backup sau initialize.

### F02 — P1: lần Start sau vượt hàng rào persist-before-spawn

Vị trí: [_persist_intent](../../backend/manager.py#L244), [_launch](../../backend/manager.py#L767).

Helper sửa `session_intents` trong RAM trước khi `SessionStore.save()` thành công. Nếu ghi thất bại, lệnh Start đầu bị từ chối nhưng intent “đã có” vẫn nằm trong RAM. Start tiếp theo thấy `intent_exists=True` nên bỏ bước commit bắt buộc và đi tới spawn FFmpeg, dù chưa có intent nào được lưu thành công. Probe F02 giữ store luôn lỗi và chặn spawn giả, xác nhận lần thứ hai đã gọi spawn.

**Sửa:** dựng bản candidate, lưu thành công rồi mới thay RAM; hoặc rollback đầy đủ khi commit thất bại. Không dùng sự tồn tại trong dict làm bằng chứng intent đã durable. **Regression:** nhiều lần Start liên tiếp khi store lỗi không lần nào spawn; thử lại sau khi store phục hồi phải commit trước spawn.

### F03 — P1: Stop lỗi ghi đĩa làm lệch intent, có thể tự live lại sau Stop thành công

Vị trí: [_clear_intent](../../backend/manager.py#L281), [stop](../../backend/manager.py#L1372).

Stop đặt `stop_requested=True`, rồi pop intent khỏi RAM trước khi ghi. Nếu ghi lỗi, process chưa được dừng nhưng runtime đã có stop flag: watchdog/checkpoint bỏ qua nó. Đặc biệt, bấm Stop lần nữa sẽ không ghi xóa intent vì RAM không còn entry; lệnh có thể trả thành công trong khi journal trên đĩa vẫn chứa `running`. Restart sau đó có thể phục hồi phiên mà người dùng đã dừng. Probe F03 xác nhận cả hai lần Stop với dữ liệu giả.

**Sửa:** commit candidate intent đã xóa trước khi đổi stop flag/status; rollback nếu ghi thất bại. Nếu Stop lần đầu thất bại, Stop lần sau vẫn phải kiểm tra/commit durable state. **Regression:** failure rồi retry Stop, restart không re-arm; trong thời gian Stop bị từ chối, stream còn chạy vẫn được giám sát.

### F04 — P1: hai Start đồng thời cùng vượt kiểm tra và đi tới spawn

Vị trí: [start](../../backend/manager.py#L468), [_launch](../../backend/manager.py#L687), bước spawn dòng 796 và gán `Live` dòng 823.

Hai client hợp lệ có thể gửi Start cùng stream. Không có khóa per-stream và status chưa chuyển sang trạng thái chiếm quyền trong các khoảng `await`. Cả hai kiểm tra process còn `None`, sau đó đều đi tới spawn. Có nguy cơ hai FFmpeg cùng đẩy một stream key, ghi đè process/session pointer và làm Stop chỉ quản lý một process. Probe F04 đồng bộ hai coroutine tại biên spawn và xác nhận hai lần gọi; không sinh FFmpeg thật.

**Sửa:** serialize các transition của cùng stream bằng lock/reservation và generation/session token; claim quyền trước await. Revalidate sau preflight. Không khóa toàn engine trong lúc probe chậm. **Regression:** Start×Start, Start×Stop, Start×Update từ hai client, không process mồ côi và không ghi đè session.

### F10 — P1: daemon có thể phục hồi stream trước khi xác lập engine độc quyền

Vị trí: [EngineDaemon.run](../../backend/daemon.py#L374), initialize dòng 380 trước bind dòng 382; [ensure_development_engine](../../streamnexa_tk/client.py#L279), [PythonBridge.connectOrLaunch](../../electron/main.ts#L397).

Daemon initialize engine, load/save config và khôi phục session trước `start_server`. Hai launcher cùng khởi động hoặc launcher thử dựng daemon khi endpoint hiện hữu chưa phản hồi có thể tạo engine thứ hai thực hiện recovery trước khi bind thất bại. Nhánh bind lỗi còn nằm ngoài `try/finally` cleanup của `run`. Probe F10 xác nhận initialize đã chạy và `engine.close` chưa được gọi khi bind thất bại; chưa chạy cuộc đua process thật trên production.

**Sửa:** claim lock độc quyền theo data root trước token/store/recovery, claim port trước business side effects, và đặt toàn lifecycle dưới cleanup chung. Endpoint chưa ready chưa đủ bằng chứng để launch thêm engine. **Regression:** hai daemon cùng root/port chỉ một được initialize; bind failure không spawn/recover/đổi state và không rò tài nguyên.

### F13 — P1: security gate hiện không đạt

Nguồn: [package.json](../../package.json), [pyproject.toml](../../pyproject.toml), [verify:release](../../package.json#L35), [native/package inputs](../../build/package-electron.mjs#L20).

`npm audit` báo **13 package entries**: 2 critical, 8 high, 3 moderate. Entry có thể là met vulnerability từ dependency con; không phải 13 lỗ hổng độc lập có đường khai thác đã được xác nhận trong ứng dụng.

| Nhóm npm | Package |
|---|---|
| Critical theo npm metadata | `concurrently`, `shell-quote` |
| High theo npm metadata | `axios`, `brace-expansion`, `electron`, `follow-redirects`, `joi`, `source-map-js`, `undici`, `vite` |
| Moderate theo npm metadata | `@electron/asar`, `glob`, `minimatch` |

`pip-audit` báo **64 bản ghi advisory ở 6 package**, tương ứng **63 ID duy nhất theo từng package** vì certifi bị lặp một bản ghi. Không diễn giải thành 64 lỗ hổng ứng dụng độc lập.

| Python package đang cài | Version | Bản ghi / ID duy nhất | Phân loại tác động |
|---|---|---|---|
| `certifi` | 2026.7.22 | 2 / 1 | Trust store của HTTPS runtime qua requests |
| `urllib3` | 2.7.0 | 3 / 3 | HTTP runtime; một số advisory phụ thuộc proxy/cách sử dụng |
| `Pillow` | 12.3.0 | 42 / 42 | Build extra; icon builder đang tạo ảnh, không thấy đường nhập ảnh không tin cậy trong chức năng ứng dụng |
| `filelock` | 3.32.3 | 12 / 12 | Tooling/transitive; nhiều điều kiện advisory phụ thuộc nền tảng và API được gọi |
| `msgpack` | 1.2.1 | 1 / 1 | Tooling/transitive; chưa xác nhận đường dữ liệu không tin cậy từ app |
| `soupsieve` | 2.9.2 | 4 / 4 | Tooling/transitive; chưa xác nhận đường khai thác trong app |

Đã đối chiếu một số advisory với upstream: [Electron preload cache](https://github.com/electron/electron/security/advisories/GHSA-qmv3-fv6v-rmhq), [shell-quote](https://github.com/ljharb/shell-quote/security/advisories/GHSA-pqg4-j6r4-53mv), [certifi trust roots](https://github.com/certifi/python-certifi/security/advisories/GHSA-6q48-6c7w-9gw2). Electron upstream nêu điều kiện tải nội dung không tin cậy; nguồn app hiện giới hạn navigation và tải UI local, nên không kết luận đã có đường khai thác preload. Tác động chắc chắn hiện tại là hai security command trả exit 1 và chặn release theo cấu hình sẵn có.

**Sửa:** xử lý dependency theo nhóm runtime/build và điều kiện áp dụng advisory, cập nhật manifest/lock hoặc constraints rồi chạy audit lại. Khi cập nhật modern Electron phải đồng bộ dependency với `electronVersion` đang hard-code trong packager. npm đang đề xuất các ứng viên `concurrently 10.0.7`, modern Electron `43.8.10`, Vite `8.3.8`; đây là gợi ý của audit lúc chạy, chưa được cài/test trong repo. Với Python, cần quản lý cả transitive runtime như certifi/urllib3, không chỉ pin requests. Giữ tách target WS2012R2; không tự nâng Electron 22 làm mất hỗ trợ OS. **Regression/gate:** npm/pip audits, pip check, full tests, smoke modern/legacy và artifact gates trên host phù hợp.

### F14 — P1: task dev và packaged dùng cùng tên, có thể ghi đè nhau

Vị trí: [taskctl TASK_NAME](../../backend/taskctl.py#L14), [dev task name](../../install-background-engine.ps1#L8), các nhánh Install/Uninstall của hai controller.

Cả hai dùng `StreamNexaEngine`, dù port/data root khác nhau. Setup dev dừng task hiện hữu rồi đăng ký `-Force`; native controller cũng `/Create /F`. Cài/gỡ dev trên máy có bản packaged có thể đổi/xóa boot task production, gây dừng hoặc mất khả năng tự phục hồi khi reboot. Probe F14 kiểm tra tên và thao tác ghi đè trong nguồn, không đăng ký task thật.

**Sửa:** namespace task dev riêng, có định danh repo nếu nhiều checkout; native controller chỉ quản lý task production và xác nhận action ownership trước khi dừng/xóa. **Regression:** dev/production cùng tồn tại, cài/gỡ một bên không đổi task bên kia; xác nhận trên VM disposable.

### F18 — P1: một activation chậm làm trễ lịch của các stream đến hạn sau

Vị trí: [_scheduler](../../backend/manager.py#L1606), `await asyncio.gather` dòng 1630.

Scheduler chờ toàn bộ đợt activation xong mới chạy tick kế tiếp. Nếu một stream cần re-probe do file thay đổi, hoặc chờ I/O/event delivery, những lịch khác đến hạn trong khoảng đó không được xét cho tới khi đợt hiện tại hoàn tất. Tick 20 ms không bảo đảm được điều phối độc lập. Probe F18 giữ activation đầu bằng event; sau ba tick danh nghĩa, stream thứ hai đã đến hạn vẫn chưa được kích hoạt.

**Sửa:** dispatch task activation có tracking, claim trạng thái riêng trước dispatch, per-stream lock/generation để không spawn lặp, giới hạn concurrency hợp lý; scheduler không await công việc probe dài. Phối hợp với F04, không đơn thuần bỏ `await gather` rồi tạo race mới. **Regression:** A probe chậm, B đến hạn sau vẫn được dispatch đúng ngân sách; close cancel/await tất cả task đang quản lý.

## Các lỗi P2/P3 còn lại

| ID | Mức | Vị trí | Điều kiện và hậu quả xác nhận | Phương án sửa và regression |
|---|---|---|---|---|
| F05 | P2 | [update](../../backend/manager.py#L422), [delete](../../backend/manager.py#L449) | Update giữ object trước await preflight; Delete từ client khác xóa stream; Update vẫn trả thành công cho object không còn trong collection và config không được lưu. | Dùng cùng per-stream lock/generation với F04, recheck membership/status khi commit. Test Update×Delete và Update×Start, không trả success cho stream đã bị xóa. |
| F06 | P2 | [Drive finalization](../../backend/engine.py#L200), [cancel_drive_job](../../backend/engine.py#L151) | Cancel trong lúc `manager.add/update` đang preflight trả thành công, nhưng coroutine đang chạy vẫn tiếp tục commit cấu hình sau đó. F06 tái hiện tạo stream sau cancel. | Cancellation token/generation phải tới điểm commit của manager; hoặc trạng thái finalizing không còn hủy được phải bị từ chối rõ ràng. Test cancel trước/trong/sau preflight và restart. |
| F07 | P2 | [queue_drive_stream](../../backend/engine.py#L137), [cancel/dismiss](../../backend/engine.py#L151) | RAM queue bị sửa trước save. Save lỗi vẫn để job mới trong RAM hoặc đã pop job cần hủy; API báo lỗi nhưng hành vi RAM/đĩa lệch nhau. Job thêm thất bại có thể được worker xử lý khi được đánh thức về sau. | Candidate→save→commit RAM/wakeup; rollback tất cả queue mutation. Test lỗi add/cancel/dismiss, worker không xử lý job chưa commit và retry cancel vẫn có tác dụng. |
| F08 | P2 | [_cleanup_partial](../../backend/downloads.py#L391) | Tên hợp lệ `clip[1].mp4` được đưa thẳng vào glob; `[]` thành pattern, nên partial thật không bị xóa khi cancel/error. | Lưu exact partial path theo job thay vì ghép glob từ tên file. Test `[]`, Unicode, trùng prefix, không xóa file/partial của job khác. |
| F09 | P2 | [_download_direct](../../backend/downloads.py#L281) | Response không có Content-Length bỏ qua admission reserve; chỉ kiểm tra lại sau 64 MiB. Probe giả lập còn 4 GiB, dưới ngưỡng 5 GiB, nhưng download nhỏ vẫn hoàn tất. | Chặn ngay nếu free≤reserve bất kể có length; sau đó mới so kích thước biết trước và recheck khi stream. Test unknown-length nhỏ/lớn tại các ngưỡng. |
| F11 | P2 | [Tk _handle_event](../../streamnexa_tk/app.py#L375) | Tk không xử lý `download-progress`; job snapshot lúc bắt đầu có downloadedBytes=0 và không được cập nhật theo event, nên tiến độ không tăng đúng trong lúc tải. | Merge payload theo downloadId/clientId rồi render/throttle dashboard. Test phần trăm, unknown total và cancellation, tránh làm mất selection. |
| F12 | P3 | [daemon error response](../../backend/daemon.py#L264) | TypeError/ValueError trong xử lý request có id hợp lệ trả `id:null`, làm client không resolve request và đợi timeout thay vì nhận lỗi ngay. Nhánh INTERNAL_ERROR đã giữ id nhưng nhánh này chưa giữ. | Giữ correlation id nếu parsed request có int id; chỉ null khi thực sự không xác định được request. Test lỗi tham số tới cả Electron/Tk, malformed JSON vẫn không gán nhầm id. |
| F15 | P2 | [ASAR leak gate](../../build/test-artifact.ps1#L73) | `Out-String` gộp nhiều dòng nhưng regex đuôi `.ts/.tsx/.map` không multiline. File nguồn nằm trước dòng cuối bị bỏ lọt. Probe và PowerShell thật đều xác nhận `/dist/leaked.ts\n/dist/index.js` không bị phát hiện. | Match từng dòng hoặc dùng multiline với CRLF đúng; kiểm tra exact extension. Test leaked file ở đầu/giữa/cuối, newline LF/CRLF và các đường dẫn hợp lệ. |
| F16 | P2 | [daemon await execute](../../backend/daemon.py#L260), [Electron timeout](../../electron/main.ts#L520), [Tk timeout](../../streamnexa_tk/client.py#L29) | Mỗi connection xử lý request tuần tự. Add/Update preflight có thể chờ lâu nhưng Stop/List gửi sau trên cùng connection vẫn đợi phía sau; Stop dùng timeout 30 s, có thể báo lỗi rồi thực thi trễ sau đó. Probe xác nhận Stop đã có trong input nhưng không dispatch khi Add đang chờ. | Đưa preflight thành job dài hoặc dispatch request có concurrency kèm per-stream serialization và ưu tiên control; không giải quyết bằng global lock hay chỉ tăng timeout. Test Stop một live trong khi preflight cấu hình khác đang chậm. |
| F17 | P2 | [_launch validation](../../backend/manager.py#L687) | Lịch đã armed, file bị mất trước giờ chạy: `_launch` đặt Error nhưng không xóa durable intent. Restart vẫn coi đây là session cần phục hồi; nếu nguồn xuất hiện lại có thể phát mà UI trước đó báo lỗi terminal. | Tập trung chuyển terminal-state và durable intent cleanup, bảo toàn retry chỉ với lỗi recoverable. Test scheduled/recovered stream gặp permanent preflight failure, restart không re-arm. |

## Kế hoạch sửa đề xuất

1. **Tính nhất quán dữ liệu:** F01–F03, F07, F17. Dùng commit candidate/rollback, xác nhận Stop và recovery intent bền vững. Ưu tiên trước các thay đổi concurrency.
2. **Điều phối engine:** F04–F06, F10, F16, F18. Thiết kế per-stream serialization, generation/cancel token, lifecycle lock theo data root, dispatcher không chặn scheduler. Khóa một stream không được chặn Stop của stream khác.
3. **Ranh giới cài đặt và phát hành:** F13–F15. Tách task namespace, cập nhật dependency có đánh giá điều kiện áp dụng, sửa gate regex và kiểm chứng trên VM modern/WS2012R2 phù hợp.
4. **Download và UI:** F08–F09, F11–F12. Exact cleanup path, disk reserve cho unknown length, progress Tk và correlation errors.

Mỗi đợt cần regression test mới assert hành vi đúng, `npm test`, kiểm tra map/contracts; đợt deployment/dependency cần gate target tương ứng. Giữ các invariant copy-only video, media-clock finite sessions, UI độc lập engine và không tự xóa video người dùng. Chưa có sửa chữa nghiệp vụ nào được áp dụng trong audit này.

## Cách tái hiện bằng chứng

Từ repository root:

```powershell
npm test
.venv\Scripts\python.exe docs/reviews/2026-11-14-system-bug-audit-probes.py
npm audit --json
.venv\Scripts\python.exe -m pip_audit --format json --progress-spinner off
.venv\Scripts\python.exe -m pip check
```

Không chạy probe như điều kiện acceptance sau khi sửa: chúng đang mô tả hành vi lỗi đã quan sát. Không dùng runtime JSON/log/video thật để bổ sung fixture. Khi cần tái hiện cài đặt/task thật, dùng VM disposable và task namespace riêng, không dùng VPS đang live.
