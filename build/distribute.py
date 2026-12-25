"""Create the portable acceptance bundle only after MSI/native gates pass."""
from __future__ import annotations

import hashlib
from pathlib import Path
import zipfile

from build.metadata import ROOT, get_version


def write_guide(package: Path) -> None:
    version = get_version()
    (package / "KIEM-THU-WINDOWS.txt").write_text(f'''LiveSolis {version} x64 - Windows acceptance candidate
====================================================

Muc tieu: Windows Server 2012 R2 co Desktop Experience, Windows 10 x64,
Windows 11 x64. Khong can cai Python, Node hoac PowerShell script.
Day la ban de nghiem thu tren may dich; chi xac nhan dat tung OS sau khi
co bao cao tu chinh may do. Khong suy ra ket qua Server 2012 R2 tu Windows 11.

1. KIEM TRA KHONG CAN CAI DAT
   Giai nen ZIP vao thu muc local. Giu nguyen toan bo thu muc LiveSolis.
   Chay resources\\checker\\LiveSolis-Check.exe.
   Cong cu tao du lieu/video gia lap rieng trong TEMP va cong ngau nhien,
   mo UI/engine, kiem tra metadata/lich/Dung, roi don cac tien trinh do no tao.
   Khong doc hay dieu khien live/cau hinh dang van hanh.
   Ket qua PASS/FAIL hien trong console; file LiveSolis-check-*.json duoc
   ghi ra Desktop, hoac TEMP neu Desktop khong ton tai. Gui lai file JSON.
   Cong cu khong gui bao cao len mang va khong luu stream key/token.

2. KIEM TRA BO CAI TREN MAY THU/VM SACH
   Chay LiveSolis-V{version}-Qt-x64.msi; chap thuan quyen Administrator.
   Code duoc cai vao Program Files\\StreamNexa; du lieu o
   C:\\ProgramData\\StreamNexa. Khong thu cai/go tren may dang phat live.
   Mo LiveSolis tu shortcut: khong co console engine, hien da ket noi.
   Dong va mo lai UI: engine van hoat dong, khong phat sinh engine trung.
   Trong thu muc da cai, chay checker voi tham so --installed de kiem tra
   them quyen so huu Scheduled Task. Neu task khong doc duoc, chay checker
   trong terminal Administrator va gui ket qua; khong tu xoa task cua app khac.
   Khoi dong lai may thu, mo UI va xac nhan engine khoi dong tu dong.
   Ghi lai ket qua cai dat, reboot, mo lai va go cai dat tren tung OS.
   Du lieu ProgramData duoc giu khi go cai; sao luu truoc thu nang cap.

3. PHAM VI VA NGHIEM THU
   Checker PASS chung minh cac kiem tra tu dong ghi trong JSON, khong thay
   the ket qua cai/go/nang cap/reboot va live YouTube dai han.
   Thu rieng video local, Drive cong khai, lich, mot luot EOF, Dung va phuc
   hoi tren may thu. Khong gui stream key hay file cau hinh khi bao loi.
   Xac nhan Windows Server 2012 R2, Windows 10 va Windows 11 theo tung bao cao.
   Goi nay chua duoc ky Authenticode; SHA-256 de doi chieu tinh toan ven.
''', encoding="utf-8")


def main() -> None:
    version = get_version()
    package = ROOT / "artifacts/package-qt/LiveSolis"
    msi = ROOT / f"artifacts/installer/LiveSolis-V{version}-Qt-x64.msi"
    if not (package / "KIEM-THU-WINDOWS.txt").is_file() or not msi.is_file():
        raise RuntimeError("Build and validate the native package/MSI before distribution")
    output = ROOT / "artifacts/release"
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"LiveSolis-V{version}-Qt-x64.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as destination:
        for file in sorted(package.rglob("*")):
            if file.is_file(): destination.write(file, Path("LiveSolis") / file.relative_to(package))
    hashes = []
    for path in (msi, archive):
        with path.open("rb") as handle: digest = hashlib.file_digest(handle, "sha256").hexdigest()
        hashes.append(f"{digest}  {path.name}")
    (output / "SHA256SUMS.txt").write_text("\n".join(hashes) + "\n", encoding="utf-8")
    print("ACCEPTANCE_BUNDLE_READY: " + str(archive))


if __name__ == "__main__": main()
