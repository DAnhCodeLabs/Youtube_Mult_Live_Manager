"""Text rules of the batch table: what people type or paste into a cell. No Qt, no engine access."""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta

MODES = (("Lặp đủ giờ", "repeat_duration"), ("Liên tục 24/7", "repeat_forever"), ("Phát một lượt", "once"))
MODE_NAMES = {value: name for name, value in MODES}
START_FORMAT = "%d-%m-%Y %H:%M:%S"
DURATION_TEXT = re.compile(r"(\d{1,4}):([0-5]?\d):([0-5]?\d)(?:[.,](\d{1,3}))?")
START_TEXT = re.compile(r"(?:(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{4}|\d{2}))?[ ,]+)?(\d{1,2})[:hH](\d{2})(?::(\d{2}))?")
VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v", ".mkv", ".ts")


def parse_duration(text: str) -> str | None:
    """'3:0:5' -> '03:00:05.000', the format of the single-live form; None when it is not a duration."""
    match = DURATION_TEXT.fullmatch(str(text or "").strip())
    if match is None or not any(int(part or 0) for part in match.groups()):
        return None
    hours, minutes, seconds, fraction = match.groups()
    return f"{int(hours):02d}:{int(minutes):02d}:{int(seconds):02d}.{(fraction or '0').ljust(3, '0')}"


def show_duration(value: str) -> str:
    return value[:-4] if value.endswith(".000") else value


def parse_start(text: str, now: datetime | None = None) -> str | None:
    """'20:00', '25/12 20:00', '25/12/2026 20:00[:30]' -> stored form; '' = start by hand; None = not a time.

    A bare time means its next occurrence; a date without a year that is long past means next year.
    """
    text, now = str(text or "").strip(), now or datetime.now()
    if not text:
        return ""
    match = START_TEXT.fullmatch(text)
    if match is None:
        return None
    day, month, year, hour, minute, second = match.groups()
    try:
        if day is None:
            moment = now.replace(hour=int(hour), minute=int(minute), second=int(second or 0), microsecond=0)
            if moment <= now:
                moment += timedelta(days=1)
        else:
            full = int(year) + (2000 if year and len(year) == 2 else 0) if year else now.year
            moment = datetime(full, int(month), int(day), int(hour), int(minute), int(second or 0))
            if not year and now - moment > timedelta(days=180):
                moment = moment.replace(year=full + 1)
    except ValueError:
        return None
    return moment.strftime(START_FORMAT)


def show_start(value: str, now: datetime | None = None) -> str:
    try:
        moment = datetime.strptime(value, START_FORMAT)
    except ValueError:
        return value
    text = moment.strftime("%d/%m %H:%M") + (moment.strftime(":%S") if moment.second else "")
    return text if moment.year == (now or datetime.now()).year else moment.strftime("%d/%m/%y %H:%M")


def parse_mode(text: str) -> str | None:
    value = " ".join(str(text or "").casefold().split())
    if not value:
        return None
    if "24" in value or value in {"repeat_forever", "liên tục", "lien tuc"}:
        return "repeat_forever"
    if "lượt" in value or "luot" in value or value == "once":
        return "once"
    if value.startswith(("lặp", "lap", "loop")) or value == "repeat_duration":
        return "repeat_duration"
    return None


def parse_videos(text: str) -> list[str]:
    """File paths and links, one per line or separated by ';' or '|'."""
    parts = [part.strip().strip('"').strip() for part in re.split(r"[\r\n;|]+", str(text or ""))]
    return [part if not part.lower().startswith(("drive.google.com/", "www.drive.google.com/")) else "https://" + part
            for part in parts if part]


def is_link(value: str) -> bool:
    return value.lower().startswith(("http://", "https://"))


def looks_like_video(value: str) -> bool:
    return is_link(value) or value.lower().endswith(VIDEO_SUFFIXES)


def parse_table(text: str) -> list[list[str]]:
    """Cells copied from Excel, Google Sheets or this table (tab separated, quoted when multi-line)."""
    rows = [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(str(text or "").replace("\r\n", "\n")), delimiter="\t")]
    while rows and not any(rows[-1]):
        rows.pop()
    if rows and rows[0] and rows[0][0].casefold() in {"tên live", "ten live", "tên livestream"}:
        rows = rows[1:]  # the header row came along
    return rows


def format_table(rows: list[list[str]]) -> str:
    output = io.StringIO()
    csv.writer(output, delimiter="\t", lineterminator="\n").writerows(rows)
    return output.getvalue()
