StreamNexa 1.8.0 — Python Desktop
===================================

Chạy bản dev
------------
1. Không cần cài Python hay công cụ nào vào Windows.
2. Mở run.bat. BAT tự kiểm tra và cài những gì còn thiếu vào trong thư mục
   dự án (Python, thư viện, Qt, FFmpeg) rồi mở ứng dụng.

Cài trên VPS mới
----------------
1. Cài Git, rồi tải mã nguồn: git clone <link repo>
2. Mở run.bat và giữ cửa sổ tới khi ứng dụng hiện lên. Lần đầu tải khoảng
   300 MB, cần 2 GB ổ đĩa trống. Mất mạng giữa chừng thì mở lại run.bat.
3. Cấu hình live, khóa luồng và video không nằm trong Git: nhập lại trên VPS.
Cập nhật: git pull rồi mở run.bat; thư viện thay đổi sẽ tự cài thêm.
Engine đang chạy vẫn giữ mã cũ: khi không có live, khởi động lại VPS (hoặc
kết thúc pythonw.exe trong Task Manager) trước khi mở run.bat.
Yêu cầu: Windows x64 có giao diện (Desktop Experience).
Tự chạy sau khi VPS khởi động lại là tùy chọn, bật bằng terminal quyền
Administrator: .venv\Scripts\python.exe -m devtools.background install

Bố cục thư mục:
  data/                       dữ liệu bản dev: cấu hình, khóa (đã mã hóa),
                              token, logs/, videos/ (giống ProgramData)
  bin/                        ffmpeg.exe, ffprobe.exe
  backend/ streamnexa_ui/     mã engine và giao diện
  build/ devtools/ tests/     đóng gói, công cụ vận hành, kiểm thử
  docs/                       tài liệu kiến trúc và bằng chứng kiểm thử
Bản sao dự án kiểu cũ (dữ liệu nằm ở gốc) được run.bat tự chuyển vào data/
và bin/ một lần, khi engine chưa chạy; không ghi đè dữ liệu đã có.

Mọi runtime và cache nằm trong dự án:
  .runtime/backend-python312  CPython 3.12.10 chính thức của PSF (backend)
  .venv                       môi trường backend dựng từ runtime trên
  .runtime/qt-python310       CPython 3.10.11 + PySide2 (giao diện)
  .runtime/cache              cache pip/Nuitka/NuGet/WiX
  .runtime/tools/wix          WiX 6.0.2 (chỉ khi cần đóng gói)
Gói Python được ghim SHA-256 và kiểm chữ ký Authenticode của PSF.
Sửa/dựng lại thủ công: .runtime\backend-python312\python.exe -I dev.py setup
Thêm công cụ kiểm thử (cần cho verify): .venv\Scripts\python.exe dev.py setup --dev
Thêm công cụ đóng gói: .venv\Scripts\python.exe dev.py setup --packaging

run.bat chỉ gọi launcher Python. Cửa sổ BAT tự đóng sau khi khởi chạy;
engine và giao diện chạy bằng pythonw, không cần giữ terminal.
.venv mất Python gốc, cài dở hoặc thiếu file được phát hiện và cài bù tự động. Không tự cài Scheduled Task.
Chạy kiểm tra: .venv\Scripts\python.exe manage.py verify
Chạy chẩn đoán: .venv\Scripts\python.exe manage.py run

Toàn bộ mã ứng dụng và script vận hành do dự án duy trì đã là Python;
run.bat là điểm vào duy nhất bằng batch theo yêu cầu. Không còn script
PowerShell/VBScript trong đường chạy. XML/TOML là dữ liệu khai báo.

Tính năng mới của 1.8.0
-----------------------
Danh sách phát lấy video từ Google Drive: trong "Sửa danh sách…", dán
nhiều link Drive (mỗi dòng một link) là engine tải và kiểm tra ngay,
không cần thêm bước nào và không chờ tới lúc live:
  - kiểm tra link trong khoảng 1 giây (đã chia sẻ công khai chưa, có
    phải file video, đủ chỗ trên ổ đĩa chưa);
  - tải song song 2 video, tự thử lại tối đa 3 lần khi mạng chập chờn;
  - kiểm tra sớm: tải được 8 MB đầu là đọc định dạng, video không phát
    được (10-bit, HEVC…) bị dừng ngay, không phải chờ tải hết;
  - tải xong kiểm tra đầy đủ như video trên máy; chỉ khi mọi video
    "Sẵn sàng" mới bấm được Xong.
Video tải về nằm trong kho video của ứng dụng; playlist lưu đường dẫn
trên máy nên lúc phát không phụ thuộc Drive nữa.
Thời lượng live luôn đúng (cả 3 chế độ): video live trên YouTube dài
đúng bằng thời lượng đã nhập / thời lượng video / tổng các video trong
playlist, lệch vài giây. Rớt mạng, mất điện, VPS khởi động lại hay mạng
chậm thì app phát bù cho đủ (không còn mốc cắt +50 giây); chỉ dừng hẳn
nếu gián đoạn vượt quỹ phục hồi 30 phút. Đo thực tế: mất mạng 70 giây
→ vẫn đủ 20,14/20 giây; engine bị tắt cứng 20 giây → +1,5 đến +2,2 giây.

Tính năng của 1.7.0
-------------------
Danh sách phát: một live phát nối nhiều video trên máy (2–200 video),
theo thứ tự hoặc ngẫu nhiên, lặp theo thời lượng, 24/7 hoặc một lượt.
Mỗi video là một lần kết nối FFmpeg; chuyển video có khoảng nối ngắn
(đo được dưới 1 giây phía máy nhận). Mất mạng giữa chừng thì phát tiếp
đúng video đó (lùi tối đa 5 giây), không quay lại đầu danh sách; engine
khởi động lại cũng tiếp tục đúng video. Video hỏng/mất được bỏ qua.
Bảo vệ tốc độ phát (Upload → Đường truyền):
  1. luôn bật: sau đợt nghẽn ngắn live tự bù phần chậm, tối đa 1,1x;
  2. đo "nợ thời gian" của từng live;
  3. chẩn đoán: đường upload chung quá tải / máy quá tải / kết nối riêng;
  4. Tự xử lý: chỉ kết nối riêng mới được tự nối lại (tối đa 3 lần/giờ,
     cách nhau ≥10 phút, một live mỗi lần, không làm khi sắp hết giờ),
     rồi chuyển server dự phòng; quá giới hạn thì báo "cần xử lý".
Cảnh báo tốc độ có mẫu tin Telegram riêng (🐢, 🔁, ✅, ❗).

Bản đóng gói Windows x64
-----------------------
Hiện chưa có bộ cài trong dự án. Khi chốt nâng cấp, tạo bộ cài bằng:
  .venv\Scripts\python.exe dev.py setup --packaging   (cài WiX vào dự án)
  .venv\Scripts\python.exe manage.py release
Kết quả: artifacts/installer/StreamNexa-V<phiên bản>-Qt-x64.msi,
artifacts/release/StreamNexa-V<phiên bản>-Qt-x64.zip và SHA256SUMS.txt.
Không cần cài Python trên máy sử dụng. Giữ nguyên toàn bộ thư mục khi giải nén.
Đích: Windows Server 2012 R2 Desktop Experience, Windows 10/11 x64.
Đã đạt kiểm tra tự động bản native và ảnh trích xuất MSI trên Windows 11;
chưa xác nhận cài đặt/reboot trên cả ba OS. Bộ cài chưa ký Authenticode.
Trên máy thử, chạy resources/checker/StreamNexa-Check.exe trong thư mục app;
gửi báo cáo StreamNexa-check-*.json ở Desktop (hoặc TEMP). Không gửi secrets.
Đọc KIEM-THU-WINDOWS.txt trong bản ZIP để thử cài/gỡ/reboot và nghiệp vụ.
Checker dùng dữ liệu tạm/port riêng, không dùng phiên live hiện hữu.
Code cài ở Program Files; dữ liệu ở C:\ProgramData\StreamNexa, tách bản dev.
Từ 1.5.2, supervisor (SYSTEM) khóa quyền thư mục dữ liệu: chỉ SYSTEM và
Administrators đọc/ghi cấu hình, khóa luồng, Telegram, token engine;
người dùng đăng nhập máy (console/RDP) được xem danh sách, đọc log, thêm
video vào thư mục videos và đọc token để mở giao diện.

Runtime và giao diện
--------------------
Backend dùng .venv Python 3.12. Giao diện PySide2/Qt 5 dùng Python 3.10.11
riêng tại .runtime/qt-python310. Không chạy backend bằng runtime UI.
Giữ Qt 5 để hướng tới Windows Server 2012 R2 và Windows 10/11 x64;
kiểm tra trên máy dev không thay thế nghiệm thu OS đích.

Luồng nghiệp vụ
---------------
- Livestream local hoặc file Google Drive công khai; lịch bắt đầu, lặp theo
  thời lượng HH:MM:SS.mmm, lặp 24/7 hoặc phát hết video một lần.
- Lưu cấu hình không tự phát. Chọn Bắt đầu hoặc Lưu & kích hoạt lịch.
- Phát một lượt: thời lượng lấy từ nguồn, EOF hợp lệ thì dừng; không loop.
  Drive đã kích hoạt mà tải muộn sẽ phát muộn đầy đủ video.
- Một lượt phục hồi từ checkpoint/keyframe trước vị trí đã phát; có thể phát
  lại đoạn nối. Giới hạn an toàn = nguồn + dự phòng phục hồi từ lần phát đầu,
  mặc định thêm 30 phút, điều chỉnh 1 phút–24 giờ. Hết giới hạn báo Lỗi.
- Dừng lịch chờ video không hủy tải. Hủy tải là thao tác riêng khi được phép.
- Đóng giao diện không dừng engine/lịch/FFmpeg. Mở lại dùng cùng engine.
- Video chỉ copy H.264 8-bit yuv420p/yuvj420p, progressive CFR <=60 FPS,
  tối đa 8K theo preflight; cần AAC. Không encode/scale/rotate/FPS video.
  Một lượt yêu cầu timeline audio/video xác định và khớp nhau.
- Chế độ lặp theo thời lượng giữ media clock cộng dồn và hard cap cũ.
- Bảo trì tự động không xóa video hoàn tất. Log/journal che khóa luồng;
  các JSON cấu hình (và bản .bak) được ghi với quyền riêng tư.
- Engine không bao giờ gửi khóa luồng đã lưu về giao diện. Khi sửa live,
  để trống ô khóa luồng sẽ giữ khóa cũ; nhập khóa mới để thay.
- Khóa luồng được mã hóa (Windows DPAPI, gắn với máy) trong streams.json và
  drive-jobs.json. File chép sang máy khác không đọc được khóa: sửa live và
  nhập lại khóa.
- Tùy chọn "Tự chuyển sang server dự phòng" (bật sẵn cho live mới): chỉ khi
  server chính YouTube không kết nối được 2 lần liên tiếp, live tự chuyển sang
  server dự phòng (có báo Telegram). Mất kết nối giữa chừng vẫn thử lại server
  chính như thường. Không tốn thêm băng thông.
- Bấm ô "Upload ước tính" để khai báo băng thông upload của máy. Engine cảnh
  báo (nhật ký + Telegram) khi live sắp bắt đầu đẩy tổng băng thông quá 80%.
- Telegram do engine quản lý, thông tin đã lưu được mã hóa DPAPI.

Engine nền tùy chọn
------------------
Xem: .venv\Scripts\python.exe -m devtools.background status
Cài/gỡ có chủ ý trong terminal Administrator bằng cùng lệnh, thay status
bằng install hoặc uninstall. Tác vụ có định danh riêng theo thư mục source,
chỉ thay đổi tác vụ xác minh thuộc checkout này. Không cài/gỡ tác vụ để test.

Bảo trì phiên bản
----------------
Engine đang chạy không tự nạp lại mã. Lập lịch bảo trì khi cần đổi engine;
không tắt engine đang có live/lịch chỉ để cập nhật giao diện.
Đóng RTMPS không xác nhận lifecycle broadcast phía YouTube. Hệ thống chưa
có YouTube API/OAuth để điều khiển chắc chắn broadcast sau outage dài.

Tài liệu kiến trúc và bằng chứng: docs/ai-context/README.md, VALIDATION.md.
Tái tạo bộ đóng gói trên máy build đã chuẩn bị: .venv\Scripts\python.exe
manage.py release (verify, native build, MSI/ICE, artifact gate, ZIP/checksum).
