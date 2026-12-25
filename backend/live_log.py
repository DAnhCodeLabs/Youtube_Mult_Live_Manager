"""One readable log file per live: from its start to its end, over every video, reconnect and engine restart."""
from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from .models import RuntimeStream
from .resource_guard import STREAM_LOG_PATTERN, RotatingBinaryLog
from .stream_errors import RTMP_SECRET_PATTERN


LIVE_STATS_SECONDS = 300.0
# Lines written before the file exists (schedule, checks); bounded because a live may stay armed for days.
EARLY_LINES = 40
RESULTS = {
    "completed": "HOÀN THÀNH",
    "completed_degraded": "KẾT THÚC SỚM VÌ HẾT THỜI GIAN PHỤC HỒI, CÓ THỂ THIẾU GIỜ",
    "stopped": "DỪNG THEO YÊU CẦU",
    "cancelled": "ĐÃ HỦY LỊCH",
    "failed": "LỖI, KHÔNG THỂ TIẾP TỤC",
}


def slug(name: str) -> str:
    """Readable ASCII file name: "Lặp 45 phút" -> "Lap-45-phut"."""
    plain = unicodedata.normalize("NFD", name.replace("đ", "d").replace("Đ", "D"))
    plain = "".join(character for character in plain if not unicodedata.combining(character))
    return re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-")[:60].strip("-") or "live"


def clock(milliseconds: float) -> str:
    seconds = max(0, round(milliseconds / 1_000))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def _seconds(value: float) -> str:
    return f"{value:.1f}".replace(".", ",") + " giây"


def _media_text(media) -> str:
    text = (f"{media.video.codec.upper()} {media.video.width}x{media.video.height} "
            f"{float(media.video.frame_rate):g} FPS")
    if media.source_bitrate_kbps:
        text += f", {media.source_bitrate_kbps / 1_000:.1f} Mbps"
    return f"{text}, dài {clock(media.duration_seconds * 1_000)}"


class LiveLogMixin:
    """Mixin of StreamManager. Only `_open_live_log` may raise; writing never disturbs a live."""

    def _open_live_log(self, stream: RuntimeStream) -> bool:
        """Open this session's file, or go on with the one it already has; True when it is new."""
        if stream.live_log is not None:
            return False
        if not stream.log_file:
            stream.log_file = str(self.log_dir / f"{stream.id}_{slug(stream.config.name)}_{datetime.now():%Y%m%d_%H%M%S}.log")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stream.live_log = RotatingBinaryLog(Path(stream.log_file))
        stream.stats_at = None
        fresh = stream.live_log.size == 0
        if fresh:
            self._write_live_text(stream, self._live_header(stream))
        early, stream.early_log = stream.early_log, []
        self._write_live_text(stream, early)
        if stream.live_log is None:
            stream.early_log = early  # not written (disk pressure): keep them for the next try
        return fresh

    def _restore_live_log(self, stream: RuntimeStream, name: object) -> None:
        """After an engine restart the same session goes on in the same file."""
        if isinstance(name, str) and Path(name).name == name and STREAM_LOG_PATTERN.fullmatch(name):
            stream.log_file = str(self.log_dir / name)

    def _live_header(self, stream: RuntimeStream) -> list[str]:
        config = stream.config
        if config.playlist_once:
            mode = "Phát một lượt danh sách"
        elif config.once:
            mode = "Phát một lượt đến hết video"
        elif config.run247:
            mode = "Chạy liên tục 24/7"
        else:
            mode = f"Lặp đủ {config.duration.removesuffix('.000')}"
        lines = ["=" * 78, f"LIVE        : {config.name}", f"Cách phát   : {mode}"]
        if config.is_playlist:
            total = sum(entry[1].duration_seconds for entry in
                        (stream.playlist_media.get(item) for item in config.playlist) if entry)
            order = "ngẫu nhiên" if config.playlist_order == "shuffle" else "lần lượt"
            lines.append(f"Danh sách   : {len(config.playlist)} video, tổng {clock(total * 1_000)}, phát {order}")
            for index, item in enumerate(config.playlist, start=1):
                entry = stream.playlist_media.get(item)
                lines.append(f"  {index:>3}. {Path(item).name}" + (f" ({_media_text(entry[1])})" if entry else ""))
        else:
            detail = f" ({_media_text(stream.prepared_media)})" if stream.prepared_media is not None else ""
            lines.append(f"Video       : {Path(config.video).name}{detail}")
        if stream.requested_start_at:
            lines.append(f"Giờ hẹn     : {stream.requested_start_at:%d/%m/%Y %H:%M:%S}")
        lines.append("=" * 78)
        return lines

    def _write_live_text(self, stream: RuntimeStream, lines: list[str]) -> None:
        if stream.live_log is None or not lines:
            return
        text = "\n".join(lines) + "\n"
        if stream.config.stream_key:
            text = text.replace(stream.config.stream_key, "***")
        text = RTMP_SECRET_PATTERN.sub(r"\1***", text)
        try:
            stream.live_log.write(text.encode("utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            self._close_live_log(stream)
            stream.live_log_problem = str(exc)

    def _live_line(self, stream: RuntimeStream, level: str, message: str) -> None:
        """One line of this live. Before its file exists the line waits and is written first."""
        body = " ".join(message.removeprefix(f"{stream.config.name}: ").split())
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} | {level:<6} | {body}"
        if stream.live_log is not None:
            self._write_live_text(stream, [line])
        if stream.live_log is None:  # no file yet, or this write failed
            stream.early_log.append(line)
            del stream.early_log[:-EARLY_LINES]

    def _live_stats(self, stream: RuntimeStream, now: float) -> None:
        """Every five minutes: what was sent and how fast, with the extremes in between."""
        if stream.stats_at is None:
            stream.stats_at, stream.stats_media_us, stream.stats_speeds = now, stream.session_media_sent_us, None
            return
        speed, lag = stream.pace_now(now)
        if speed is not None:
            low, high = stream.stats_speeds or (speed, speed)
            stream.stats_speeds = min(low, speed), max(high, speed)
        elapsed = now - stream.stats_at
        if elapsed < LIVE_STATS_SECONDS or stream.stats_speeds is None:
            return
        average = (stream.session_media_sent_us - stream.stats_media_us) / 1_000_000 / elapsed
        target = f"/{clock(stream.session_target_media_us / 1_000)}" if stream.session_target_media_us else ""
        low, high = stream.stats_speeds
        self._live_line(stream, "INFO",
                        f"Đã phát {clock(stream.on_air_us() / 1_000)}{target} · tốc độ {elapsed / 60:.0f} phút qua "
                        f"{average:.2f}x (thấp nhất {low:.2f}x, cao nhất {high:.2f}x) · đang chậm {_seconds(lag)}")
        stream.stats_at, stream.stats_media_us, stream.stats_speeds = now, stream.session_media_sent_us, None

    def _finish_live_log(self, stream: RuntimeStream, outcome: str, reason: str) -> None:
        """Closing block; a start that failed before FFmpeg ever ran still gets its file."""
        started = stream.session_started_at
        if stream.live_log is None:
            if outcome != "failed" and started is None:
                return
            try:
                self._open_live_log(stream)
            except OSError:
                return
        lines = ["-" * 78, f"KẾT QUẢ     : {RESULTS[outcome]}"]
        if reason:
            lines.append(f"Chi tiết    : {reason}")
        if started is not None:
            lines.append(f"Thời gian   : {started:%d/%m/%Y %H:%M:%S} -> {datetime.now():%d/%m/%Y %H:%M:%S} "
                         f"({clock((datetime.now() - started).total_seconds() * 1_000)})")
            sent = f"Đã phát     : {clock(stream.on_air_us() / 1_000)}"
            if stream.session_target_media_us:
                sent += f" / {clock(stream.session_target_media_us / 1_000)} cần phát"
            if stream.slow_airtime_us >= 1_000_000:
                sent += f" (gồm {_seconds(stream.slow_airtime_us / 1_000_000)} lên sóng chậm vì đường truyền)"
            lines.append(sent)
            downtime = stream.downtime_ms(time.monotonic())
            retries = f"{stream.session_retries} lần thử lại, " if stream.session_retries else ""
            lines.append(f"Gián đoạn   : {retries}tổng {_seconds(downtime / 1_000)}"
                         + (", có lần engine khởi động lại" if stream.log_resumed else "")
                         if retries or downtime else "Gián đoạn   : không")
            partial = " (tính từ lần engine khởi động lại gần nhất)" if stream.log_resumed else ""
            if stream.slow_reconnects:
                lines.append(f"Nối lại chậm: {len(stream.slow_reconnects)} lần vì phát chậm{partial}")
            if stream.hand_overs:
                lines.append(f"Chuyển video: {stream.hand_overs} lần, tổng ngắt {_seconds(stream.playlist_gap_seconds)}{partial}")
            if stream.session_pacing_events:
                lines.append(f"Khựng       : {stream.session_pacing_events} lần, lâu nhất "
                             f"{_seconds(stream.session_pacing_max_lag_seconds)}{partial}")
        lines.append("=" * 78)
        self._write_live_text(stream, lines)
        self._close_live_log(stream)

    @staticmethod
    def _close_live_log(stream: RuntimeStream) -> None:
        if stream.live_log is not None:
            stream.live_log.close()
            stream.live_log = None
