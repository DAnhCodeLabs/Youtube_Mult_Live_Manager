"""Reading Excel files (.xlsx, .xlsm) and CSV with the standard library only. No Qt, no engine access.

Every file comes from outside, so sizes are bounded, document type definitions (entity tricks) are refused
and formulas are never evaluated: a cell gives the value Excel stored with it.
"""
from __future__ import annotations

import csv
import io
import lzma
import posixpath
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PART_BYTES = 60 * 1024 * 1024
MAX_ROWS = 5_000
MAX_COLUMNS = 64
MAX_CELL_TEXT = 32_767
EPOCH_1904_DAYS = 1_462
BUILTIN_DATES = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
REFERENCE = re.compile(r"\$?([A-Z]{1,3})\$?(\d{1,7})")
ESCAPED = re.compile(r"_x([0-9A-Fa-f]{4})_")
# What the standard library raises on damaged packages and nonsense numbers in them.
DAMAGE = (zipfile.BadZipFile, zlib.error, lzma.LZMAError, struct.error, ElementTree.ParseError, ValueError, LookupError, ArithmeticError,
          NotImplementedError, RuntimeError, EOFError, OSError)
HYPERLINK = re.compile(r'^\s*HYPERLINK\(\s*"((?:[^"]|"")+)"', re.IGNORECASE)


class WorkbookError(ValueError):
    """The file cannot be read; the message is for the operator."""


@dataclass
class Cell:
    """kind: text, number, date (Excel serial days, whatever the format shows), bool or error."""
    value: object
    kind: str = "text"
    link: str = ""


@dataclass
class Sheet:
    name: str
    rows: dict[int, dict[int, Cell]] = field(default_factory=dict)  # 1-based row -> 0-based column
    hidden: bool = False
    epoch: int = 0  # days to add to a calendar date (files that count from 1904); never to a length of time
    truncated: bool = False


def read(path: Path) -> list[Sheet]:
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise WorkbookError(f"File quá lớn ({size // 1024 // 1024} MB). Tối đa {MAX_FILE_BYTES // 1024 // 1024} MB.")
        data = path.read_bytes()
    except PermissionError as exc:
        raise WorkbookError("Không mở được file vì chương trình khác đang giữ. Hãy lưu và đóng file rồi thử lại.") from exc
    except OSError as exc:
        raise WorkbookError(f"Không đọc được file: {exc.strerror or exc}.") from exc
    if not data:
        raise WorkbookError("File rỗng.")
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise WorkbookError("File có mật khẩu hoặc là định dạng cũ .xls. Trong Excel, bỏ mật khẩu rồi chọn "
                            "Lưu thành (Save As) → Excel Workbook (.xlsx).")
    if data.startswith(b"PK"):
        return _read_package(data)
    if path.suffix.lower() in {".csv", ".tsv", ".txt"}:
        return [_read_csv(data, path.stem)]
    raise WorkbookError("Đây không phải file Excel. Hãy dùng file .xlsx hoặc .csv.")


# ------------------------------------------------------------------ CSV
def _read_csv(data: bytes, name: str) -> Sheet:
    for encoding in (("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1258")):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise WorkbookError("Không đọc được chữ trong file CSV. Hãy lưu lại dạng .xlsx.")
    if "\x00" in text:
        raise WorkbookError("Đây không phải file CSV.")
    head = text[:4_000]
    delimiter = max("\t;,", key=head.count)
    sheet = Sheet(name)
    try:
        for number, line in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter), start=1):
            if number > MAX_ROWS:
                sheet.truncated = True
                break
            cells = {column: Cell(value.strip()[:MAX_CELL_TEXT]) for column, value in enumerate(line[:MAX_COLUMNS]) if value.strip()}
            if cells:
                sheet.rows[number] = cells
    except csv.Error as exc:
        raise WorkbookError("File CSV bị hỏng. Hãy lưu lại dạng .xlsx.") from exc
    return sheet


# ------------------------------------------------------------------ XLSX
def _tag(element: ElementTree.Element) -> str:
    return element.tag.rpartition("}")[2]  # transitional and strict files differ only in the namespace


def _attribute(element: ElementTree.Element, name: str) -> str:
    return next((value for key, value in element.attrib.items() if key.rpartition("}")[2] == name), "")


class _Package:
    def __init__(self, data: bytes) -> None:
        try:
            self.archive = zipfile.ZipFile(io.BytesIO(data))
        except DAMAGE as exc:
            raise WorkbookError("File Excel bị hỏng hoặc chưa tải xong.") from exc
        self.names = {name.lower().lstrip("/"): name for name in self.archive.namelist()}
        self.left = 2 * MAX_PART_BYTES

    def part(self, name: str) -> bytes | None:
        actual = self.names.get(name.lower().lstrip("/"))
        if actual is None:
            return None
        limit = min(MAX_PART_BYTES, self.left)
        try:
            with self.archive.open(actual) as stream:
                data = stream.read(limit + 1)
        except DAMAGE as exc:
            raise WorkbookError("File Excel bị hỏng hoặc được nén theo cách không hỗ trợ.") from exc
        if len(data) > limit:
            raise WorkbookError("File Excel chứa quá nhiều dữ liệu.")
        self.left -= len(data)
        return data

    def xml(self, name: str):
        """(event, element) pairs as each element ends; None when the part does not exist."""
        data = self.part(name)
        if data is None:
            return None
        if b"\x00" in data[:200] or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise WorkbookError("File Excel có cấu trúc không an toàn nên không được mở.")
        return ElementTree.iterparse(io.BytesIO(data), events=("start", "end"))

    def tree(self, name: str) -> ElementTree.Element | None:
        events = self.xml(name)
        if events is None:
            return None
        root = None
        for _event, element in events:
            root = element if root is None else root
        return root

    def relations(self, name: str) -> dict[str, tuple[str, str]]:
        """Relation id -> (kind, target part or address) of a part."""
        folder, _, base = name.rpartition("/")
        root = self.tree(f"{folder}/_rels/{base}.rels" if folder else f"_rels/{base}.rels")
        found = {}
        for item in root if root is not None else ():
            target = item.get("Target", "")
            if item.get("TargetMode") != "External":
                target = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
            found[item.get("Id", "")] = (item.get("Type", "").rpartition("/")[2], target)
        return found


def _read_package(data: bytes) -> list[Sheet]:
    try:
        return _read_workbook(_Package(data))
    except WorkbookError:
        raise
    except DAMAGE as exc:
        raise WorkbookError("File Excel bị hỏng. Hãy mở bằng Excel rồi lưu lại.") from exc


def _read_workbook(package: _Package) -> list[Sheet]:
    main = next((target for kind, target in package.relations("").values() if kind == "officeDocument"), "xl/workbook.xml")
    if main.endswith(".bin"):
        raise WorkbookError("Định dạng .xlsb chưa hỗ trợ. Hãy lưu lại dạng Excel Workbook (.xlsx).")
    book = package.tree(main)
    if book is None or _tag(book) != "workbook":
        raise WorkbookError("Đây không phải file Excel. Hãy dùng file .xlsx hoặc .csv.")
    relations = package.relations(main)
    parts = {kind: target for kind, target in relations.values()}
    texts = _shared_strings(package, parts.get("sharedStrings", ""))
    dates = _date_styles(package, parts.get("styles", ""))
    shift = EPOCH_1904_DAYS if any(_tag(item) == "workbookPr" and item.get("date1904") in {"1", "true"} for item in book.iter()) else 0
    sheets = []
    for item in book.iter():
        if _tag(item) != "sheet":
            continue
        kind, target = relations.get(_attribute(item, "id"), ("", ""))
        if kind == "worksheet":
            sheet = Sheet(item.get("name", ""), hidden=item.get("state", "visible") != "visible", epoch=shift)
            _read_sheet(package, target, sheet, texts, dates)
            sheets.append(sheet)
    if not sheets:
        raise WorkbookError("File Excel không có trang tính nào.")
    return sheets


def _plain(text: str) -> str:
    return ESCAPED.sub(lambda match: chr(int(match[1], 16)), text)[:MAX_CELL_TEXT]


def _rich_text(element: ElementTree.Element) -> str:
    """The text of a string item without its phonetic hints."""
    parts = []
    for child in element:
        if _tag(child) == "t":
            parts.append(child.text or "")
        elif _tag(child) == "r":
            parts += [part.text or "" for part in child if _tag(part) == "t"]
    return _plain("".join(parts))


def _shared_strings(package: _Package, name: str) -> list[str]:
    found: list[str] = []
    for event, element in (package.xml(name) if name else None) or ():
        if event == "end" and _tag(element) == "si":
            found.append(_rich_text(element))
            element.clear()
    return found


def is_date_format(code: str) -> bool:
    code = re.sub(r'"[^"]*"|\\.|_.|\*.', "", code.split(";")[0]).lower()
    if re.search(r"\[(h+|m+|s+)\]", code):
        return True
    code = re.sub(r"\[[^\]]*\]", "", code)
    return "general" not in code and bool(re.search(r"[dmyhs]", code))


def _date_styles(package: _Package, name: str) -> list[bool]:
    root = package.tree(name) if name else None
    custom: dict[int, bool] = {}
    styles: list[bool] = []
    for group in root if root is not None else ():
        if _tag(group) == "numFmts":
            custom.update({int(item.get("numFmtId", "0")): is_date_format(item.get("formatCode", "")) for item in group})
    for group in root if root is not None else ():
        if _tag(group) == "cellXfs":
            for item in group:
                number = int(item.get("numFmtId", "0"))
                styles.append(custom.get(number, number in BUILTIN_DATES))
    return styles


def _position(reference: str) -> tuple[int, int] | None:
    match = REFERENCE.fullmatch(reference)
    if match is None:
        return None
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - 64
    return int(match[2]), column - 1


def _read_sheet(package: _Package, name: str, sheet: Sheet, texts: list[str], dates: list[bool]) -> None:
    events = package.xml(name)
    if events is None:
        raise WorkbookError(f"Trang “{sheet.name}” trong file Excel bị hỏng.")
    relations = None
    row_number = column = 0
    for event, element in events:
        tag = _tag(element)
        if event == "start":
            if tag == "row":
                row_number = int(element.get("r") or row_number + 1)
                column = -1
            continue
        if tag == "c" and not sheet.truncated:
            place = _position(element.get("r", ""))
            column = place[1] if place else column + 1
            if row_number > MAX_ROWS:
                sheet.truncated = True
            elif column < MAX_COLUMNS:
                cell = _cell(element, texts, dates)
                if cell is not None:
                    sheet.rows.setdefault(row_number, {})[column] = cell
            element.clear()
        elif tag == "row":
            element.clear()
        elif tag == "hyperlink":
            place = _position(element.get("ref", "").split(":")[0])
            if place and _attribute(element, "id"):
                relations = package.relations(name) if relations is None else relations
                cell = sheet.rows.get(place[0], {}).get(place[1])
                if cell is not None:
                    cell.link = relations.get(_attribute(element, "id"), ("", ""))[1]


def _cell(element: ElementTree.Element, texts: list[str], dates: list[bool]) -> Cell | None:
    value = formula = None
    text = ""
    for child in element:
        tag = _tag(child)
        if tag == "v":
            value = child.text or ""
        elif tag == "is":
            text = _rich_text(child)
        elif tag == "f":
            formula = child.text or ""
    kind = element.get("t", "n")
    match = HYPERLINK.match(formula) if formula else None
    link = match[1].replace('""', '"') if match else ""
    if kind == "s":
        text = texts[int(value)] if value else ""
    elif kind == "str":
        text = _plain(value or "")
    elif kind == "b":
        return Cell(value == "1", "bool")
    elif kind == "e":
        return Cell(value or "#LỖI", "error")
    elif kind == "d" and value:
        return Cell(value, "text", link)
    elif kind == "n" and value:
        try:
            number = float(value)
        except ValueError:
            return Cell(value, "text", link)
        if number != number or abs(number) > 1e15:
            return Cell(value, "text", link)
        style = int(element.get("s") or 0)
        if style < len(dates) and dates[style]:
            return Cell(number, "date", link)
        return Cell(number, "number", link)
    return Cell(text.strip(), "text", link) if text.strip() else None
