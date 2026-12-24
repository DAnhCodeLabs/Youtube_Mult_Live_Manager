"""Bounded source inspection and source-frame cursors for copy-only playback."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from .media import MediaInfo, MediaProbeError


# How much longer than its videos a single pass may get through replays before it starts to balance them.
REPLAY_LIMIT_US = 2_000_000
NEXT_KEYFRAME_WINDOW_SECONDS = 12


def _us(value) -> int:
    return round(Fraction(str(value)) * 1_000_000)


@dataclass(frozen=True)
class SourceSnapshot:
    size: int
    mtime_ns: int
    frame_count: int
    fps_num: int
    fps_den: int
    video_start_us: int
    format_start_us: int

    @property
    def duration_us(self) -> int:
        return self.position_us(self.frame_count)

    def position_us(self, frame: int) -> int:
        return round(Fraction(max(0, min(frame, self.frame_count)) * self.fps_den * 1_000_000, self.fps_num))

    def matches(self, path: Path) -> bool:
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns) == (self.size, self.mtime_ns)

    def to_record(self) -> dict:
        return asdict(self)

    @classmethod
    def from_record(cls, record: dict) -> SourceSnapshot:
        if not isinstance(record, dict) or set(record) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid single-pass source snapshot")
        if any(type(value) is not int for value in record.values()):
            raise ValueError("Invalid snapshot number")
        snapshot = cls(**record)
        if min(snapshot.size, snapshot.mtime_ns, snapshot.frame_count, snapshot.fps_num, snapshot.fps_den) <= 0:
            raise ValueError("Invalid single-pass source dimensions")
        if Fraction(snapshot.fps_num, snapshot.fps_den) > 60:
            raise ValueError("Unsupported single-pass frame rate")
        return snapshot


async def _probe(ffprobe: Path, path: Path, *arguments: str, timeout: float = 90) -> dict:
    try:
        process = await asyncio.create_subprocess_exec(
            str(ffprobe), "-v", "error", *arguments, "-of", "json", str(path),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except OSError as exc:
        raise MediaProbeError("FFPROBE_START_FAILED", f"Không thể chạy ffprobe: {exc}") from exc
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.TimeoutError):
            # A busy machine, not a verdict about the video: callers may retry this code.
            raise MediaProbeError("MEDIA_PROBE_TIMEOUT", "Đọc thông tin video quá thời gian cho phép.") from exc
        raise
    if process.returncode or error.strip():
        raise MediaProbeError("ONCE_SOURCE_INVALID", "Không xác minh được timeline video một lượt; nguồn có lỗi đọc.")
    try:
        return json.loads(output)
    except (ValueError, UnicodeError) as exc:
        raise MediaProbeError("ONCE_SOURCE_INVALID", "Metadata nguồn không hợp lệ.") from exc


async def keyframe_at_or_before_us(ffprobe: Path, path: Path, target_us: int) -> int:
    """Position (from the file start) of the video keyframe at or before ``target_us``.

    ffprobe's ``-read_intervals T%+#1`` seeks to the keyframe preceding T and returns its packet, the
    same point FFmpeg's input ``-ss T`` starts a copy from. Raises MediaProbeError when unsure.
    """
    if target_us <= 0:
        return 0
    try:
        payload = await _probe(ffprobe, path, "-select_streams", "v:0", "-read_intervals",
                               f"{target_us / 1_000_000:.6f}%+#1",
                               "-show_entries", "packet=pts_time,flags:format=start_time", timeout=30)
        packet = payload["packets"][0]
        start_us = _us(payload.get("format", {}).get("start_time", "0"))
        position = _us(packet["pts_time"]) - start_us
        if "K" not in packet.get("flags", "") or position > target_us + 1_000:
            raise ValueError("No preceding keyframe")
        return max(0, position)
    except (KeyError, IndexError, ValueError, TypeError, asyncio.TimeoutError) as exc:
        raise MediaProbeError("PLAYLIST_SEEK_FAILED", "Không xác minh được keyframe để phát tiếp video.") from exc


async def next_keyframe_us(ffprobe: Path, path: Path, position_us: int) -> int | None:
    """Position (from the file start) of the first video keyframe after ``position_us``; None if none is near."""
    payload = await _probe(ffprobe, path, "-select_streams", "v:0", "-read_intervals",
                           f"{position_us / 1_000_000:.6f}%+{NEXT_KEYFRAME_WINDOW_SECONDS}",
                           "-show_entries", "packet=pts_time,flags:format=start_time", timeout=30)
    try:
        start_us = _us(payload.get("format", {}).get("start_time", "0"))
        keyframes = [_us(packet["pts_time"]) - start_us for packet in payload["packets"]
                     if "K" in packet.get("flags", "") and "pts_time" in packet]
    except (KeyError, ValueError, TypeError) as exc:
        raise MediaProbeError("PLAYLIST_SEEK_FAILED", "Không xác minh được keyframe để phát tiếp video.") from exc
    return min((value for value in keyframes if value > position_us), default=None)


def balanced_resume_us(position_us: int, before_us: int, after_us: int | None, surplus_us: int) -> int:
    """Which keyframe a single pass resumes from, so that its total length stays right.

    Resuming at the keyframe before the position replays a little; after many drops those replays would
    add up to a live that is far too long. Once the total would exceed REPLAY_LIMIT_US, the keyframe
    after the position is used when it brings the total closer to the real length.
    """
    longer = surplus_us + position_us - before_us
    if longer <= REPLAY_LIMIT_US or after_us is None:
        return before_us
    shorter = surplus_us + position_us - after_us
    return after_us if abs(shorter) < abs(longer) else before_us


async def inspect_source(ffprobe: Path, path: Path, media: MediaInfo) -> SourceSnapshot:
    before = path.stat()
    try:
        payload = await _probe(ffprobe, path, "-show_entries",
                              "stream=codec_type,start_time,duration,duration_ts,time_base,nb_frames:format=start_time")
        streams = payload.get("streams", [])
        video = next(item for item in streams if item.get("codec_type") == "video")
        audio = next(item for item in streams if item.get("codec_type") == "audio")
        video_start = _us(video.get("start_time", "0"))
        format_start = _us(payload.get("format", {}).get("start_time", "0"))
        count = video.get("nb_frames")
        if not count or count == "N/A":
            counted = await _probe(ffprobe, path, "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets")
            count = counted["streams"][0]["nb_read_packets"]
        frames = int(count)
        fps = media.video.frame_rate
        snapshot = SourceSnapshot(before.st_size, before.st_mtime_ns, frames, fps.numerator, fps.denominator,
                                  video_start, format_start)
        SourceSnapshot.from_record(snapshot.to_record())
        tolerance = max(100_000, snapshot.position_us(min(2, frames)))
        declared = video.get("duration")
        if declared and declared != "N/A" and abs(_us(declared) - snapshot.duration_us) > tolerance:
            raise ValueError("Video timeline does not match frame count")
        # Refuse silently cutting either selected track; do not use -shortest.
        audio_duration = audio.get("duration")
        if not audio_duration or audio_duration == "N/A":
            raise ValueError("Audio duration unavailable")
        audio_start = _us(audio.get("start_time", "0"))
        if abs(audio_start - video_start) > tolerance or abs(audio_start + _us(audio_duration) - video_start - snapshot.duration_us) > tolerance:
            raise ValueError("Audio/video endpoints disagree")
        if not snapshot.matches(path):
            raise ValueError("Source changed during inspection")
        return snapshot
    except asyncio.TimeoutError as exc:
        raise MediaProbeError("ONCE_PROBE_TIMEOUT", "Xác minh video một lượt quá thời gian; chưa kích hoạt phát.") from exc
    except (ValueError, KeyError, StopIteration, TypeError, ZeroDivisionError, OSError) as exc:
        raise MediaProbeError("ONCE_TIMELINE_INVALID", "Video một lượt cần timeline CFR và thời lượng video/audio xác định, khớp nhau. Hãy kiểm tra lại nguồn.") from exc


async def seek_point(ffprobe: Path, path: Path, source: SourceSnapshot, cursor_frame: int,
                     surplus_us: int = 0) -> tuple[int, float]:
    """Resolve the actual keyframe to resume from: the preceding one, unless past replays must be balanced."""
    if not source.matches(path):
        raise MediaProbeError("ONCE_SOURCE_CHANGED", "Video đã thay đổi sau khi kích hoạt; không thể tiếp tục cursor cũ.")
    cursor = max(0, min(cursor_frame, source.frame_count - 1))
    if cursor == 0:
        return 0, 0.0
    absolute = source.video_start_us + source.position_us(cursor)
    try:
        payload = await _probe(ffprobe, path, "-select_streams", "v:0", "-read_intervals", f"{absolute / 1_000_000:.6f}%+#1",
                              "-show_entries", "packet=pts_time,flags", timeout=30)
        packet = payload["packets"][0]
        pts = _us(packet["pts_time"])
        frame = round(Fraction((pts - source.video_start_us) * source.fps_num, source.fps_den * 1_000_000))
        if "K" not in packet.get("flags", "") or frame < 0 or frame > cursor:
            raise ValueError("No preceding keyframe")
        position, before = source.position_us(cursor), source.position_us(frame)
        if surplus_us + position - before > REPLAY_LIMIT_US:
            offset = source.video_start_us - source.format_start_us
            after = await next_keyframe_us(ffprobe, path, position + offset)
            later = None if after is None else round(Fraction((after - offset) * source.fps_num, source.fps_den * 1_000_000))
            if later is not None and cursor < later < source.frame_count and \
                    balanced_resume_us(position, before, source.position_us(later), surplus_us) != before:
                frame, pts = later, after + source.format_start_us
        return frame, max(0, pts - source.format_start_us) / 1_000_000
    except (KeyError, IndexError, ValueError, TypeError, asyncio.TimeoutError) as exc:
        raise MediaProbeError("ONCE_SEEK_FAILED", "Không xác minh được keyframe phục hồi; chưa phát lại nguồn.") from exc
