from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence, TypeVar


T = TypeVar("T")
START_AT_PATTERN = re.compile(r"^(\d{2})-(\d{2})-(\d{4}) (\d{2}):(\d{2}):(\d{2})$")
DURATION_PATTERN = re.compile(r"^(\d{1,4}):([0-5]\d):([0-5]\d)$")


def paginate(items: Sequence[T], page: int, page_size: int) -> tuple[list[T], int, int]:
    """Return one bounded page without ever requiring a GUI scrollbar."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    pages = max(1, (len(items) + page_size - 1) // page_size)
    bounded = min(max(page, 0), pages - 1)
    start = bounded * page_size
    return list(items[start : start + page_size]), bounded, pages


def compact_text(value: object, limit: int) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if limit < 2 or len(text) <= limit:
        return text
    return f"{text[: limit - 1]}…"


def validate_start_at(date_text: str, time_text: str) -> str:
    combined = f"{date_text.strip()} {time_text.strip()}"
    if START_AT_PATTERN.fullmatch(combined) is None:
        raise ValueError("Ngày giờ phải theo DD-MM-YYYY và HH:MM:SS.")
    try:
        datetime.strptime(combined, "%d-%m-%Y %H:%M:%S")
    except ValueError as exc:
        raise ValueError("Ngày hoặc giờ bắt đầu không hợp lệ.") from exc
    return combined


def combine_duration(clock: str, milliseconds: str) -> str:
    match = DURATION_PATTERN.fullmatch(clock.strip())
    if match is None:
        raise ValueError("Thời lượng phải theo HH:MM:SS.")
    ms = milliseconds.strip() or "0"
    if not ms.isdigit() or len(ms) > 3 or int(ms) > 999:
        raise ValueError("Millisecond phải từ 000 đến 999.")
    normalized = f"{clock.strip()}.{ms.zfill(3)}"
    if all(int(part) == 0 for part in (*match.groups(), ms)):
        raise ValueError("Thời lượng phải lớn hơn 0.")
    return normalized


def split_start_at(value: str) -> tuple[str, str]:
    try:
        parsed = datetime.strptime(value, "%d-%m-%Y %H:%M:%S")
    except (TypeError, ValueError):
        parsed = datetime.now().replace(microsecond=0)
    return parsed.strftime("%d-%m-%Y"), parsed.strftime("%H:%M:%S")


def split_duration(value: str) -> tuple[str, str]:
    match = re.fullmatch(r"(\d{1,4}:[0-5]\d:[0-5]\d)(?:\.(\d{1,3}))?", str(value or ""))
    if match is None:
        return "01:00:00", "000"
    return match.group(1), (match.group(2) or "0").ljust(3, "0")


def build_stream_input(values: dict[str, Any], *, require_local_file: bool = True,
                       keep_existing_key: bool = False) -> dict[str, Any]:
    """keep_existing_key: editing a saved stream; a blank key keeps the engine's key."""
    name = str(values.get("name") or "").strip()
    video = str(values.get("video") or "").strip()
    playlist = [str(item).strip() for item in (values.get("playlist") or []) if str(item).strip()]
    order = str(values.get("playlistOrder") or "sequential")
    if order not in {"sequential", "shuffle"}:
        raise ValueError("Thứ tự phát không hợp lệ.")
    if values.get("usePlaylist"):
        if len(playlist) < 2:
            raise ValueError("Danh sách phát cần ít nhất 2 video.")
        if len(playlist) > 200:
            raise ValueError("Danh sách phát tối đa 200 video.")
        missing = next((item for item in playlist if not Path(item).is_file()), None)
        if missing:
            raise ValueError(f"Không tìm thấy video trong danh sách: {Path(missing).name}")
        video = playlist[0]
    else:
        playlist = []
    stream_key = str(values.get("streamKey") or "").strip()
    playback = str(values.get("playbackMode") or ("repeat_forever" if values.get("run247") else "repeat_duration"))
    if playback not in {"repeat_duration", "repeat_forever", "once"}:
        raise ValueError("Chế độ phát không hợp lệ.")
    run247 = playback == "repeat_forever"
    if not name:
        raise ValueError("Vui lòng nhập tên live.")
    if require_local_file and (not video or not Path(video).is_file()):
        raise ValueError("Vui lòng chọn file video tồn tại trên máy.")
    if not stream_key and not keep_existing_key:
        raise ValueError("Vui lòng nhập khóa luồng YouTube.")
    start_at = validate_start_at(str(values.get("date") or ""), str(values.get("time") or ""))
    duration = "00:00:00.000" if run247 or playback == "once" else combine_duration(
        str(values.get("duration") or ""), str(values.get("durationMs") or "")
    )
    return {
        "name": name,
        "video": video,
        "streamKey": stream_key,
        "schedule": bool(values.get("schedule")),
        "startAt": start_at,
        "duration": duration,
        "run247": run247,
        "playbackMode": playback,
        "recoveryTimeoutSeconds": int(values.get("recoveryTimeoutSeconds", 1800)),
        "backupIngest": bool(values.get("backupIngest")),
        "playlist": playlist,
        "playlistOrder": order,
        # Presentation mirror only; engine validates the copy-only contract.
        "mode": "Copy",
        "bitrate": str(values.get("bitrate") or "20M").strip() or "20M",
    }

