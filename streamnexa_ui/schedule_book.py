"""Writes the LiveSolis schedule workbook: the empty template, or the batch table exported for editing.

Plain Office Open XML with the standard library. The file is meant to be filled in by people: drop-down lists,
checked cells, a live "Kiểm tra" column, an example sheet and a guide. `schedule_file` reads it back.
"""
from __future__ import annotations

import io
import os
import re
import struct
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape, quoteattr

from .schedule_file import EXCEL_EPOCH, MAX_LIVES, SHEET_NAME
from .sheet import MODE_NAMES, MODES, START_FORMAT, parse_duration

FONT = "Arial"
NAVY, BLUE, INK, GREY, LINE, SOFT = "0F1B2D", "1F5FD1", "1B2A41", "5B6B80", "D5DDE8", "F3F6FA"
FIRST = 6                              # first line of lives; titles are one above
LAST = FIRST + MAX_LIVES - 1
ORDERS = {"sequential": "Lần lượt", "shuffle": "Ngẫu nhiên"}
COLUMNS = (("STT", 6), ("Tên live *", 30), ("Khóa luồng", 25), ("Video *", 52), ("Cách phát *", 17), ("Thời lượng", 14),
           ("Ngày phát", 14), ("Giờ phát", 12), ("Thứ tự phát", 15), ("Ghi chú", 24), ("Kiểm tra", 27))
NAME, KEY, VIDEO, MODE, LENGTH, DATE, TIME, ORDER, NOTE, CHECK = "BCDEFGHIJK"
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
LINKS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"


def example_rows(now: datetime) -> list[dict[str, Any]]:
    evening = (now + timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
    return [
        {"name": "Lò sưởi đêm đông", "key": "abcd-efgh-ijkl-mnop-qrst", "videos": ["Lo suoi 1.mp4", "Lo suoi 2.mp4"], "mode": "repeat_duration",
         "duration": "03:00:00.000", "startAt": evening.strftime(START_FORMAT), "order": "sequential", "note": "2 video, lặp đủ 3 giờ"},
        {"name": "Nhạc Giáng sinh 24/7", "key": "bcde-fghi-jklm-nopq-rstu", "videos": [r"D:\Video\Giang sinh"], "mode": "repeat_forever",
         "duration": "", "startAt": (evening + timedelta(minutes=10)).strftime(START_FORMAT), "order": "shuffle",
         "note": "Cả thư mục, phát ngẫu nhiên"},
        {"name": "Tuyết rơi Paris", "key": "cdef-ghij-klmn-opqr-stuv", "videos": ["https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz012345/view"],
         "mode": "once", "duration": "", "startAt": (evening + timedelta(hours=1, minutes=30)).strftime(START_FORMAT), "order": "sequential",
         "note": "Link Google Drive, app tự tải"},
        {"name": "Cà phê sáng", "key": "", "videos": [r"D:\Video\Ca phe sang.mp4"], "mode": "repeat_duration", "duration": "01:30:00.000",
         "startAt": "", "order": "sequential", "note": "Bỏ trống giờ: tự bấm Bắt đầu"}]


GUIDE = (
    ("Tên live", "Có", "Tên để bạn nhận ra live trong app. Không trùng nhau.", "Lò sưởi đêm đông"),
    ("Khóa luồng", "Nên có", "Chép từ YouTube Studio. Để trống thì dán trong app; nhập lại file, live cùng tên vẫn giữ khóa đã dán.", "abcd-efgh-ijkl-mnop-qrst"),
    ("Video", "Có", "Đường dẫn file, đường dẫn thư mục (lấy mọi video trong đó) hoặc link Google Drive công khai. "
     "Nhiều video: xuống dòng trong ô bằng Alt+Enter, hoặc ngăn bằng dấu ;", "D:\\Video\\a.mp4; D:\\Video\\b.mp4"),
    ("Cách phát", "Có", "Chọn trong danh sách: Lặp đủ giờ, Liên tục 24/7 hoặc Phát một lượt.", "Lặp đủ giờ"),
    ("Thời lượng", "Khi Lặp đủ giờ", "Giờ:phút:giây. Hai cách phát kia không cần.", "03:00:00"),
    ("Ngày phát", "Không", "Ngày/tháng/năm. Có giờ mà bỏ trống ngày: lấy lần tới của giờ đó.", "25/12/2026"),
    ("Giờ phát", "Không", "Giờ trên máy chạy LiveSolis. Bỏ trống cả ngày và giờ: live được lưu, bạn tự bấm Bắt đầu.", "20:00"),
    ("Thứ tự phát", "Không", "Cho live có nhiều video. Bỏ trống là Lần lượt.", "Ngẫu nhiên"),
    ("Ghi chú", "Không", "Dành cho bạn, app không đọc.", ""),
    ("Kiểm tra", "Tự tính", "Cho biết dòng đã đủ thông tin chưa. Đừng sửa cột này.", "Đủ"))
STEPS = ("Điền mỗi live một dòng ở trang “Lịch phát” (tối đa 100). Xem trang “Ví dụ” nếu cần.",
         "Lưu file và đóng Excel.",
         "Trong LiveSolis: Lên lịch hàng loạt → Excel → Nhập từ file Excel…, hoặc kéo file thả vào bảng.",
         "File đúng hết thì vào bảng ngay, thay toàn bộ bảng cũ. Có dòng sai thì app chỉ rõ; sửa, lưu rồi bấm “Đọc lại file”.",
         "Kiểm tra lần cuối trong bảng và bấm Lên lịch. Nhập file chưa làm live nào phát. Muốn đổi gì, sửa file rồi nhập lại.")
TIPS = ("Khóa luồng trong file Excel là chữ thường, ai có file đều đọc được. Đừng gửi file cho người khác; an toàn nhất là để trống và dán "
        "khóa trong app, nơi khóa được mã hóa.",
        "Tên video không kèm đường dẫn được tìm ở thư mục chứa file Excel, rồi ở Kho video của app.",
        "Đường dẫn file phải là đường dẫn trên máy chạy LiveSolis (ví dụ VPS), không phải máy bạn soạn Excel.",
        "Có thể đổi thứ tự cột hoặc thêm cột riêng; app nhận cột theo tên tiêu đề.")


# ------------------------------------------------------------------ styles
class Styles:
    """Collects the formats that cells use; equal ones are shared."""
    def __init__(self) -> None:
        self.fonts, self.fills, self.borders, self.formats = [], [], [], []
        self.cells: list[str] = []
        self.differences: list[str] = []
        self._add(self.fonts, self._font())
        self.fills += ['<fill><patternFill patternType="none"/></fill>', '<fill><patternFill patternType="gray125"/></fill>']
        self._add(self.borders, "<border><left/><right/><top/><bottom/><diagonal/></border>")
        self.get()

    @staticmethod
    def _add(items: list[str], xml: str) -> int:
        if xml not in items:
            items.append(xml)
        return items.index(xml)

    @staticmethod
    def _font(size: int = 10, color: str = INK, bold: bool = False, italic: bool = False) -> str:
        return (f"<font>{'<b/>' if bold else ''}{'<i/>' if italic else ''}<sz val=\"{size}\"/><color rgb=\"FF{color}\"/>"
                f"<name val=\"{FONT}\"/><family val=\"2\"/></font>")

    def get(self, *, size: int = 10, color: str = INK, bold: bool = False, italic: bool = False, fill: str = "", line: str = "",
            form: str = "", align: str = "left", wrap: bool = False, indent: int = 0) -> int:
        font = self._add(self.fonts, self._font(size, color, bold, italic))
        shade = self._add(self.fills, f'<fill><patternFill patternType="solid"><fgColor rgb="FF{fill}"/><bgColor indexed="64"/></patternFill></fill>') if fill else 0
        edge = "".join(f'<{side} style="thin"><color rgb="FF{line}"/></{side}>' for side in ("left", "right", "top", "bottom"))
        border = self._add(self.borders, f"<border>{edge}<diagonal/></border>") if line else 0
        number = {"": 0, "@": 49}.get(form)
        if number is None:
            number = 164 + self._add(self.formats, form)
        return self._add(self.cells, (
            f'<xf numFmtId="{number}" fontId="{font}" fillId="{shade}" borderId="{border}" xfId="0" applyNumberFormat="1" applyFont="1" '
            f'applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="{align}" vertical="center"'
            f'{" wrapText=" + quoteattr("1") if wrap else ""}{f" indent={quoteattr(str(indent))}" if indent else ""}/></xf>'))

    def difference(self, *, color: str = "", fill: str = "", bold: bool = False) -> int:
        font = f"<font>{'<b/>' if bold else ''}<color rgb=\"FF{color}\"/></font>" if color else ""
        shade = f'<fill><patternFill patternType="solid"><fgColor rgb="FF{fill}"/><bgColor rgb="FF{fill}"/></patternFill></fill>' if fill else ""
        return self._add(self.differences, f"<dxf>{font}{shade}</dxf>")

    def xml(self) -> str:
        formats = "".join(f'<numFmt numFmtId="{164 + index}" formatCode={quoteattr(code)}/>' for index, code in enumerate(self.formats))
        groups = "".join(f'<{name} count="{len(items)}">{"".join(items)}</{name}>' for name, items in (
            ("fonts", self.fonts), ("fills", self.fills), ("borders", self.borders)))
        return (f'<styleSheet xmlns="{MAIN}">' + (f'<numFmts count="{len(self.formats)}">{formats}</numFmts>' if formats else "") + groups
                + '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                + f'<cellXfs count="{len(self.cells)}">{"".join(self.cells)}</cellXfs>'
                + '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
                + f'<dxfs count="{len(self.differences)}">{"".join(self.differences)}</dxfs></styleSheet>')


# ------------------------------------------------------------------ sheets
class Page:
    def __init__(self, book: "Book") -> None:
        self.book = book
        self.rows: dict[int, dict[str, str]] = {}
        self.heights: dict[int, float] = {}
        self.merged: list[str] = []

    def put(self, place: str, value: object = None, style: int = 0, *, formula: str = "") -> None:
        column, row = re.fullmatch(r"([A-Z]+)(\d+)", place).groups()
        where = f'<c r="{place}" s="{style}"'
        if formula:
            xml = f'{where} t="str"><f>{escape(formula)}</f><v>{escape(str(value or ""))}</v></c>' if isinstance(value, str) else (
                f"{where}><f>{escape(formula)}</f><v>{value or 0}</v></c>")
        elif value is None or value == "":
            xml = where + "/>"
        elif isinstance(value, (int, float)):
            xml = f"{where}><v>{value!r}</v></c>"
        else:
            xml = f'{where} t="s"><v>{self.book.text(str(value))}</v></c>'
        self.rows.setdefault(int(row), {})[column] = xml

    def merge(self, first: str, last: str, value: object, style: int) -> None:
        start, end = re.fullmatch(r"([A-Z])(\d+)", first).groups(), re.fullmatch(r"([A-Z])(\d+)", last).groups()
        for row in range(int(start[1]), int(end[1]) + 1):
            for letter in range(ord(start[0]), ord(end[0]) + 1):
                self.put(f"{chr(letter)}{row}", None, style)
        self.put(first, value, style)
        self.merged.append(f"{first}:{last}")

    def data(self) -> str:
        lines = []
        for number in sorted(set(self.rows) | set(self.heights)):
            height = f' ht="{self.heights[number]}" customHeight="1"' if number in self.heights else ""
            lines.append(f'<row r="{number}"{height}>{"".join(xml for _column, xml in sorted(self.rows.get(number, {}).items()))}</row>')
        merged = f'<mergeCells count="{len(self.merged)}">{"".join(f"<mergeCell ref={quoteattr(item)}/>" for item in self.merged)}</mergeCells>'
        return f"<sheetData>{''.join(lines)}</sheetData>" + (merged if self.merged else "")


def widths(sizes: Iterable[float]) -> str:
    return "<cols>" + "".join(f'<col min="{index}" max="{index}" width="{size}" customWidth="1"/>' for index, size in enumerate(sizes, start=1)) + "</cols>"


def check_formula(row: int) -> str:
    cells = {name: f"{name}{row}" for name in "BCDEFGHI"}
    return ('IF(COUNTA({B}:{I})=0,"",IF(TRIM({B})="","Thiếu tên live",IF(COUNTIF($B$%d:$B$%d,{B})>1,"Trùng tên live",'
            'IF(TRIM({D})="","Thiếu video",IF({E}="","Thiếu cách phát",IF(AND({E}="Lặp đủ giờ",{F}=""),"Thiếu thời lượng",'
            'IF(AND({G}<>"",{H}=""),"Thiếu giờ phát",IF({C}="","Đủ, nhập khóa trong app",IF({H}="","Đủ, bắt đầu thủ công","Đủ")))))))))'
            % (FIRST, LAST)).format(**cells)


def check_value(row: dict[str, Any], names: list[str]) -> str:
    """The same verdict, stored with the formula so viewers that do not calculate show it too."""
    if not row["name"]:
        return "Thiếu tên live"
    if names.count(row["name"].casefold()) > 1:
        return "Trùng tên live"
    if not row["videos"]:
        return "Thiếu video"
    if row["mode"] == "repeat_duration" and not parse_duration(row["duration"]):
        return "Thiếu thời lượng"
    if not row.get("key"):
        return "Đủ, nhập khóa trong app"
    return "Đủ" if row["startAt"] else "Đủ, bắt đầu thủ công"


class Book:
    def __init__(self, logo: bytes = b"") -> None:
        self.styles, self.logo = Styles(), logo
        self.texts: dict[str, int] = {}

    def text(self, value: str) -> int:
        return self.texts.setdefault(CONTROL.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))[:32_767], len(self.texts))

    def schedule_page(self, rows: list[dict[str, Any]], *, example: bool = False) -> str:
        style, page = self.styles.get, Page(self)
        last = FIRST + len(rows) - 1 if example else LAST
        for row, height in ((1, 34), (2, 20), (3, 24), (4, 18), (5, 32)):
            page.heights[row] = height
        page.put("A1", None, style(fill=NAVY))
        page.put("A2", None, style(fill=NAVY))
        page.merge("B1", "K1", "Ví dụ lịch phát" if example else "LiveSolis · Lịch phát livestream", style(size=18, color="FFFFFF", bold=True, fill=NAVY))
        page.merge("B2", "K2", "Trang này chỉ để xem, app không nhập. Hãy điền ở trang “Lịch phát”." if example
                   else "Mỗi dòng là một live. Điền xong: LiveSolis → Lên lịch hàng loạt → Excel → Nhập từ file Excel…",
                   style(color="C9D6EA", fill=NAVY))
        names = [row["name"].casefold() for row in rows]
        checks = [check_value(row, names) for row in rows]
        total = f"${CHECK}${FIRST}:${CHECK}${last}"
        badge = {"color": INK, "bold": True, "fill": SOFT}
        ready = sum(item.startswith("Đủ") for item in checks)
        page.put("A3", None, style(**badge))
        for place, caption, formula, value in (("B3", "Tổng số live", f'COUNTIF({total},"?*")', len(checks)),
                                               ("D3", "Đã đủ thông tin", f'COUNTIF({total},"Đủ*")', ready),
                                               ("F3", "Còn thiếu", f'COUNTIF({total},"?*")-COUNTIF({total},"Đủ*")', len(checks) - ready)):
            letter = place[0]
            page.put(place, value, style(**{**badge, "color": BLUE if letter != "F" else "B42318"}, form=f'"{caption}: "0'), formula=formula)
        for letter in "CEGHIJK":
            page.put(f"{letter}3", None, style(**badge))
        page.merge("F3", "H3", None, style(**{**badge, "color": "B42318"}, form='"Còn thiếu: "0'))
        page.put("F3", len(checks) - ready, style(**{**badge, "color": "B42318"}, form='"Còn thiếu: "0'),
                 formula=f'COUNTIF({total},"?*")-COUNTIF({total},"Đủ*")')
        page.merge("A4", "K4", "* bắt buộc   ·   ô vàng: còn thiếu   ·   ô xám: không cần điền   ·   nhiều video trong một ô: Alt+Enter để xuống dòng",
                   style(size=9, color=GREY, italic=True))
        for index, (title, _width) in enumerate(COLUMNS):
            page.put(f"{chr(65 + index)}5", title, style(color="FFFFFF", bold=True, fill=BLUE if title.endswith("*") or index in (2, 5, 6, 7) else "44546A",
                                                         line="FFFFFF", align="center", wrap=True))
        plain = {"line": LINE}
        formats = {"A": style(**plain, color=GREY, align="center", fill=SOFT), NAME: style(**plain, form="@", bold=True, wrap=True, indent=1),
                   KEY: style(**plain, form="@", indent=1), VIDEO: style(**plain, form="@", wrap=True, indent=1), MODE: style(**plain, indent=1),
                   LENGTH: style(**plain, form="[hh]:mm:ss", align="center"), DATE: style(**plain, form="dd/mm/yyyy", align="center"),
                   TIME: style(**plain, form="hh:mm", align="center"), ORDER: style(**plain, indent=1), NOTE: style(**plain, color=GREY, wrap=True, indent=1),
                   CHECK: style(**plain, fill=SOFT, bold=True, indent=1)}
        for number in range(FIRST, last + 1):
            row = rows[number - FIRST] if number - FIRST < len(rows) else None
            values: dict[str, object] = {"A": number - FIRST + 1}
            if row is not None:
                length, start = parse_duration(row["duration"]), row["startAt"]
                values.update({NAME: row["name"], KEY: row.get("key") or "", VIDEO: "\n".join(row["videos"]), MODE: MODE_NAMES[row["mode"]],
                               ORDER: ORDERS[row["order"]] if len(row["videos"]) > 1 or row["order"] == "shuffle" else "", NOTE: row.get("note", "")})
                if row["mode"] == "repeat_duration" and length:
                    hours, minutes, seconds = length.split(":")
                    values[LENGTH] = (int(hours) * 3600 + int(minutes) * 60 + float(seconds)) / 86_400
                if start:
                    moment = datetime.strptime(start, START_FORMAT) - EXCEL_EPOCH
                    values.update({DATE: moment.days, TIME: moment.seconds / 86_400})
            exact = style(**plain, form="hh:mm:ss", align="center") if row is not None and row["startAt"] and not row["startAt"].endswith(":00") else 0
            for letter, form in formats.items():
                page.put(f"{letter}{number}", values.get(letter), exact if exact and letter == TIME else form)
            # Rows grow with their text, so they carry no fixed height; this empty cell's large font keeps them roomy.
            page.put(f"L{number}", None, style(size=16))
            page.put(f"{CHECK}{number}", checks[number - FIRST] if row is not None else "", formats[CHECK],
                     formula=check_formula(number).replace(f"$B${LAST}", f"$B${last}"))
        extra = self._rules(last, colours_only=example)
        view = (f'<sheetViews><sheetView showGridLines="0" workbookViewId="0"{"" if example else " tabSelected=" + quoteattr("1")}>'
                f'<pane xSplit="2" ySplit="{FIRST - 1}" topLeftCell="C{FIRST}" activePane="bottomRight" state="frozen"/>'
                f'<selection pane="bottomRight" activeCell="C{FIRST}" sqref="C{FIRST}"/></sheetView></sheetViews>')
        return (f'<worksheet xmlns="{MAIN}" xmlns:r="{LINKS}"><sheetPr><tabColor rgb="FF{"8FA3BF" if example else BLUE}"/><pageSetUpPr fitToPage="1"/></sheetPr>'
                f'<dimension ref="A1:K{last}"/>{view}<sheetFormatPr defaultRowHeight="21" customHeight="1"/>{widths(width for _title, width in COLUMNS)}{page.data()}{extra}'
                '<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>'
                '<pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
                '<headerFooter><oddFooter>&amp;L&amp;8LiveSolis&amp;R&amp;8Trang &amp;P/&amp;N</oddFooter></headerFooter>'
                + ('<drawing r:id="rId1"/>' if self.logo else "") + "</worksheet>")

    def _rules(self, last: int, *, colours_only: bool = False) -> str:
        """Colours that follow what is typed, then what each cell accepts."""
        used = f"COUNTA($B{FIRST}:$I{FIRST})>0"
        missing = self.styles.difference(fill="FFF2CC")
        idle = self.styles.difference(fill="E9EDF3", color="9AA8B9")
        good, bad = self.styles.difference(color="1A7F4B"), self.styles.difference(color="B42318")
        rules = (
            (NAME, missing, f'AND({used},TRIM($B{FIRST})="")'), (VIDEO, missing, f'AND({used},TRIM($D{FIRST})="")'),
            (MODE, missing, f'AND({used},$E{FIRST}="")'), (LENGTH, missing, f'AND($E{FIRST}="Lặp đủ giờ",$F{FIRST}="")'),
            (LENGTH, idle, f'AND($E{FIRST}<>"",$E{FIRST}<>"Lặp đủ giờ")'), (TIME, missing, f'AND($G{FIRST}<>"",$H{FIRST}="")'),
            (CHECK, good, f'LEFT($K{FIRST},2)="Đủ"'), (CHECK, bad, f'AND($K{FIRST}<>"",LEFT($K{FIRST},2)<>"Đủ")'))
        colours = "".join(f'<conditionalFormatting sqref="{letter}{FIRST}:{letter}{last}"><cfRule type="expression" dxfId="{look}" priority="{index}">'
                          f"<formula>{escape(formula)}</formula></cfRule></conditionalFormatting>"
                          for index, (letter, look, formula) in enumerate(rules, start=1))
        if colours_only:
            return colours
        modes = '"' + ",".join(name for name, _value in MODES) + '"'
        orders = '"' + ",".join(ORDERS.values()) + '"'
        checks = (
            (NAME, 'type="textLength" operator="between"', ("1", "200"), "Tên live", "Tên để nhận ra live trong app, không trùng nhau.", "Tên live dài tối đa 200 ký tự."),
            (KEY, 'type="custom"', (f'AND(LEN(C{FIRST})<=256,ISERROR(FIND(" ",C{FIRST})))',), "Khóa luồng",
             "Chép từ YouTube Studio. Để trống được, dán sau trong app (an toàn hơn).", "Khóa luồng không có dấu cách và dài tối đa 256 ký tự."),
            (VIDEO, "", (), "Video", "File, thư mục hoặc link Google Drive. Nhiều video: Alt+Enter để xuống dòng.", ""),
            (MODE, 'type="list"', (modes,), "", "", "Hãy chọn một cách phát trong danh sách."),
            (LENGTH, 'type="decimal" operator="between"', ("0.00001", "416"), "Thời lượng", "Giờ:phút:giây, ví dụ 03:00:00. Chỉ cần khi Lặp đủ giờ.",
             "Hãy nhập theo giờ:phút:giây, ví dụ 03:00:00."),
            (DATE, 'type="date" operator="between"', ("43831", "109574"), "Ngày phát", "Ngày/tháng/năm, ví dụ 25/12/2026.", "Hãy nhập một ngày, ví dụ 25/12/2026."),
            (TIME, 'type="decimal" operator="between"', ("0", "0.99999"), "Giờ phát", "Ví dụ 20:00. Bỏ trống cả ngày và giờ: bạn tự bấm Bắt đầu.",
             "Hãy nhập giờ trong ngày, ví dụ 20:00."),
            (ORDER, 'type="list"', (orders,), "", "", "Hãy chọn Lần lượt hoặc Ngẫu nhiên."))
        items = "".join(
            f'<dataValidation {kind} allowBlank="1" showInputMessage="1" showErrorMessage="1" errorTitle="Chưa đúng" error={quoteattr(error)}'
            f'{f" promptTitle={quoteattr(title)} prompt={quoteattr(prompt)}" if prompt else ""} sqref="{letter}{FIRST}:{letter}{last}">'
            + "".join(f"<formula{number}>{escape(formula)}</formula{number}>" for number, formula in enumerate(formulas, start=1))
            + "</dataValidation>" for letter, kind, formulas, title, prompt, error in checks)
        return f'{colours}<dataValidations count="{len(checks)}">{items}</dataValidations>'

    def guide_page(self) -> str:
        style, page = self.styles.get, Page(self)
        title = style(size=18, color="FFFFFF", bold=True, fill=NAVY, indent=1)
        heading = style(size=12, color=BLUE, bold=True)
        page.merge("A1", "D1", "Hướng dẫn", title)
        page.heights[1] = 34
        row = 3
        page.put(f"A{row}", "Các bước", heading)
        for number, text in enumerate(STEPS, start=1):
            row += 1
            page.merge(f"A{row}", f"D{row}", f"{number}. {text}", style(wrap=True))
            page.heights[row] = 20
        row += 2
        page.put(f"A{row}", "Từng cột", heading)
        row += 1
        for letter, text in zip("ABCD", ("Cột", "Bắt buộc", "Cách điền", "Ví dụ")):
            page.put(f"{letter}{row}", text, style(color="FFFFFF", bold=True, fill=BLUE, line="FFFFFF", indent=1))
        page.heights[row] = 24
        for name, needed, how, sample in GUIDE:
            row += 1
            for letter, text, look in zip("ABCD", (name, needed, how, sample), ({"bold": True}, {}, {}, {"color": GREY})):
                page.put(f"{letter}{row}", text, style(line=LINE, wrap=True, form="@", indent=1, **look))
            page.heights[row] = 48 if len(how) > 150 else 34 if len(how) > 75 else 22
        row += 2
        page.put(f"A{row}", "Lưu ý", heading)
        for index, text in enumerate(TIPS):
            row += 1
            page.merge(f"A{row}", f"D{row}", text, style(wrap=True, fill="FFF8E6" if index == 0 else "", line="F0D9A0" if index == 0 else "", indent=1))
            page.heights[row] = 34 if len(text) > 120 else 20
        return (f'<worksheet xmlns="{MAIN}"><sheetPr><tabColor rgb="FF1A7F4B"/><pageSetUpPr fitToPage="1"/></sheetPr><dimension ref="A1:D{row}"/>'
                '<sheetViews><sheetView showGridLines="0" workbookViewId="0"/></sheetViews><sheetFormatPr defaultRowHeight="15"/>'
                f'{widths((18, 20, 78, 34))}{page.data()}<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>'
                '<pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="0"/></worksheet>')

    def save(self, rows: list[dict[str, Any]], now: datetime) -> bytes:
        sheets = ((SHEET_NAME, self.schedule_page(rows)), ("Ví dụ", self.schedule_page(example_rows(now), example=True)), ("Hướng dẫn", self.guide_page()))
        parts = {f"xl/worksheets/sheet{index}.xml": xml for index, (_name, xml) in enumerate(sheets, start=1)}
        kinds = [("xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")]
        kinds += [(name, "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml") for name in parts]
        tabs = "".join(f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>' for index, (name, _xml) in enumerate(sheets, start=1))
        titles = f"<definedName name=\"_xlnm.Print_Titles\" localSheetId=\"0\">'{SHEET_NAME}'!$5:$5</definedName>"
        parts["xl/workbook.xml"] = (f'<workbook xmlns="{MAIN}" xmlns:r="{LINKS}"><bookViews><workbookView xWindow="0" yWindow="0" windowWidth="28800" '
                                    f'windowHeight="15000" activeTab="0"/></bookViews><sheets>{tabs}</sheets><definedNames>{titles}</definedNames>'
                                    '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>')
        related = [(f"rId{index}", f"{LINKS}/worksheet", f"worksheets/sheet{index}.xml") for index in range(1, len(sheets) + 1)]
        related += [("rId8", f"{LINKS}/styles", "styles.xml"), ("rId9", f"{LINKS}/sharedStrings", "sharedStrings.xml")]
        parts["xl/_rels/workbook.xml.rels"] = _relations(related)
        parts["xl/styles.xml"] = self.styles.xml()
        kinds.append(("xl/styles.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"))
        strings = "".join(f'<si><t xml:space="preserve">{escape(text)}</t></si>' for text in self.texts)
        parts["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}" uniqueCount="{len(self.texts)}">{strings}</sst>'
        kinds.append(("xl/sharedStrings.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"))
        if self.logo:
            for index in (1, 2):
                parts[f"xl/worksheets/_rels/sheet{index}.xml.rels"] = _relations([("rId1", f"{LINKS}/drawing", f"../drawings/drawing{index}.xml")])
                parts[f"xl/drawings/_rels/drawing{index}.xml.rels"] = _relations([("rId1", f"{LINKS}/image", "../media/logo.png")])
                parts[f"xl/drawings/drawing{index}.xml"] = DRAWING
                kinds.append((f"xl/drawings/drawing{index}.xml", "application/vnd.openxmlformats-officedocument.drawing+xml"))
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        parts["docProps/core.xml"] = (
            f'<cp:coreProperties xmlns:cp="{PACKAGE}/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:title>Lịch phát livestream</dc:title>'
            f'<dc:creator>LiveSolis</dc:creator><dcterms:created xsi:type="dcterms:W3CDTF">{stamp}</dcterms:created></cp:coreProperties>')
        kinds.append(("docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"))
        parts["_rels/.rels"] = _relations([("rId1", f"{LINKS}/officeDocument", "xl/workbook.xml"),
                                           ("rId2", f"{PACKAGE}/relationships/metadata/core-properties", "docProps/core.xml")])
        types = "".join(f'<Override PartName="/{name}" ContentType="{kind}"/>' for name, kind in kinds)
        parts["[Content_Types].xml"] = (f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
                                        f'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>{types}</Types>')
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(parts, key=lambda name: (name != "[Content_Types].xml", name != "_rels/.rels", name)):
                archive.writestr(name, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + parts[name])
            if self.logo:
                archive.writestr("xl/media/logo.png", self.logo)
        return output.getvalue()


def _relations(items: Iterable[tuple[str, str, str]]) -> str:
    return (f'<Relationships xmlns="{PACKAGE}/relationships">'
            + "".join(f'<Relationship Id="{key}" Type="{kind}" Target="{target}"/>' for key, kind, target in items) + "</Relationships>")


DRAWING = ('<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
           '<xdr:oneCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>47625</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>152400</xdr:rowOff></xdr:from>'
           '<xdr:ext cx="381000" cy="381000"/><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="2" name="LiveSolis" descr="Logo LiveSolis"/><xdr:cNvPicPr><a:picLocks noChangeAspect="1"/>'
           f'</xdr:cNvPicPr></xdr:nvPicPr><xdr:blipFill><a:blip xmlns:r="{LINKS}" r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
           '<xdr:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="381000" cy="381000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic>'
           '<xdr:clientData/></xdr:oneCellAnchor></xdr:wsDr>')


def logo_png(icon: Path) -> bytes:
    """The 256-pixel picture stored as PNG inside the application icon; b'' when there is none."""
    try:
        data = icon.read_bytes()
        count = struct.unpack_from("<H", data, 4)[0]
        for index in range(count):
            size, offset = struct.unpack_from("<II", data, 6 + 16 * index + 8)
            if data[offset:offset + 8] == b"\x89PNG\r\n\x1a\n":
                return data[offset:offset + size]
    except (OSError, struct.error):
        pass
    return b""


def write_schedule(folder: Path, stem: str, rows: list[dict[str, Any]], icon: Path, now: datetime | None = None) -> Path:
    """Save a new workbook; a file of that name is never overwritten (someone may have filled it in)."""
    now = now or datetime.now()
    data = Book(logo_png(icon)).save(rows[:MAX_LIVES], now)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f".{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_bytes(data)
        for number in range(1, 1_000):
            path = folder / (f"{stem}.xlsx" if number == 1 else f"{stem} ({number}).xlsx")
            try:
                if os.name == "nt":
                    os.rename(temporary, path)  # refuses an existing file on Windows
                else:
                    os.link(temporary, path)
                return path
            except FileExistsError:
                continue
        raise OSError("Thư mục đã có quá nhiều file cùng tên")
    finally:
        temporary.unlink(missing_ok=True)
