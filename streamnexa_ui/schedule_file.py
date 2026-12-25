"""Schedules in Excel: understanding a filled-in file and planning what it does to the batch table. No Qt.

Columns are found by their titles, in any order; what a cell means follows `sheet.py`, the rules of the table
itself. Nothing is changed here: `build_plan` returns every line with its result and its problems, for the preview.
"""
from __future__ import annotations

import copy
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from .sheet import (START_FORMAT, VIDEO_SUFFIXES, is_link, looks_like_video, parse_duration, parse_mode, parse_start,
                    parse_videos)
from .workbook import Cell, Sheet, WorkbookError

MAX_LIVES = 100
MAX_VIDEOS = 200
HEADER_SEARCH = 25
SHEET_NAME = "Lịch phát"
IGNORED_SHEETS = {"vidu", "huongdan", "example", "guide"}
MANUAL = {"thucong", "tubam", "manual"}
TITLES = {
    "name": {"tenlive", "tenlivestream", "ten", "tieude", "live", "livestream", "title", "name"},
    "key": {"khoaluong", "khoa", "khoaluongyoutube", "streamkey", "key"},
    "videos": {"video", "videos", "linkvideo", "videolink", "link", "linkdrive", "file", "duongdanvideo", "linkhoacfile"},
    "order": {"thutuphat", "thutu", "order"},
    "mode": {"cachphat", "chedo", "chedophat", "kieuphat", "mode"},
    "duration": {"thoiluong", "thoiluonglive", "thoiluongphat", "duration"},
    "date": {"ngayphat", "ngay", "ngaybatdau", "date"},
    "time": {"giophat", "gio", "giobatdau", "time"},
    "start": {"batdau", "thoigianbatdau", "ngaygiophat", "ngaygio", "ngaygiobatdau", "start"},
    "": {"stt", "so", "tt", "no", "kiemtra", "ghichu", "note", "notes"},
}
FIELD_NAMES = {"name": "Tên live", "key": "Khóa luồng", "videos": "Video", "order": "Thứ tự phát", "mode": "Cách phát",
               "duration": "Thời lượng", "date": "Ngày phát", "time": "Giờ phát", "start": "Bắt đầu"}
WORDY_DURATION = re.compile(r"(?:(\d{1,4})(?:h|gio|tieng))?(?:(\d{1,4})(?:phut|ph|min|p|m))?(?:(\d{1,4})(?:giay|s))?")
SHORT_DURATION = re.compile(r"(\d{1,4})(?:h|gio|tieng)(\d{1,2})")  # 1h30
DATE_TEXT = re.compile(r"(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{4}|\d{2}))?|(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ]00:00(?::00)?(?:\.0+)?)?")
TIME_TEXT = re.compile(r"(\d{1,2})(?:[:hg](\d{2})?)?(?::(\d{2}))?(am|pm|sa|ch)?")
EXCEL_EPOCH = datetime(1899, 12, 30)


def fold(text: object) -> str:
    """'Tên live *' -> 'tenlive': titles and words compare without accents, spaces, signs or a note in brackets."""
    plain = unicodedata.normalize("NFD", re.sub(r"\([^)]*\)", "", str(text or "")).replace("đ", "d").replace("Đ", "D"))
    return re.sub(r"[^a-z0-9]+", "", "".join(item for item in plain if not unicodedata.combining(item)).lower())


def natural(text: str) -> list[object]:
    return [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", text.casefold()) if part]


@dataclass
class Line:
    """One live as written in the file."""
    number: int                                              # row number shown by Excel
    values: dict[str, Any] = field(default_factory=dict)     # only what the file gives
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Schedule:
    sheet: str
    lines: list[Line]
    columns: dict[str, list[int]]
    unknown: list[str]                                       # titles that were not understood
    truncated: bool = False


@dataclass
class PlannedLine:
    number: int
    row: dict[str, Any]          # what the table would hold
    errors: list[str]
    warnings: list[str]
    kept_key: bool               # no key in the file: the one stored under this name goes on


@dataclass
class Plan:
    lines: list[PlannedLine]
    rows: list[dict[str, Any]]   # the whole table after the import

    @property
    def good(self) -> list[PlannedLine]:
        return [line for line in self.lines if not line.errors]

    @property
    def clean(self) -> bool:
        return bool(self.lines) and len(self.good) == len(self.lines)


# ------------------------------------------------------------------ finding the table in the file
def find_columns(cells: dict[int, Cell]) -> tuple[dict[str, list[int]], list[str]]:
    columns: dict[str, list[int]] = {}
    unknown = []
    for column, cell in sorted(cells.items()):
        title = fold(cell.value) if cell.kind == "text" else ""
        name = next((name for name, titles in TITLES.items() if title in titles), None)
        if name is None and re.fullmatch(r"(video|link|file)\d+", title):
            name = "videos"
        if name is None:
            if title:
                unknown.append(str(cell.value).strip())
        elif name and (name == "videos" or name not in columns):
            columns.setdefault(name, []).append(column)
    return columns, unknown


def find_header(sheet: Sheet) -> tuple[int, dict[str, list[int]], list[str]] | None:
    for number in sorted(sheet.rows)[:HEADER_SEARCH]:
        columns, unknown = find_columns(sheet.rows[number])
        if "name" in columns and len(columns) >= 2:
            return number, columns, unknown
    return None


def candidates(sheets: list[Sheet]) -> list[Sheet]:
    """Sheets that hold a schedule, the likely one first; the template's example and guide never count."""
    found = [sheet for sheet in sheets if not sheet.hidden and fold(sheet.name) not in IGNORED_SHEETS and find_header(sheet)]
    if not found:
        raise WorkbookError("Không tìm thấy bảng lịch trong file. Cần một dòng tiêu đề có “Tên live” và ít nhất một cột khác "
                            "như “Video” hoặc “Giờ phát”. Hãy dùng file mẫu của LiveSolis.")
    return sorted(found, key=lambda sheet: fold(sheet.name) != fold(SHEET_NAME))


# ------------------------------------------------------------------ what one cell means
def _text(cell: Cell | None) -> str:
    if cell is None:
        return ""
    if cell.kind == "bool":
        return "TRUE" if cell.value else "FALSE"
    if cell.kind in ("number", "date") and float(cell.value).is_integer():
        return str(int(cell.value))
    return str(cell.value).strip()


def read_duration(cell: Cell) -> str | None:
    """Excel lengths of time, 'HH:MM[:SS]', '1h30', '45 phút'. A bare number is refused: hours or minutes?"""
    if cell.kind == "date":
        milliseconds = round(float(cell.value) * 86_400_000)
        if abs(milliseconds - round(milliseconds, -3)) <= 1:
            milliseconds = round(milliseconds, -3)
        if not 0 < milliseconds <= 9_999 * 3_600_000:
            return None
        seconds, fraction = divmod(milliseconds, 1_000)
        return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}.{fraction:03d}"
    text = _text(cell)
    if cell.kind != "text":
        return None
    if re.fullmatch(r"\d{1,4}:[0-5]?\d", text):
        text += ":00"
    value = parse_duration(text)
    if value:
        return value
    words = fold(text)
    match = SHORT_DURATION.fullmatch(words) or WORDY_DURATION.fullmatch(words)
    if match is None or text.startswith("-"):
        return None
    hours, minutes, seconds = (int(part or 0) for part in (*match.groups(), 0)[:3])
    total = hours * 3600 + minutes * 60 + seconds
    return f"{total // 3600:02d}:{total // 60 % 60:02d}:{total % 60:02d}.000" if total else None


def _read_date(cell: Cell, epoch: int, now: datetime) -> datetime | None:
    if cell.kind in ("date", "number"):
        days = int(float(cell.value))
        return EXCEL_EPOCH + timedelta(days=days + epoch) if 36_526 <= days + epoch < 109_575 else None  # years 2000-2199
    words = fold(cell.value)
    if words in {"homnay", "today"}:
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if words in {"mai", "ngaymai", "tomorrow"}:
        return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    match = DATE_TEXT.fullmatch(_text(cell))
    if match is None:
        return None
    day, month, year, full, other_month, other_day = match.groups()
    try:
        if full:
            return datetime(int(full), int(other_month), int(other_day))
        value = parse_start(f"{day}/{month}" + (f"/{year}" if year else "") + " 00:00", now)
        return datetime.strptime(value, START_FORMAT) if value else None
    except ValueError:
        return None


def _read_time(cell: Cell) -> timedelta | None:
    if cell.kind in ("date", "number"):
        part = float(cell.value) % 1
        if cell.kind == "number" and float(cell.value) >= 1:
            return None
        return timedelta(seconds=round(part * 86_400) % 86_400)
    match = TIME_TEXT.fullmatch(re.sub(r"\s+", "", str(cell.value)).lower().replace("giờ", "h").replace("phút", ""))
    if match is None or match[0].isdigit():
        return None
    hour, minute, second = int(match[1]), int(match[2] or 0), int(match[3] or 0)
    if match[4]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match[4] in ("pm", "ch") else 0)
    return timedelta(hours=hour, minutes=minute, seconds=second) if hour < 24 and minute < 60 and second < 60 else None


def read_start(date: Cell | None, time: Cell | None, both: Cell | None, epoch: int, now: datetime) -> tuple[str, str]:
    """(stored start, problem). Both empty: the live is started by hand."""
    if both is not None and date is None and time is None:
        if fold(both.value) in MANUAL:
            return "", ""
        if both.kind == "date" and float(both.value) >= 1:
            whole = EXCEL_EPOCH + timedelta(days=epoch) + timedelta(seconds=round(float(both.value) * 86_400))
            return (whole.strftime(START_FORMAT), "") if float(both.value) % 1 else ("", f"Bắt đầu {whole:%d/%m/%Y} thiếu giờ phát")
        if both.kind == "date":
            time = both
        else:
            text = _text(both)
            iso = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)[T ](.+)", text)
            value = parse_start(f"{iso[3]}/{iso[2]}/{iso[1]} {iso[4]}" if iso else text, now)
            return (value, "") if value else ("", f"Bắt đầu “{text}” chưa đúng; ví dụ 25/12/2026 20:00")
    if any(cell is not None and fold(cell.value) in MANUAL for cell in (date, time)):
        return "", ""
    # One cell holding both, put under either title.
    for cell in (date, time):
        if cell is not None and (other := time if cell is date else date) is None:
            if cell.kind == "date" and float(cell.value) >= 1 and float(cell.value) % 1:
                return read_start(None, None, cell, epoch, now)
            if cell.kind == "text" and parse_start(_text(cell), now) and "/" in _text(cell):
                return parse_start(_text(cell), now) or "", ""
    if time is None:
        return "", "" if date is None else "Có ngày nhưng thiếu giờ phát"
    moment = _read_time(time)
    if moment is None:
        return "", f"Giờ phát “{_text(time)}” chưa đúng; ví dụ 20:00"
    if date is None:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) + moment
        return (start if start > now else start + timedelta(days=1)).strftime(START_FORMAT), ""
    day = _read_date(date, epoch, now)
    if day is None:
        return "", f"Ngày phát “{_text(date)}” chưa đúng; ví dụ 25/12/2026"
    return (day + moment).strftime(START_FORMAT), ""


def read_videos(cells: Iterable[Cell], folders: Iterable[Path]) -> tuple[list[str], list[str], list[str]]:
    """(videos, problems, notes). A folder means all its videos; a bare name is looked up in `folders`."""
    folders = list(folders)
    videos: list[str] = []
    problems: list[str] = []
    notes: list[str] = []
    for cell in cells:
        parts = parse_videos(_text(cell))
        if cell.link and is_link(cell.link) and not any(looks_like_video(part) for part in parts):
            parts = [cell.link]  # a title with a link behind it
        for part in parts:
            if is_link(part):
                videos.append(part)
                continue
            path = Path(part)
            places = [path] if path.is_absolute() else [folder / part for folder in folders]
            if not path.suffix:
                places += [place.with_name(place.name + suffix) for place in places for suffix in VIDEO_SUFFIXES]
            found = next((place for place in places if _exists(place)), None)
            if found is not None and found.is_dir():
                inside = sorted((item for item in found.iterdir() if item.suffix.lower() in VIDEO_SUFFIXES and item.is_file()),
                                key=lambda item: natural(item.name))
                if inside:
                    videos += [str(item) for item in inside]
                    notes.append(f"Lấy {len(inside)} video trong thư mục {found.name or found}")
                else:
                    problems.append(f"Thư mục “{part}” không có video nào")
            elif found is not None and found.suffix.lower() in VIDEO_SUFFIXES:
                videos.append(str(found))
            elif path.suffix.lower() in VIDEO_SUFFIXES:
                videos.append(str(path if path.is_absolute() or not folders else folders[-1] / part))
                notes.append(f"Chưa thấy file “{path.name}” trên máy này")
            elif path.is_absolute() and not path.suffix:
                problems.append(f"Video: không thấy thư mục “{part[:80]}” trên máy này")
            else:
                problems.append(f"Video “{part[:60]}” không phải link, đường dẫn file hoặc thư mục có thật")
    return videos, problems, notes


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except (OSError, ValueError):
        return False


# ------------------------------------------------------------------ the whole sheet
def understand(sheet: Sheet, folders: Iterable[Path], now: datetime | None = None) -> Schedule:
    header = find_header(sheet)
    if header is None:
        raise WorkbookError(f"Trang “{sheet.name}” không có dòng tiêu đề của lịch.")
    top, columns, unknown = header
    now, folders = now or datetime.now(), list(folders)
    lines = []
    for number in sorted(number for number in sheet.rows if number > top):
        cells = {name: [sheet.rows[number][place] for place in places if place in sheet.rows[number]] for name, places in columns.items()}
        if any(name in cells and cells[name] for name in cells):
            lines.append(_understand_line(number, cells, columns, folders, sheet.epoch, now))
    return Schedule(sheet.name, lines, columns, unknown, sheet.truncated)


def _understand_line(number: int, cells: dict[str, list[Cell]], columns: dict[str, list[int]], folders: list[Path], epoch: int,
                     now: datetime) -> Line:
    line = Line(number)
    values, problems = line.values, line.problems
    for name, found in cells.items():
        for cell in list(found):
            if cell.kind == "error":
                problems.append(f"{FIELD_NAMES[name]}: ô bị lỗi công thức {cell.value}")
                found.remove(cell)
    first = {name: found[0] for name, found in cells.items() if found}
    if "name" in first:
        values["name"] = " ".join(_text(first["name"]).split())[:200]
    if "key" in first and not _text(first["key"]).startswith("••"):
        key = _text(first["key"])
        if re.search(r"\s", key) or len(key) > 256 or first["key"].kind in ("date", "bool"):
            problems.append("Khóa luồng không hợp lệ; hãy chép lại từ YouTube Studio")
        else:
            values["key"] = key
    if cells.get("videos"):
        videos, wrong, notes = read_videos(cells["videos"], folders)
        problems += wrong
        line.notes += notes
        if len(videos) > MAX_VIDEOS:
            problems.append(f"Có {len(videos)} video; mỗi live tối đa {MAX_VIDEOS}")
        elif videos:
            values["videos"] = videos
    if "order" in first:
        words = fold(first["order"].value)
        order = "shuffle" if words in {"ngaunhien", "tronngaunhien", "shuffle", "random"} else (
            "sequential" if words in {"lanluot", "theothutu", "tuantu", "sequential"} else "")
        if order:
            values["order"] = order
        else:
            problems.append(f"Thứ tự phát “{_text(first['order'])}” chưa đúng; chọn Lần lượt hoặc Ngẫu nhiên")
    if "mode" in first:
        mode = parse_mode(_text(first["mode"]))
        if mode:
            values["mode"] = mode
        else:
            problems.append(f"Cách phát “{_text(first['mode'])}” chưa đúng; chọn trong danh sách của file mẫu")
    if "duration" in first and values.get("mode", "repeat_duration") == "repeat_duration":
        duration = read_duration(first["duration"])
        if duration:
            values["duration"] = duration
        else:
            bare = first["duration"].kind == "number" or _text(first["duration"]).isdigit()
            problems.append(f"Thời lượng “{_text(first['duration'])}” chưa rõ là giờ hay phút; hãy ghi 03:00:00" if bare
                            else f"Thời lượng “{_text(first['duration'])}” chưa đúng; ví dụ 03:00:00")
    if {"date", "time", "start"} & set(columns) and not any(text.startswith(("Ngày", "Giờ", "Bắt đầu")) for text in problems):
        start, wrong = read_start(first.get("date"), first.get("time"), first.get("start"), epoch, now)
        if wrong:
            problems.append(wrong)
        else:
            values["startAt"] = start
    return line


# ------------------------------------------------------------------ the table it makes
def build_plan(schedule: Schedule, current: list[dict[str, Any]], new_row: Callable[..., dict[str, Any]], now: datetime | None = None) -> Plan:
    """The file is the whole table: whatever was there before does not matter and nothing is merged.

    One exception: a live without a key in the file keeps the key already stored under the same name, since
    keys are best left out of Excel files and would otherwise have to be pasted again after every correction.
    """
    now = now or datetime.now()
    stored: dict[str, list[dict[str, Any]]] = {}
    for row in current:
        if row["name"] and (row["key"] or row["keyFrom"] or (row["keySaved"] and not row["keyCleared"])):
            stored.setdefault(row["name"].casefold(), []).append(row)
    table: list[dict[str, Any]] = []
    planned: list[PlannedLine] = []
    seen: dict[str, int] = {}
    for line in schedule.lines:
        values = line.values
        name = values.get("name", "")
        errors, warnings = list(line.problems), list(line.notes)
        row = new_row(duration="")
        row.update({item: value for item, value in copy.deepcopy(values).items() if value or item == "startAt"})
        matches = stored.get(name.casefold())
        kept = bool(matches) and not row["key"]
        if kept:
            row.update({item: matches[0][item] for item in ("uid", "key", "keySaved", "keyHint", "keyFrom", "keyCleared")})
            matches.pop(0)
        if not name:
            errors.insert(0, "Thiếu tên live")
        elif name.casefold() in seen:
            warnings.append(f"Trùng tên với dòng {seen[name.casefold()]}")
        seen.setdefault(name.casefold(), line.number)
        if "mode" not in values and "duration" not in values and not any(text.startswith(("Cách phát", "Thời lượng")) for text in errors):
            errors.append("Thiếu cách phát")
        elif row["mode"] == "repeat_duration" and not row["duration"] and not any(text.startswith("Thời lượng") for text in errors):
            errors.append("Thiếu thời lượng")
        if not row["videos"] and not any(text.startswith(("Video", "Thư mục")) for text in errors):
            warnings.append("Chưa có video; chọn sau trong bảng")
        if not row["key"] and not kept:
            warnings.append("Chưa có khóa luồng; dán sau trong bảng")
        if row["startAt"] and datetime.strptime(row["startAt"], START_FORMAT) <= now:
            warnings.append("Giờ phát đã qua")
        if not row["duration"] and not errors:
            row["duration"] = "01:00:00.000"  # not used by the other ways of playing
        if not errors and len(table) >= MAX_LIVES:
            errors.append(f"Bảng tối đa {MAX_LIVES} live")
        if not errors:
            table.append(row)
        planned.append(PlannedLine(line.number, row, errors, warnings, kept))
    return Plan(planned, table)
