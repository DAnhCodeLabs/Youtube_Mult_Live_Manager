"""Telegram message templates (Telegram HTML parse mode).

Layout contract, identical for every message:
    <icon> <b>Status</b> · Livestream name      <- readable from the notification preview
    Label: <b>value</b>                          <- one or two facts, no more
    👉 Next step                                 <- only when the operator must act
    <i>StreamNexa · host · HH:MM:SS dd/mm</i>    <- where and when, always last

Every dynamic value is HTML-escaped; no message carries a stream key, token,
chat id or file path.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from html import escape
from typing import Any


@dataclass(slots=True)
class TelegramNotification:
    key: str
    text: str
    priority: int
    kind: str
    attempt: int = 0


HEADERS = {
    "scheduled": ("🗓", "Đã xếp lịch"),
    "started": ("🔴", "Đang phát trực tiếp"),
    "retrying": ("🟡", "Mất kết nối · đang thử lại"),
    "recovered": ("🟢", "Đã phục hồi"),
    "cancelled": ("⚪", "Đã hủy lịch"),
    "stopped": ("⏹", "Đã dừng"),
    "completed": ("✅", "Hoàn thành"),
    "completed_degraded": ("🟠", "Dừng an toàn"),
    "failed": ("❌", "Cần xử lý"),
}
TITLES = {kind: f"{icon} {title}" for kind, (icon, title) in HEADERS.items()}

PRIORITIES = {
    "failed": 0,
    "stopped": 0,
    "completed": 0,
    "completed_degraded": 0,
    "recovered": 1,
    "started": 1,
    "cancelled": 1,
    "retrying": 2,
    "scheduled": 2,
}

ERROR_LABELS = {
    "NETWORK_CONNECTION_RESET": "Kết nối tới YouTube bị ngắt",
    "NETWORK_TIMEOUT": "Kết nối tới YouTube quá chậm",
    "NETWORK_UNREACHABLE": "Không kết nối được tới YouTube",
    "STREAM_AUTH_REJECTED": "YouTube từ chối khóa luồng",
    "SOURCE_FILE_ERROR": "Không đọc được video nguồn",
    "STORAGE_ERROR": "Ổ đĩa gặp lỗi",
    "MEMORY_PRESSURE": "RAM máy chủ gần cạn",
    "FFMPEG_STALLED": "Luồng phát bị treo",
    "PROCESS_START_FAILED": "Không khởi động được FFmpeg",
    "ENGINE_RESTART": "Engine vừa khởi động lại",
    "FFMPEG_EXIT": "Luồng phát bị gián đoạn",
}

# What the operator should do next, by error class.
ACTIONS = {
    "STREAM_AUTH_REJECTED": "Kiểm tra khóa luồng trong YouTube Studio rồi bấm Bắt đầu lại",
    "SOURCE_FILE_ERROR": "Kiểm tra file video còn trên máy và không bị lỗi",
    "STORAGE_ERROR": "Giải phóng ổ đĩa máy chủ",
    "MEMORY_PRESSURE": "Giảm số live chạy cùng lúc hoặc nâng RAM",
    "NETWORK_CONNECTION_RESET": "Kiểm tra mạng máy chủ",
    "NETWORK_TIMEOUT": "Kiểm tra mạng và băng thông upload",
    "NETWORK_UNREACHABLE": "Kiểm tra mạng, tường lửa và DNS của máy chủ",
    "PROCESS_START_FAILED": "Mở StreamNexa → Nhật ký để xem chi tiết",
}
DEFAULT_ACTION = "Mở StreamNexa → Nhật ký để xem chi tiết"


def _host() -> str:
    return os.environ.get("COMPUTERNAME") or "Windows VPS"


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _when(value: Any) -> str:
    """13:29:05 · 21/12 — milliseconds only when they matter."""
    parsed = _parse(value)
    if parsed is None:
        return escape(str(value)[:32]) if value else "—"
    return parsed.strftime("%H:%M:%S · %d/%m")


def _clock(milliseconds: Any) -> str:
    try:
        seconds = max(0, int(milliseconds or 0)) // 1_000
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def _length(value: Any) -> str:
    """Configured duration without a trailing .000."""
    text = str(value or "").strip()
    return escape(text[:-4] if text.endswith(".000") else text) or "—"


def _span(milliseconds: Any) -> str:
    try:
        value = max(0, int(milliseconds or 0))
    except (TypeError, ValueError, OverflowError):
        value = 0
    if value < 60_000:
        return f"{value / 1_000:.1f} giây".replace(".", ",")
    return _clock(value)


def _signed_seconds(milliseconds: Any) -> str | None:
    try:
        value = int(milliseconds)
    except (TypeError, ValueError, OverflowError):
        return None
    return f"{value / 1_000:+.1f} giây".replace(".", ",")


def _reason(payload: dict[str, Any]) -> str:
    error_class = str(payload.get("errorClass") or "")
    if error_class in ERROR_LABELS:
        return ERROR_LABELS[error_class]
    reason = str(payload.get("reason") or "").strip()
    return escape(reason[:160]) if reason else "Chưa xác định nguyên nhân"


def _mode(payload: dict[str, Any]) -> str:
    if payload.get("playbackMode") == "once":
        return "Phát một lượt" + (f" ({_clock(payload['sourceDurationMs'])})" if payload.get("sourceDurationMs") else "")
    if payload.get("run247") is True or payload.get("playbackMode") == "repeat_forever":
        return "Liên tục 24/7"
    return f"Lặp {_length(payload.get('duration'))}"


def _compose(icon: str, title: str, subject: str, facts: list[str], action: str | None, at: Any = None) -> str:
    lines = [f"{icon} <b>{title}</b>" + (f" · {subject}" if subject else "")]
    lines.extend(facts)
    if action:
        lines.append(f"👉 {action}")
    stamp = (_parse(at) or datetime.now()).strftime("%H:%M:%S %d/%m")
    lines.append(f"<i>StreamNexa · {escape(_host())} · {stamp}</i>")
    return "\n".join(lines)


def format_lifecycle_notification(payload: dict[str, Any]) -> TelegramNotification | None:
    kind = str(payload.get("type") or "")
    session_id = str(payload.get("sessionId") or "")
    stream_uid = str(payload.get("streamUid") or "")
    if kind not in HEADERS or not session_id or not stream_uid:
        return None
    try:
        retry_count = max(0, int(payload.get("retryCount") or 0))
    except (TypeError, ValueError):
        retry_count = 0
    # Dense retries only report milestones; "recovered" always summarises them.
    if kind == "retrying" and retry_count not in {1, 3, 5} and retry_count % 10 != 0:
        return None

    icon, title = HEADERS[kind]
    name = escape(str(payload.get("name") or "Livestream")[:120])
    once = payload.get("playbackMode") == "once"
    forever = payload.get("run247") is True or payload.get("playbackMode") == "repeat_forever"
    sent = payload.get("mediaSentMs")
    facts: list[str] = []
    action: str | None = None

    if kind == "scheduled":
        facts = [f"Bắt đầu: <b>{_when(payload.get('scheduleAt'))}</b>", f"Chế độ: {_mode(payload)}"]
    elif kind == "started":
        if forever:
            ending = "Chạy tới khi bấm Dừng"
        elif once:
            ending = "Dừng khi phát hết video"
        else:
            ending = f"Kết thúc dự kiến: <b>{_when(payload.get('plannedEndAt'))}</b>"
        facts = [f"Chế độ: {_mode(payload)}", ending]
    elif kind == "retrying":
        facts = [f"Nguyên nhân: <b>{_reason(payload)}</b>",
                 f"Lần thử <b>{retry_count}</b> · tiếp theo lúc {_when(payload.get('retryAt'))}"]
    elif kind == "recovered":
        line = f"Gián đoạn: <b>{_span(payload.get('downtimeMs'))}</b> · sau {retry_count} lần thử"
        facts = [line]
        total = payload.get("totalDowntimeMs")
        if isinstance(total, int) and total > int(payload.get("downtimeMs") or 0):
            facts.append(f"Tổng gián đoạn phiên: {_span(total)}")
    elif kind == "completed":
        if once:
            played = payload.get("sourceDurationMs") or sent
            facts = [f"Đã phát hết video: <b>{_clock(played)}</b>" if played else "Đã phát hết video"]
        else:
            played = f"<b>{_clock(sent)}</b>" if sent else f"<b>{_length(payload.get('duration'))}</b>"
            drift = _signed_seconds(payload.get("wallDeviationMs"))
            facts = [f"Đã phát: {played}" + (f" · lệch giờ {drift}" if drift else "")]
    elif kind == "completed_degraded":
        target = payload.get("mediaTargetMs")
        facts = [f"Đã phát: <b>{_clock(sent)}</b>" + (f" / {_clock(target)}" if target else ""),
                 "Hết quỹ phục hồi do gián đoạn quá lâu, thời lượng có thể chưa đủ"]
        action = "Kiểm tra video trên YouTube Studio"
    elif kind == "stopped":
        facts = [f"Dừng theo yêu cầu" + (f" · đã phát <b>{_clock(sent)}</b>" if sent else "")]
    elif kind == "cancelled":
        scheduled = payload.get("scheduleAt")
        facts = [f"Lịch {_when(scheduled)} sẽ không phát" if scheduled else "Lịch chờ sẽ không phát"]
    elif kind == "failed":
        facts = [f"Nguyên nhân: <b>{_reason(payload)}</b>"]
        action = ACTIONS.get(str(payload.get("errorClass") or ""), DEFAULT_ACTION)

    suffix = f":{retry_count}" if kind in {"retrying", "recovered"} else ""
    return TelegramNotification(
        key=f"lifecycle:{stream_uid}:{session_id}:{kind}{suffix}",
        text=_compose(icon, title, name, facts, action, payload.get("occurredAt")),
        priority=PRIORITIES[kind],
        kind=kind,
    )


# Speed protection (category "speed"): icon, title, whether the last sentence is an operator action.
SPEED_HEADERS = {
    "slow": ("🐢", "Phát chậm", False),
    "uplink": ("🐢", "Đường truyền quá tải", True),
    "slow_reconnect": ("🔁", "Tự nối lại vì phát chậm", False),
    "slow_recovered": ("✅", "Tốc độ phát ổn định", False),
    "uplink_ok": ("✅", "Đường truyền ổn định", False),
    "slow_exhausted": ("❗", "Phát chậm cần xử lý", True),
}


def _format_speed_notification(payload: dict[str, Any]) -> TelegramNotification | None:
    kind = str(payload.get("kind") or "")
    if kind not in SPEED_HEADERS:
        return None
    icon, title, has_action = SPEED_HEADERS[kind]
    message = str(payload.get("message") or "").strip()
    subject, _, detail = message.partition(": ")
    if not detail or len(subject) > 80:
        subject, detail = "", message
    sentences = [part.strip().rstrip(".") + "." for part in re.split(r"(?<=\.)\s+", detail) if part.strip()]
    action = sentences.pop().rstrip(".") if has_action and len(sentences) > 1 else None
    facts = [escape(sentence[:1].upper() + sentence[1:]) for sentence in sentences[:3]]
    return TelegramNotification(
        key=f"speed:{kind}:{subject[:80]}:{payload.get('timestamp')}",
        text=_compose(icon, title, escape(subject), facts, escape(action) if action else None),
        priority=0 if kind == "slow_exhausted" else 1,
        kind="operations",
    )


def format_operational_notification(payload: dict[str, Any]) -> TelegramNotification | None:
    if payload.get("category") == "speed":
        return _format_speed_notification(payload)
    if payload.get("level") not in {"WARN", "ERROR"}:
        return None
    if payload.get("category") in {"technical", "lifecycle"}:
        return None
    message = str(payload.get("message") or "").strip()
    if not message:
        return None
    timestamp = str(payload.get("timestamp") or "")
    level = str(payload.get("level"))
    error = level == "ERROR"
    # "Name: detail" log lines become subject + detail, like lifecycle messages.
    subject, _, detail = message.partition(": ")
    if not detail or len(subject) > 80:
        subject, detail = "", message
    detail = detail[:1].upper() + detail[1:]
    text = _compose("❌" if error else "⚠️", "Lỗi hệ thống" if error else "Cảnh báo hệ thống",
                    escape(subject), [escape(detail[:400])], DEFAULT_ACTION if error else None)
    return TelegramNotification(
        key=f"operations:{timestamp}:{level}:{message[:240]}",
        text=text,
        priority=0 if error else 1,
        kind="operations",
    )


def format_engine_restart(reason: str) -> str:
    return _compose("🔄", "Engine đang khởi động lại", "",
                    [f"Nguyên nhân: {escape(str(reason or 'không rõ')[:200])}", "Các live đang chạy sẽ tự phục hồi"], None)


def format_connection_test() -> str:
    return _compose("✅", "Kết nối Telegram thành công", "",
                    ["Cảnh báo livestream sẽ được gửi về đây"], None)


_TAG = re.compile(r"</?(?:b|i)>")


def plain_text(html_text: str) -> str:
    """Fallback body if Telegram ever rejects the HTML markup."""
    from html import unescape
    return unescape(_TAG.sub("", html_text))
