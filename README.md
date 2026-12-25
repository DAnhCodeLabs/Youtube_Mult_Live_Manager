<img src="build/assets/livesolis.png" width="96" alt="Logo LiveSolis">

# LiveSolis

Ứng dụng Windows phát nhiều livestream YouTube cùng lúc từ video có sẵn: đặt lịch, lặp theo thời lượng, chạy 24/7 hoặc phát hết danh sách rồi dừng. Engine chạy độc lập, đóng giao diện thì live vẫn tiếp tục.

**Phiên bản:** 1.8.0 · **Chạy trên:** Windows 64-bit có giao diện (Windows 10/11, Windows Server bản Desktop Experience)

## Mục lục

- [Cài đặt](#cài-đặt)
- [Cập nhật](#cập-nhật)
- [Tính năng](#tính-năng)
- [Yêu cầu của video](#yêu-cầu-của-video)
- [Tự chạy khi máy khởi động lại](#tự-chạy-khi-máy-khởi-động-lại)
- [Bảo mật](#bảo-mật)
- [Dành cho phát triển](#dành-cho-phát-triển)
- [Đóng gói bộ cài](#đóng-gói-bộ-cài)

## Cài đặt

1. Cài [Git cho Windows](https://git-scm.com/download/win), rồi tải mã nguồn:

   ```powershell
   git clone https://github.com/DAnhCodeLabs/Youtube_Mult_Live_Manager.git
   ```

2. Mở `run.bat` trong thư mục vừa tải và giữ cửa sổ tới khi ứng dụng hiện lên.

`run.bat` tự cài những gì máy còn thiếu: Python, thư viện, Qt và FFmpeg. Lần đầu tải khoảng 300 MB, cần 2 GB ổ đĩa trống. Mọi thứ nằm trong thư mục dự án; trong Windows chỉ có thêm một tác vụ tự chạy nếu bạn đồng ý. Mất mạng giữa chừng thì mở lại `run.bat` để cài tiếp.

> [!NOTE]
> **Windows Server 2012 R2:** nếu thiếu, `run.bat` tự cài bản cập nhật KB2999226 của Microsoft mà Python cần, và báo nếu phải khởi động lại máy. Dùng Git 2.55, dòng cuối còn hỗ trợ Windows này.

> [!NOTE]
> Cấu hình live, khóa luồng và video không nằm trong Git. Khi chuyển sang máy mới, bạn nhập lại trên máy đó.

## Cập nhật

```powershell
git pull
```

Đóng ứng dụng rồi mở lại `run.bat`: thư viện thay đổi được cài thêm, engine được thay bằng bản mới.

> [!IMPORTANT]
> Khi đang có live, lịch chờ hoặc lượt tải Drive, engine cũ được giữ nguyên để không ngắt việc đang làm. Mở lại `run.bat` sau khi xong để nhận bản mới.

## Tính năng

### Cách phát

| Chế độ | Khi nào dừng |
|---|---|
| Lặp theo thời lượng | Phát đủ thời lượng đã nhập |
| Liên tục 24/7 | Khi bạn bấm Dừng |
| Phát một lượt | Hết video, hoặc hết video cuối của danh sách |

- **Lưu cấu hình không tự phát.** Live chỉ chạy khi bạn bấm Bắt đầu hoặc Lưu & kích hoạt lịch.
- **Phát đủ thời lượng.** Mất mạng hay mất điện thì ứng dụng phát bù phần còn thiếu, thường chỉ lệch vài giây. Gián đoạn vượt quỹ phục hồi (mặc định 30 phút) thì live dừng và báo lại.
- **Phát tiếp đúng chỗ.** Sau khi gián đoạn, live nối lại ở vị trí đang dở, có thể lặp lại vài giây. Nếu rớt nhiều lần, ứng dụng tự cân phần lặp để tổng thời lượng vẫn đúng.

### Danh sách phát và Google Drive

- Phát nối 2–200 video, theo thứ tự hoặc ngẫu nhiên. Mỗi lần chuyển video có một khoảng nối ngắn. Video hỏng hoặc bị mất được bỏ qua.
- **Mỗi danh sách chỉ nên có một loại video** (toàn 4K hoặc toàn 1080p). Khi trộn, YouTube từng hiện thiếu 18–80 giây dù ứng dụng đã gửi đủ; ứng dụng có cảnh báo nhưng không chặn.
- Dán nhiều link Google Drive, mỗi dòng một link: ứng dụng tải và kiểm tra ngay lúc tạo danh sách, không chờ tới giờ live.
- Link chưa chia sẻ công khai, file không phải video hoặc sai định dạng được báo sớm kèm lý do.
- Video đã tải nằm trong kho của ứng dụng, nên lúc phát không còn phụ thuộc Drive.

### Lên lịch hàng loạt

- Trang **Lên lịch hàng loạt**: mỗi dòng là một live, tối đa 100 dòng. Bảng luôn nằm gọn trong một màn hình, nhiều dòng thì sang trang.
- Nhập tên live trước, các nút trên dòng đó mới bấm được. Cách phát là ô chọn; Video là nút mở cửa sổ chọn file hoặc dán link Google Drive; giờ bắt đầu gõ `20:00` hoặc `25/12 20:00`.
- Dán được từ Excel và Google Sheets, tạo dòng từ nhiều video. Bấm chuột phải vào bảng để nhân đôi dòng, điền xuống (Ctrl+D), điền giờ cách đều, hoàn tác (Ctrl+Z) và mở cài đặt chung.
- App kiểm tra từng dòng và báo lý do: thiếu thông tin, video hỏng, giờ đã qua, hai live trùng khóa và trùng giờ.
- Bản nháp tự lưu, khóa luồng được mã hóa. Dòng chưa đạt ở lại bảng, không chặn dòng khác. Lên lịch xong có thể đóng app.

**Nhập từ file Excel** (nút **Excel** ở trang này; máy chạy ứng dụng không cần cài Excel):

1. Bấm **Excel → Lấy file mẫu để điền**. File được lưu trong `data/excel`; chép sang máy có Excel nếu cần. File có sẵn danh sách chọn, cột tự kiểm tra, trang ví dụ và trang hướng dẫn.
2. Điền mỗi live một dòng. Ô Video nhận đường dẫn file, đường dẫn thư mục (lấy mọi video bên trong) hoặc link Google Drive; nhiều video thì xuống dòng bằng Alt+Enter.
3. Bấm **Excel → Nhập từ file Excel…** hoặc kéo thả file vào bảng. File đúng hết thì vào bảng ngay và **thay toàn bộ bảng cũ**. Có dòng sai thì ứng dụng chỉ rõ; sửa trong Excel, lưu rồi bấm **Đọc lại file**.
4. Muốn đổi gì, sửa file rồi nhập lại. Ô khóa để trống thì live cùng tên giữ khóa đã dán trong ứng dụng. Nhập xong chưa phát gì; bạn kiểm tra rồi bấm **Lên lịch**. Ctrl+Z để hoàn tác.

Link Google Drive đã tải rồi được dùng lại, kể cả ở live khác, khi nhập lại file hoặc sau khi khởi động lại máy. Muốn tải bản mới của cùng link, xóa video đó ở Kho video trước.

**Excel → Xuất bảng này ra Excel** để sửa hàng loạt rồi nhập lại; khóa luồng không bao giờ được xuất ra. Ngược lại, khóa bạn tự gõ vào file Excel là chữ thường: đừng chia sẻ file đó, hoặc để trống và dán khóa trong ứng dụng.

### Xóa nhiều dòng

- Trang Livestream và Kho video có ô tích đầu mỗi dòng. Ô ở tiêu đề tích cả trang; giữ Shift để tích một dải.
- Live đang chạy, đang chờ lịch và video đang được dùng không tích được. App hỏi lại một lần rồi xóa lần lượt và báo mục nào chưa xóa được.

### Giữ live ổn định

- **Bù chậm:** sau một đợt nghẽn ngắn, live tự đuổi kịp ở tốc độ tối đa 1,1x.
- **Đúng giờ khi mạng chậm:** live lặp theo thời lượng vẫn kết thúc đúng thời lượng đã nhập. Live phát một lượt không bị cắt, nên có thể dài hơn khi mạng chậm.
- **Tự nối lại:** chỉ khi kết nối riêng của một live bị chậm kéo dài, tối đa 3 lần mỗi giờ. Nếu cả đường truyền hoặc máy quá tải, ứng dụng chỉ cảnh báo.
- **Mỗi khóa luồng một live:** ứng dụng không cho hai live dùng chung khóa chạy trùng giờ.
- **Server dự phòng:** tự chuyển khi server chính của YouTube không kết nối được 2 lần liên tiếp.
- **Cảnh báo băng thông:** khai báo tốc độ upload ở ô "Upload ước tính" để được báo khi sắp vượt 80%. Lượng gửi thật cao hơn bitrate video khoảng 37%, nên hãy chừa dư.
- **Cửa sổ "Thông số máy":** mở cùng ứng dụng, hiện CPU, RAM, mạng, độ trễ tới YouTube. Tốc độ từng live nằm trên cùng, tự cập nhật khoảng 2 giây một lần (mượt, chậm, đang đuổi kịp, đang đứng). Log ẩn sẵn, bấm "Hiện log" khi cần, và luôn được ghi vào `logs/thong-so-may_<ngày>.log`. Đóng nhầm thì bấm "Thông số máy" ở cột trái. Khi đóng ứng dụng, việc đo cũng dừng; live vẫn chạy.
- **Nhật ký:** bấm **Thông số máy → Mở thư mục log**. Mỗi lần chạy, mỗi live có đúng một file trong `data/logs`, tên dạng `4_4K-Lap-45-phut_20261225_105200.log`. File ghi danh sách video, từng lần chuyển video, mất kết nối, tốc độ 5 phút một lần, và phần kết quả ở cuối. Engine khởi động lại giữa chừng thì ghi tiếp vào file cũ. Tự xóa sau 7 ngày.
- **Telegram:** báo khi live bắt đầu, hoàn thành, mất kết nối, phục hồi, phát chậm hoặc cần xử lý.

## Yêu cầu của video

Ứng dụng phát nguyên hình ảnh gốc, không mã hóa lại, nên video phải đúng định dạng:

| Mục | Yêu cầu |
|---|---|
| Hình ảnh | H.264 hoặc H.265 (HEVC), 8-bit (`yuv420p`), quét liên tục (progressive) |
| Tốc độ khung hình | Cố định (CFR), tối đa 60 fps |
| Độ phân giải | Tối đa 8K |
| Âm thanh | Bắt buộc có, dạng AAC |

Video không đạt được báo ngay khi chọn, kèm lý do.

## Tự chạy khi máy khởi động lại

Cài xong lần đầu, `run.bat` xin quyền Administrator một lần để engine tự chạy cùng Windows. Nhờ đó, live đang dở được phát tiếp sau khi máy khởi động lại mà không cần đăng nhập hay mở ứng dụng.

Nếu lúc đó bạn từ chối, bật lại bằng PowerShell **quyền Administrator** trong thư mục dự án:

```powershell
.venv\Scripts\python.exe -m devtools.background install
```

Thay `install` bằng `status` để xem trạng thái, `uninstall` để gỡ. Gỡ trước khi xóa hoặc di chuyển thư mục dự án.

> [!NOTE]
> Nếu mất kết nối quá lâu, YouTube có thể tự kết thúc buổi live. Ứng dụng không điều khiển được việc này.

## Bảo mật

- Khóa luồng và thông tin Telegram được mã hóa bằng Windows DPAPI và gắn với máy: chép file sang máy khác sẽ không đọc được, cần nhập lại.
- Khóa luồng được che trong nhật ký và không gửi ngược về giao diện. Khi sửa live, để trống ô khóa để giữ khóa cũ.
- Thư mục `data/` (cấu hình, khóa, nhật ký, video) không được đưa lên Git.
- Ứng dụng không tự xóa video đã tải xong.

## Dành cho phát triển

| Thư mục | Nội dung |
|---|---|
| `backend/` | Engine: lịch, phát, phục hồi (Python 3.12) |
| `streamnexa_ui/` | Giao diện PySide2 / Qt 5 (Python 3.10) |
| `build/`, `devtools/` | Chuẩn bị môi trường, đóng gói, công cụ vận hành |
| `tests/`, `backend/tests/` | Kiểm thử |
| `docs/ai-context/` | [Tài liệu kiến trúc](docs/ai-context/README.md) và [kết quả kiểm thử](docs/ai-context/VALIDATION.md) |
| `data/`, `bin/`, `.venv/`, `.runtime/` | Dữ liệu, FFmpeg và môi trường chạy; tự tạo, không có trong Git |

Cài thêm công cụ kiểm thử, chạy toàn bộ kiểm tra, hoặc chạy ứng dụng kèm chẩn đoán:

```powershell
.venv\Scripts\python.exe dev.py setup --dev
```
```powershell
.venv\Scripts\python.exe manage.py verify
```
```powershell
.venv\Scripts\python.exe manage.py run
```

Qt 5 được giữ lại để hướng tới Windows Server 2012 R2. Quy tắc khi sửa mã nằm trong [AGENTS.md](AGENTS.md).

## Đóng gói bộ cài

```powershell
.venv\Scripts\python.exe dev.py setup --packaging
```
```powershell
.venv\Scripts\python.exe manage.py release
```

Kết quả nằm trong `artifacts/`: bộ cài MSI, gói ZIP và mã kiểm tra SHA-256. Máy sử dụng bộ cài không cần Python. Chương trình cài vào Program Files, dữ liệu nằm ở `C:\ProgramData\StreamNexa` (tên cũ của ứng dụng, được giữ để không mất dữ liệu đang có).

- Bộ cài chưa được ký số, nên Windows có thể hiện cảnh báo khi cài.
- Chạy từ mã nguồn (`run.bat`) đã dùng thật trên một VPS Windows Server 2012 R2 với YouTube; xem [kết quả](docs/ai-context/VALIDATION.md).
- Việc cài đặt bộ MSI và khởi động lại trên Windows Server 2012 R2, Windows 10 và Windows 11 chưa được nghiệm thu trên máy thật. Trong gói ZIP có `KIEM-THU-WINDOWS.txt` hướng dẫn từng bước thử.
