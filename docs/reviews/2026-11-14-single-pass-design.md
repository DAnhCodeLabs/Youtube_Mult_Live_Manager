# Thiết kế và triển khai: phát hết một video rồi hoàn thành

Trạng thái: **IMPLEMENTED — StreamNexa 1.5.0; bằng chứng nghiệm thu bên dưới**.
Ngày: 2026-11-14. Baseline đọc: StreamNexa 1.4.0, protocol 4; architecture checker CURRENT, 71 source inputs.
Các mục 1–10 giữ lập luận và phạm vi thiết kế ban đầu; mục 11 ghi quyết định triển khai thực tế và các giới hạn. Bản đồ hiện hành nằm trong docs/ai-context, không dùng các phương án dự kiến bên dưới để ghi đè mã đã kiểm chứng.

## 1. Yêu cầu và quyết định đã xác nhận

- Chọn một video trên máy hoặc file Google Drive công khai; đặt giờ phát.
- Phát từ đầu đến cuối video một lượt; không tự quay vòng nguồn khi hết video.
- Thời lượng lấy từ video, không buộc người dùng nhập lại số giờ/phút.
- Hết video hợp lệ: đóng đầu ra và hiển thị Hoàn thành; không tự tạo phiên mới.
- Người dùng đã chọn: mất mạng/engine restart thì tự phát tiếp phần còn lại.
- Người dùng đã chọn: Drive chưa tải xong lúc đến hẹn thì tải xong, kiểm tra đạt rồi phát muộn; vẫn phát đầy đủ video.
- Lưu cấu hình và kích hoạt phát/lịch là hai ý định khác nhau. Lưu đơn thuần không tự phát. Có thể có nút rõ nghĩa “Lưu & kích hoạt lịch” thực hiện cả hai thao tác có xác nhận.
- Đóng Qt không dừng tải, lịch, phục hồi hoặc FFmpeg. Các chế độ lặp hiện có giữ nguyên hành vi.

Ví dụ video dài 1 giờ, hẹn 20:00 theo giờ VPS:

| Tình huống | Hành vi mong muốn |
|---|---|
| Video sẵn sàng | Bắt đầu khoảng 20:00, phát đến cuối, hoàn thành khoảng 21:00 |
| Drive tải/kiểm tra xong 20:10 | Bắt đầu khoảng 20:10, phát đầy đủ, hoàn thành khoảng 21:10 |
| Gián đoạn khi đang phát | Giữ phiên và vị trí nguồn; kết nối lại, tiếp tục phần còn lại; giờ kết thúc lùi theo thực tế |
| Người dùng bấm Dừng | Stopped, không tự phát tiếp; không báo Hoàn thành |
| Video lỗi/nguồn bị thay thế | Báo lỗi có lý do, không tự dùng file khác hay quay về đầu để che lỗi |

Các giờ kết thúc là dự kiến, không cam kết thời lượng bản lưu YouTube chính xác từng millisecond.

## 2. Những điểm mã hiện tại chưa đáp ứng

| Nguồn đã đối chiếu | Thực trạng | Hệ quả với nghiệp vụ mới |
|---|---|---|
| `backend/media.py:build_ffmpeg_args` | Luôn thêm `-stream_loop -1`; thời lượng hữu hạn dùng `-t` | Điền duration bằng độ dài video vẫn là nguồn có lặp, không phải cơ chế một lượt |
| `backend/media.py:MediaInfo`, probe/parser | Có duration từ format/container; chưa phải endpoint video/audio đã đối chiếu | Có thể dùng cho ước tính, chưa đủ làm bằng chứng video đã phát hết |
| `backend/models.py:StreamConfig` | Có duration/run247; mode hiện biểu diễn Copy | Cần trục playback riêng, không tái sử dụng trường mode |
| `backend/manager.py:_initialize_media_target`, `_launch`, `_finish_process` | Target cộng bù calibration; hoàn tất dựa target; hard end hữu hạn neo theo lịch/thêm 50 giây; không có seek tiếp nguồn | Có thể cắt thiếu sau outage hoặc lặp đoạn đầu qua retry nếu tái dùng nguyên nhánh hiện tại |
| `backend/manager.py:_consume_progress`, session store | Checkpoint lượng media cộng dồn, không lưu đầy đủ cursor/ánh xạ timeline của file | Tổng lượng đã gửi không bằng phạm vi nội dung nguồn đã đi qua |
| `backend/engine.py` Drive worker | Tải -> add/update config -> bỏ job; không tự kích hoạt; kiểm tra lịch quá khứ có thể chặn finalize | Cần ý định kích hoạt bền vững và chính sách phát muộn riêng |
| `backend/engine.py:_reset_drive_jobs` | Config UID đã tồn tại có thể đủ để bỏ job sau restart | Với lịch đang chờ tải, config đã lưu chưa chứng minh intent đã chuyển giao; cần thêm bước xác nhận |
| Qt form/contract/client/bridge | Chọn duration hoặc 24/7; chưa có playback mode/capability mới | Phải thêm lựa chọn và dữ liệu chỉ đọc về thời lượng/tiến độ nguồn |

Nghiệp vụ này cần mở rộng backend. Ràng buộc “backend không đổi” của lần chuyển giao diện trước không thể dùng để thực hiện tính năng chỉ bằng Qt.

## 3. Mô hình cấu hình

Đề xuất trường `playbackMode` độc lập với `mode=Copy`:

| Giá trị đề xuất | Ý nghĩa |
|---|---|
| `repeat_duration` | Hành vi cũ: lặp nguồn đến thời lượng người dùng nhập |
| `repeat_forever` | Hành vi cũ: lặp nguồn liên tục 24/7 |
| `once` | Hành vi mới: đọc một lượt đến cuối video, có phục hồi vị trí nguồn |

Cấu hình cũ thiếu playbackMode ánh xạ theo Run247: true -> repeat_forever; false -> repeat_duration. Với bản ghi mới, playbackMode là nguồn quyết định; các trường legacy chỉ được dẫn xuất/kiểm tra nhất quán, không duy trì nhiều cờ độc lập mâu thuẫn. Duration của once là metadata chỉ đọc, không lấy số người dùng nhập làm điều kiện cắt.

Snapshot nguồn cho phiên gồm identity/signature file, stream video/audio đã chọn, timeline bắt đầu/kết thúc và duration chuẩn hóa bằng số nguyên microsecond. Thay file sau khi kích hoạt phải làm mất hiệu lực snapshot; không tiếp tục cursor cũ trên nội dung mới. Chỉ số size/mtime là phát hiện thay đổi thông thường, không phải chứng minh toàn vẹn mật mã.

## 4. Luồng kích hoạt và Drive

Luồng nghiệp vụ: chọn nguồn -> lưu/tải -> người dùng chủ động kích hoạt -> chờ cả giờ hẹn và tài nguyên sẵn sàng -> phát -> EOF hợp lệ -> hoàn thành.

- Local: kiểm tra media, lấy metadata, lưu cấu hình. Start tạo session/armed intent và scheduler xử lý đến hẹn.
- Drive: tải ngay theo hàng đợi hiện có. Người dùng được kích hoạt lịch trước khi tải xong; ý định này lưu trong job với config UID/session ID ổn định.
- Chỉ khi job đã được kích hoạt mới được tự chuyển sang Waiting/Live. Job chỉ được lưu không tự chạy sau download.
- Thời điểm bắt đầu: khi đồng thời đã đến giờ hẹn, tải/preflight hoàn tất và admission tài nguyên đạt. Nếu đã trễ do tải thì bắt đầu lúc thực sự sẵn sàng, không bỏ đoạn đầu cho kịp giờ kết thúc cũ.
- Giữ cả requestedStartAt và actualStartedAt; UI/notification thể hiện số phút trễ, không âm thầm sửa giờ hẹn gốc.
- Nới kiểm tra lịch quá khứ chỉ trong đường thực thi có ý định kích hoạt hợp lệ đã persist. Không tắt validation lịch quá khứ toàn hệ thống.

Khuyến nghị mở rộng lệnh start/stop hiện có để chấp nhận đúng một trong id của stream hoặc jobId của Drive, giữ tương thích request id cũ. Start(jobId) kích hoạt; Stop(jobId) hủy ý định lịch nhưng có thể giữ download. Cancel-drive-job hủy cả job và ý định của nó theo quy tắc an toàn hiện có. Stop/handoff/spawn dùng cùng cơ chế khóa/generation để sau khi Stop thành công không còn auto-start trễ.

Chuyển giao bền vững giữa hai store theo các bước idempotent: media sẵn sàng -> config đã commit -> intent của cùng UID/session đã commit -> xác nhận handoff -> bỏ job. Không xóa job chỉ vì config tồn tại. Crash tại bất kỳ bước nào phải khôi phục theo UID/session/generation, không tạo config/session/FFmpeg thứ hai. Nếu config lưu được nhưng kích hoạt thất bại, UI báo rõ “đã lưu, chưa kích hoạt”.

## 5. Phát một lượt và hoàn tất

- Nhánh once dùng `-stream_loop 0` hoặc bỏ tùy chọn loop. Giữ `-re`, copy H.264 và chuẩn hóa AAC hiện có; không tự thêm video transcoding/filter.
- Không dùng `-t` bằng duration metadata hay calibration làm điều kiện hoàn tất thông thường. Đầu ra đọc đến cuối nội dung nguồn hợp lệ.
- Preflight bổ sung endpoint/time base video được chọn và đối chiếu audio/container. Metadata thiếu/không hữu hạn hoặc chênh lệch track đáng kể phải được xử lý rõ: từ chối once hoặc kiểm tra bổ sung trước khi kích hoạt, không đoán duration.
- Không thêm `-shortest` mù quáng: audio ngắn hơn có thể làm cắt phần cuối video. Chính sách track không khớp phải có test trước khi chấp nhận.
- Điều kiện hoàn thành: FFmpeg đóng bình thường, tiến trình không bị Stop/watchdog/kill, có final progress, nguồn đã đi tới endpoint hợp lệ trong dung sai theo time base/frame/audio packet và không có dấu hiệu kết thúc sớm/lỗi đọc.
- `progress=end` hoặc exit 0 đứng một mình không đủ chứng minh hoàn thành. Tổng media cộng dồn vượt duration sau nhiều lần retry cũng không đủ.
- Persist terminal outcome/final cursor trước khi công bố Hoàn thành. Lỗi persist không được làm khởi chạy lại nguồn trong RAM. Sau restart, terminal record không tạo lại session. Giữ kết quả cuối có giới hạn theo stream để không tăng journal vô hạn.
- Chế độ once không áp dụng bù calibration và không tạo mẫu calibration của nhánh thời lượng.

FFmpeg xác định loop 0 là không lặp, -1 là lặp vô hạn: https://ffmpeg.org/ffmpeg.html#Main-options .

## 6. Phục hồi vị trí nguồn

Tách ba khái niệm: vị trí duy nhất trên timeline nguồn, tổng media đầu ra qua các attempt và thời gian tường. Checkpoint mới lưu cursor nguồn, offset thực tế của attempt, ánh xạ timestamp và identity nguồn; không suy ra phần còn lại chỉ bằng tổng out_time_us của nhiều lần phát từ đầu.

Khi phục hồi: kiểm tra cùng file -> chọn điểm seek/keyframe phù hợp gần checkpoint -> khởi chạy không loop -> theo dõi timeline nguồn -> tiếp tục đến EOF. Tính tiến độ phần trăm theo cursor nguồn; phần replay tại điểm nối không được cộng để làm đạt 100% sớm. Cursor tại EOF/terminal không được fallback về 0 hoặc seek quá EOF rồi khởi động lại.

Giới hạn kỹ thuật: input seek trong stream copy có thể bắt đầu ở seek point trước mốc yêu cầu. Sau sự cố, checkpoint cũng có thể cũ hơn packet cuối. Vì vậy có thể phát lại một đoạn quanh điểm nối; độ dài phụ thuộc checkpoint/GOP của file, không đảm bảo luôn chỉ vài giây. Không thể bảo đảm delivery exactly-once/frame-exact tới YouTube chỉ từ tiến độ FFmpeg cục bộ. Nếu yêu cầu tuyệt đối không lặp bất kỳ frame nào sau crash, cần thay đổi ràng buộc sản phẩm/encoder/protocol, không thể hứa trong thiết kế copy-only hiện tại.

Không tự chọn keyframe phía sau để che replay vì có thể bỏ mất nội dung. Ưu tiên giữ nội dung và thông báo recovered; kiểm chứng A/V sync, B-frame, time base, nonzero start PTS và GOP dài bằng FFmpeg/receiver thật.

Tham khảo giới hạn seek/stream copy của FFmpeg: https://ffmpeg.org/ffmpeg.html#Main-options .

## 7. Deadline, retry và trạng thái

Chính sách mới ưu tiên phát đủ nội dung. Giữ giờ kết thúc dự kiến để hiển thị, nhưng không kế thừa trần lịch +50 giây vốn có thể cắt phần còn lại sau downtime dài. Watchdog stall/RAM/disk vẫn hoạt động. Có backoff và ngân sách thời gian phục hồi/cap an toàn riêng cho once; con số ngân sách là tham số vận hành cần chốt khi triển khai, không tự thay đổi chính sách hai chế độ cũ.

Quá cap an toàn, file hỏng/đổi hoặc không thể tiếp tục: báo Interrupted/Error có reason, không gắn nhãn Hoàn thành đủ video. Stop của người dùng: Stopped, xóa/disarm ý định trước khi dừng. Tự phục hồi giữ session ID/cursor; Start thủ công từ Stopped là phiên mới từ đầu và phải thể hiện rõ trong xác nhận. Hoàn thành không tự lặp hoặc tự tái kích hoạt khi restart.

Pending Drive giữ trạng thái download riêng và activationState riêng; UI chiếu “Đã hẹn — đang chờ video”, “Trễ lịch — sẽ phát khi sẵn sàng”. Không cần nhét tất cả trạng thái asset vào enum runtime stream nếu config chưa tồn tại.

## 8. API, lưu trữ và giao diện

- Endpoint đề xuất inspect-video: đọc metadata/preflight có giới hạn bằng backend, phục vụ preview thời lượng local. Qt thực hiện bất đồng bộ và bỏ kết quả cũ nếu người dùng đã chọn file khác. Drive hiện thời lượng sau tải và kiểm tra.
- Thêm capability single-pass-playback-v1; Qt mới phải kiểm tra capability trước khi gửi once. Quyết định protocol bump đi cùng review tương thích; không để engine cũ bỏ qua playbackMode rồi bật loop.
- Session-v4/Drive-job-v2 là phương án version schema đề xuất cho cursor, source snapshot, activation và handoff. Đọc dữ liệu cũ theo default legacy; kiểm tra version/required fields. Cần backup/migration và quy trình rollback có kiểm soát; không mặc định engine cũ an toàn với dữ liệu mới.
- Qt thay lựa chọn duration/24/7 bằng ba lựa chọn playback. Once hiển thị “Phát hết video một lần”, duration chỉ đọc, tiến độ đã phát/còn lại, giờ hẹn và giờ bắt đầu thực tế khi trễ. Không cho bật once và 24/7 cùng lúc.
- Nút Lưu giữ hành vi lưu đơn thuần. Nút Kích hoạt lịch hoặc Lưu & kích hoạt lịch thể hiện rõ ý định tạo phiên; lỗi giữa hai bước không được báo thành công toàn bộ hoặc tạo queue trùng.
- Đồng bộ projection UI, client/bridge allowlist, notification/journal whitelist, startup recovery và validators/maps. Không lưu URL/stream key vào checkpoint hay log.

## 9. Ranh giới với YouTube

Engine hết video/đóng RTMPS và trạng thái broadcast trên YouTube là hai sự kiện khác nhau. Hệ thống hiện chỉ dùng stream key, không xác nhận lifecycle bằng YouTube API.

YouTube enableAutoStop điều khiển việc tự kết thúc broadcast sau khi ngừng nhận stream; tài liệu hiện mô tả khoảng một phút. Mất mạng đủ lâu có thể làm YouTube kết thúc broadcast trước khi backend phục hồi. Khi đó không thể cam kết tiếp tục cùng broadcast chỉ bằng stream key. Không được tự tạo buổi live mới hoặc báo thành công đã phục hồi YouTube khi không có bằng chứng.

Trong phạm vi hiện tại, cam kết là điều phối/khôi phục phía encoder và báo lỗi khi không thể tiếp tục; Auto-stop là thiết lập phía YouTube cần hiểu khi vận hành. Nếu cần điều khiển/xác nhận chắc chắn lifecycle broadcast sau mọi outage, đó là hạng mục tích hợp YouTube API/OAuth cần thiết kế riêng.

Nguồn chính thức: https://developers.google.com/youtube/data/live/reference/rest/v3/liveBroadcasts#contentDetails.enableAutoStop .

## 10. Phạm vi triển khai và nghiệm thu dự kiến

| Giai đoạn | Thành phần | Gate trước khi sang bước kế |
|---|---|---|
| 1. Schema/contract | models, config/session/Drive stores, capability | Legacy round-trip, migration/rejection dữ liệu không hợp lệ, playback không xung đột Copy/run247 |
| 2. Media/EOF | media + manager | Local synthetic video đọc một lượt, không rewind; A/V duration/EOF/truncation; không calibration; hai nhánh cũ giữ nguyên |
| 3. Recovery | manager/session store | Outage, crash, checkpoint trễ, long GOP, cursor gần/cuối file; không cộng replay làm hoàn thành sớm; stop không tự recover |
| 4. Drive/lịch | engine/job store/scheduler | Tải trước/đúng/sau hẹn; preflight fail; save-only; arm/cancel/stop race; crash từng bước handoff, không double spawn |
| 5. Qt/tích hợp | dialogs, contract, app, bridge/client; notification/journal; maps | Form async, duration auto, late/recovery projection, old-client protection, full regression/source/VBS/native/MSI gates |

Nghiệm thu bằng file synthetic có dấu mốc nội dung đầu/giữa/cuối và local RTMP receiver thật; không chỉ assert tham số FFmpeg. Đặc biệt kiểm tra đoạn cuối, file có audio lệch độ dài, keyframe thưa, mất mạng lâu hơn 50 giây, engine restart khi chờ tải và sau EOF trước commit terminal. Toàn bộ test hiện có phải tiếp tục đạt; kiểm tra cài/runtime trên Server 2012 R2 và Windows 10/11 vẫn là gate môi trường riêng.

## 11. Triển khai 1.5.0 và nghiệm thu

- Có mã thực tế trong backend/single_pass.py, media/models/manager/engine, Qt contract/dialog/app/client/bridge và notification/journal; không thêm dependency hay thay đổi topology.
- Ba playbackMode: repeat_duration / repeat_forever / once. Record cũ mặc định đúng hai chế độ lặp; persisted legacy giữ nguyên bộ key. Once lưu Duration=0 và trường PlaybackMode riêng; engine cũ không phải mục tiêu rollback được hỗ trợ.
- Once dùng số frame/FPS làm độ dài nguồn, frame= progress làm cursor nội dung duy nhất, keyframe trước cursor làm điểm phục hồi. EOF yêu cầu exit 0 + progress=end + đủ toàn bộ frame của attempt, không deadline/watchdog/resource termination. Không dùng -t hay loop; chưa xác nhận EOF không được báo hoàn thành.
- Timeline A/V phải xác định và khớp trong max(100 ms, hai frame); thiếu audio duration bị từ chối rõ. Stat size/mtime nhận biết thay đổi nguồn thông thường, không phải chứng minh nội dung bất biến bằng hash mật mã.
- hardEnd riêng = lần launch thực tế đầu + độ dài nguồn + recoveryTimeoutSeconds, mặc định 1800 giây, cho phép 60–86400 giây. Không thay trần +50 giây của timed-loop. Once không calibration. Quá cap báo Error.
- Session store ghi v4, Drive store v2; loader cấu trúc mở vẫn đọc record cũ. Snapshot/cursor/terminal được manager kiểm tra. Không có migration phá hủy dữ liệu hay cam kết phần mềm cũ đọc dữ liệu mới. Lưu marker completed/stopped/failed cùng activationId; Finalizing chờ commit hoàn thành mà không respawn trong RAM. Crash trước commit terminal vẫn có thể replay đoạn cuối theo checkpoint cũ.
- Save & activate Drive ghi tác vụ và armed/activationId cùng một commit, tránh tải xong trước lệnh Start thứ hai. Drive armed và tải độc lập; configCommitted/handoff và cùng activationId làm hàng rào thử lại Start. Dừng/hủy tải là hai thao tác riêng; config bị sửa trước handoff sẽ bị từ chối kích hoạt. Save-only không Start dù tải muộn. Aliases activated ẩn khỏi UI và đối soát khi khởi động lại.
- Protocol giữ 4, thêm capability single-pass-playback-v1. UI mới từ chối engine cũ đang chạy; không tự kill/restart dịch vụ thực. Cần maintenance upgrade/restart và backup phù hợp trước rollback.
- Qt signal adapters nhận rõ tham số emitted từ signal; helper button tiêu thụ checked trước khi gọi action không tham số, tương thích callable đã biên dịch Nuitka. Gate bản đóng gói đã bắt lỗi signal mà nguồn không gặp; smoke bổ sung đổi chế độ/bật lịch và bấm Lưu/Kích hoạt thực.
- Source/VBS/native smoke mở cửa sổ thật, kiểm tra form ba chế độ và chạy inspect-video/save-only/future schedule/Stop qua daemon thật với video synthetic. Unit/integration dùng fault injection để tái hiện lỗi đĩa/race, đồng thời có FFmpeg và RTMP receiver thật cho luồng media; không thay nghiệp vụ production bằng mock.

Kết quả cuối cùng và checksum bộ cài được ghi trong docs/ai-context/VALIDATION.md sau khi các gate hoàn tất. Server 2012 R2/Windows 10/11 cài đặt thực, kiểm thử dài hạn và broadcast thật trên YouTube vẫn cần môi trường đích; kết quả trên máy build không thay thế các bước đó. Không đọc token, log, JSON vận hành hay video người dùng và không điều khiển phiên live thực trong quá trình kiểm tra.
