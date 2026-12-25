from __future__ import annotations

import asyncio
import json
import os
import subprocess
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any


class MediaProbeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VideoStream:
    codec: str
    width: int
    height: int
    pixel_format: str
    field_order: str
    frame_rate: Fraction
    variable_frame_rate: bool
    rotation: int


@dataclass(frozen=True)
class AudioStream:
    codec: str
    sample_rate: int
    channels: int


@dataclass(frozen=True)
class MediaInfo:
    video: VideoStream
    audio: AudioStream | None
    duration_seconds: float = 0.0
    starts_with_keyframe: bool = True
    max_keyframe_interval_seconds: float | None = None
    keyframe_check_complete: bool = True
    timestamps_monotonic: bool = True
    source_bitrate_kbps: int = 0


def media_summary(media: "MediaInfo") -> dict[str, object]:
    """Read-only, secret-free projection of a probed source for operator display."""
    video, audio = media.video, media.audio
    return {
        "videoCodec": video.codec, "width": video.width, "height": video.height,
        "frameRate": round(float(video.frame_rate), 3), "pixelFormat": video.pixel_format,
        "audioCodec": audio.codec if audio else "", "sampleRate": audio.sample_rate if audio else 0,
        "channels": audio.channels if audio else 0, "bitrateKbps": int(media.source_bitrate_kbps or 0),
        "durationMs": int(media.duration_seconds * 1000),
    }


@dataclass(frozen=True)
class StreamPlan:
    video_copy: bool
    audio_copy: bool
    add_silent_audio: bool
    target_frame_rate: Fraction
    target_bitrate_kbps: int
    deinterlace: bool
    reason: str
    audio_bitrate_kbps: int = 128
    audio_sample_rate: int = 44_100
    video_label: str = "H.264"

    @property
    def label(self) -> str:
        return (
            f"Siêu nhẹ — Copy video {self.video_label} + "
            f"chuẩn hóa AAC {self.audio_bitrate_kbps} Kbps/{self.audio_sample_rate // 1000 if self.audio_sample_rate % 1000 == 0 else self.audio_sample_rate / 1000:g} kHz"
        )


def _fraction(value: Any) -> Fraction:
    text = str(value or "0/0")
    try:
        result = Fraction(text)
    except (ValueError, ZeroDivisionError):
        return Fraction(0, 1)
    return result if result > 0 else Fraction(0, 1)


def _rotation(stream: dict[str, Any]) -> int:
    values: list[Any] = [(stream.get("tags") or {}).get("rotate")]
    values.extend(item.get("rotation") for item in stream.get("side_data_list") or [])
    for value in values:
        try:
            return int(round(float(value))) % 360
        except (TypeError, ValueError):
            continue
    return 0


def parse_probe(payload: dict[str, Any]) -> MediaInfo:
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise MediaProbeError("MEDIA_METADATA_INVALID", "Không đọc được metadata của file video.")
    video_data = next((item for item in streams if item.get("codec_type") == "video"), None)
    if not isinstance(video_data, dict):
        raise MediaProbeError("VIDEO_STREAM_MISSING", "File đã chọn không có luồng hình ảnh.")

    average_rate = _fraction(video_data.get("avg_frame_rate"))
    declared_rate = _fraction(video_data.get("r_frame_rate"))
    frame_rate = average_rate or declared_rate
    width = int(video_data.get("width") or 0)
    height = int(video_data.get("height") or 0)
    if width <= 0 or height <= 0 or frame_rate <= 0:
        raise MediaProbeError("VIDEO_STREAM_INVALID", "Video thiếu độ phân giải hoặc frame rate hợp lệ.")

    audio_data = next((item for item in streams if item.get("codec_type") == "audio"), None)
    audio = None
    if isinstance(audio_data, dict):
        audio = AudioStream(
            codec=str(audio_data.get("codec_name") or "").lower(),
            sample_rate=int(audio_data.get("sample_rate") or 0),
            channels=int(audio_data.get("channels") or 0),
        )
    # Dùng sai khác tương đối 1%; vẫn bắt các nguồn có nominal/average lệch đáng kể nhưng chấp nhận
    # rate NTSC chuẩn.
    variable = (
        average_rate > 0
        and declared_rate > 0
        and abs(float(average_rate - declared_rate)) / max(float(average_rate), float(declared_rate)) > 0.01
    )
    video = VideoStream(
        codec=str(video_data.get("codec_name") or "").lower(),
        width=width,
        height=height,
        pixel_format=str(video_data.get("pix_fmt") or "").lower(),
        field_order=str(video_data.get("field_order") or "unknown").lower(),
        frame_rate=frame_rate,
        variable_frame_rate=variable,
        rotation=_rotation(video_data),
    )
    format_data = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    try:
        media_duration = max(0.0, float(format_data.get("duration") or 0))
    except (TypeError, ValueError):
        media_duration = 0.0
    try:
        source_bitrate_kbps = max(0, round(int(format_data.get("bit_rate") or 0) / 1_000))
    except (TypeError, ValueError, OverflowError):
        source_bitrate_kbps = 0
    packets = payload.get("packets")
    video_index = video_data.get("index")
    video_packets = [
        item for item in packets
        if isinstance(item, dict) and item.get("stream_index") == video_index
    ] if isinstance(packets, list) else []
    keyframe_pts: list[float] = []
    video_packet_pts: list[float] = []
    video_packet_dts: list[float] = []
    for packet in video_packets:
        try:
            packet_pts = float(packet.get("pts_time") or packet.get("dts_time"))
        except (TypeError, ValueError):
            continue
        video_packet_pts.append(packet_pts)
        try:
            packet_dts = float(packet.get("dts_time") if packet.get("dts_time") is not None else packet_pts)
        except (TypeError, ValueError):
            packet_dts = packet_pts
        video_packet_dts.append(packet_dts)
        if "K" in str(packet.get("flags") or ""):
            keyframe_pts.append(packet_pts)
    intervals = [later - earlier for earlier, later in zip(keyframe_pts, keyframe_pts[1:]) if later > earlier]
    # Tính cả khoảng đuôi quan sát được để fail-fast GOP dài ngay trong preflight mà không cần quét
    # toàn bộ video nhiều giờ.
    if keyframe_pts and video_packet_pts and video_packet_pts[-1] > keyframe_pts[-1]:
        intervals.append(video_packet_pts[-1] - keyframe_pts[-1])
    return MediaInfo(
        video=video,
        audio=audio,
        duration_seconds=media_duration,
        starts_with_keyframe=bool(video_packets and "K" in str(video_packets[0].get("flags") or "")),
        max_keyframe_interval_seconds=max(intervals) if intervals else None,
        keyframe_check_complete=bool(video_packets),
        timestamps_monotonic=all(later + 0.001 >= earlier for earlier, later in zip(video_packet_dts, video_packet_dts[1:])),
        source_bitrate_kbps=source_bitrate_kbps,
    )


async def _probe_packet_window(
    ffprobe_path: Path,
    video_path: Path,
    *,
    video_index: int,
    start_seconds: float,
    timeout_seconds: float,
) -> tuple[float | None, bool, bool]:
    """Return max GOP tail/interval, packet availability and DTS monotonicity."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = await asyncio.create_subprocess_exec(
        str(ffprobe_path),
        "-v", "error",
        # Khóa probe vào chính video stream đã phát hiện; audio, subtitle và tmcd không thể làm sai
        # kết quả.
        "-select_streams", str(video_index),
        "-read_intervals", f"{start_seconds:.3f}%+12",
        "-show_packets",
        "-show_entries", "packet=stream_index,pts_time,dts_time,flags",
        "-of", "json",
        str(video_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=flags,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise MediaProbeError("MEDIA_PROBE_TIMEOUT", "Kiểm tra keyframe video quá thời gian cho phép.") from exc
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
        suffix = f" ({detail[-1][:180]})" if detail else ""
        raise MediaProbeError("MEDIA_PROBE_FAILED", f"FFmpeg không đọc được cấu trúc video{suffix}.")
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MediaProbeError("MEDIA_METADATA_INVALID", "ffprobe trả về packet metadata không hợp lệ.") from exc
    packets = [
        item for item in payload.get("packets", [])
        if isinstance(item, dict) and item.get("stream_index") == video_index
    ]
    keyframes: list[float] = []
    pts_values: list[float] = []
    dts_values: list[float] = []
    for packet in packets:
        try:
            pts = float(packet.get("pts_time") if packet.get("pts_time") is not None else packet.get("dts_time"))
            dts = float(packet.get("dts_time") if packet.get("dts_time") is not None else pts)
        except (TypeError, ValueError):
            continue
        pts_values.append(pts)
        dts_values.append(dts)
        if "K" in str(packet.get("flags") or ""):
            keyframes.append(pts)
    intervals = [later - earlier for earlier, later in zip(keyframes, keyframes[1:]) if later > earlier]
    if keyframes and pts_values and pts_values[-1] > keyframes[-1]:
        intervals.append(pts_values[-1] - keyframes[-1])
    monotonic = all(later + 0.001 >= earlier for earlier, later in zip(dts_values, dts_values[1:]))
    return (max(intervals) if intervals else None), bool(pts_values and keyframes), monotonic


async def probe_media(ffprobe_path: Path, video_path: Path, *, timeout_seconds: float = 30) -> MediaInfo:
    if not ffprobe_path.is_file():
        raise MediaProbeError("FFPROBE_NOT_FOUND", "Không tìm thấy ffprobe đi kèm FFmpeg.")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        process = await asyncio.create_subprocess_exec(
            str(ffprobe_path),
            "-v", "error",
            "-show_streams",
            "-show_format",
            # Đọc packet 12 giây đầu (không decode) để kiểm tra keyframe đầu và khoảng GOP tối đa 4
            # giây trước khi lưu.
            "-read_intervals", "0%+12",
            "-show_packets",
            "-show_entries",
            "stream=index,codec_type,codec_name,width,height,pix_fmt,field_order,avg_frame_rate,r_frame_rate,sample_rate,channels:"
            "stream_tags=rotate:stream_side_data=rotation:format=duration,bit_rate:"
            "packet=stream_index,pts_time,dts_time,flags",
            "-of", "json",
            str(video_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
    except OSError as exc:
        raise MediaProbeError("FFPROBE_START_FAILED", f"Không thể chạy ffprobe: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.wait()
        raise MediaProbeError("MEDIA_PROBE_TIMEOUT", "Đọc thông tin video quá thời gian cho phép.") from exc
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
        suffix = f" ({detail[-1][:180]})" if detail else ""
        raise MediaProbeError("MEDIA_PROBE_FAILED", f"FFmpeg không đọc được file video{suffix}.")
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MediaProbeError("MEDIA_METADATA_INVALID", "ffprobe trả về metadata không hợp lệ.") from exc
    media = parse_probe(payload)
    # Lấy mẫu packet giữa và cuối file (không decode) để bắt lỗi timeline/GOP phổ biến của CapCut,
    # Premiere và DaVinci mà vẫn preflight nhanh trên VPS.
    if media.duration_seconds > 24:
        video_data = next(item for item in payload.get("streams", []) if item.get("codec_type") == "video")
        video_index = int(video_data.get("index") or 0)
        starts = sorted({max(0.0, media.duration_seconds / 2 - 6), max(0.0, media.duration_seconds - 12)})
        sampled_maxima: list[float] = []
        all_complete = media.keyframe_check_complete
        all_monotonic = media.timestamps_monotonic
        for start_seconds in starts:
            try:
                maximum, complete, monotonic = await _probe_packet_window(
                    ffprobe_path,
                    video_path,
                    video_index=video_index,
                    start_seconds=start_seconds,
                    timeout_seconds=timeout_seconds,
                )
            except (MediaProbeError, OSError):
                # Các MP4/MOV dài do Premiere/DaVinci xuất có thể seek packet
                # giữa/cuối chậm hoặc không ổn định dù metadata/stream đầu file
                # hoàn toàn đọc được. Đây là kiểm tra tăng cường, không phải lý
                # do hợp lệ để chặn một nguồn copy-only tương thích.
                all_complete = False
                continue
            if maximum is not None:
                sampled_maxima.append(maximum)
            all_complete = all_complete and complete
            all_monotonic = all_monotonic and monotonic
        maxima = [value for value in [media.max_keyframe_interval_seconds, *sampled_maxima] if value is not None]
        media = replace(
            media,
            max_keyframe_interval_seconds=max(maxima) if maxima else None,
            keyframe_check_complete=all_complete,
            timestamps_monotonic=all_monotonic,
        )
    return media


def media_advisories(media: MediaInfo) -> tuple[str, ...]:
    """Return non-blocking observations that operators may still want to see."""
    advisories: list[str] = []
    if not media.keyframe_check_complete:
        advisories.append("không kiểm tra được đầy đủ keyframe ở giữa/cuối file")
    if not media.starts_with_keyframe:
        advisories.append("video không bắt đầu bằng keyframe")
    if media.max_keyframe_interval_seconds is not None and media.max_keyframe_interval_seconds > 4.05:
        advisories.append(
            f"khoảng keyframe quan sát được {media.max_keyframe_interval_seconds:.2f} giây vượt khuyến nghị 4 giây"
        )
    elif media.duration_seconds > 4.05 and media.max_keyframe_interval_seconds is None:
        advisories.append("không xác định được khoảng keyframe")
    return tuple(advisories)


# Copied to YouTube as they are. H.265 travels as enhanced RTMP ("hvc1"), which YouTube Live accepts.
VIDEO_CODECS = {"h264": "H.264", "hevc": "H.265"}


def create_stream_plan(
    media: MediaInfo,
) -> StreamPlan:
    # Giữ video copy tuyệt đối nhưng chuẩn hóa audio như lõi Siêu Nhẹ của BG. Stereo dùng 128
    # Kbps/44.1 kHz; 5.1 giữ đủ kênh ở 384 Kbps/48 kHz để không hy sinh âm thanh đa kênh.
    video = media.video
    deinterlace = video.field_order not in {"progressive", "unknown"}
    audio = media.audio
    if video.codec not in VIDEO_CODECS:
        raise MediaProbeError(
            "VIDEO_CODEC_UNSUPPORTED",
            f"Video dùng {video.codec.upper() or 'codec không xác định'}; hãy xuất lại H.264 hoặc H.265, âm thanh AAC.",
        )
    if video.pixel_format not in {"yuv420p", "yuvj420p"}:
        raise MediaProbeError(
            "VIDEO_PIXEL_FORMAT_UNSUPPORTED",
            f"Pixel format {video.pixel_format or 'không xác định'} không thể Copy an toàn; hãy xuất H.264 hoặc H.265 8-bit yuv420p.",
        )
    if video.width % 2 or video.height % 2:
        raise MediaProbeError(
            "VIDEO_DIMENSIONS_INVALID",
            "Độ phân giải phải có chiều rộng và chiều cao là số chẵn.",
        )
    short_side, long_side = sorted((video.width, video.height))
    if short_side > 4_320 or long_side > 7_680:
        raise MediaProbeError(
            "VIDEO_RESOLUTION_UNSUPPORTED",
            f"Độ phân giải {video.width}x{video.height} vượt giới hạn copy-through 8K 7680x4320.",
        )
    if video.frame_rate > 60:
        raise MediaProbeError(
            "VIDEO_FRAME_RATE_UNSUPPORTED",
            f"Video có {float(video.frame_rate):g} FPS; YouTube Live chỉ công bố tối đa 60 FPS.",
        )
    if video.variable_frame_rate:
        raise MediaProbeError(
            "VIDEO_VFR_UNSUPPORTED",
            "Video dùng Variable Frame Rate; hãy xuất lại Constant Frame Rate để livestream ổn định.",
        )
    if deinterlace:
        raise MediaProbeError(
            "VIDEO_INTERLACED_UNSUPPORTED",
            "Video interlace cần deinterlace; hãy xuất Progressive để giữ đúng timeline/FPS.",
        )
    if video.rotation:
        raise MediaProbeError(
            "VIDEO_ROTATION_UNSUPPORTED",
            "Video phụ thuộc metadata xoay; hãy xuất đúng chiều để không cần render lại.",
        )
    if not media.timestamps_monotonic:
        raise MediaProbeError(
            "VIDEO_TIMESTAMPS_INVALID",
            "Timeline/DTS của video không tăng liên tục; hãy xuất lại CFR H.264 hoặc H.265, âm thanh AAC, để tránh giật hoặc mất đồng bộ.",
        )
    if audio is None:
        raise MediaProbeError(
            "AUDIO_STREAM_REQUIRED",
            "Video không có audio; ứng dụng không tạo audio giả. Hãy xuất kèm âm thanh AAC.",
        )
    if audio.codec != "aac":
        raise MediaProbeError(
            "AUDIO_CODEC_UNSUPPORTED",
            f"Audio dùng {audio.codec.upper() or 'codec không xác định'}; hãy xuất lại AAC.",
        )
    if audio.sample_rate not in {44_100, 48_000}:
        raise MediaProbeError(
            "AUDIO_SAMPLE_RATE_UNSUPPORTED",
            f"Audio {audio.sample_rate or 0} Hz không phù hợp; hãy xuất AAC 44.1 kHz hoặc 48 kHz.",
        )
    if not 1 <= audio.channels <= 6:
        raise MediaProbeError(
            "AUDIO_CHANNELS_UNSUPPORTED",
            f"Audio có {audio.channels} kênh; chỉ chấp nhận từ mono đến 5.1 AAC.",
        )
    return StreamPlan(
        video_copy=True,
        audio_copy=False,
        add_silent_audio=False,
        target_frame_rate=video.frame_rate,
        target_bitrate_kbps=0,
        deinterlace=False,
        video_label=VIDEO_CODECS[video.codec],
        reason=f"Copy video {VIDEO_CODECS[video.codec]} và chuẩn hóa audio AAC cho YouTube Live",
        audio_bitrate_kbps=128 if audio.channels <= 2 else 384,
        audio_sample_rate=44_100 if audio.channels <= 2 else 48_000,
    )


# Gentle on purpose: a high catch-up rate bursts into a link that just recovered from congestion.
READRATE_CATCHUP = "1.10"
# Data one connection may have in flight, as playing time of the video (OBS sizes its buffer from the
# bitrate too). Server 2012 R2 kept 20 Mbps lives at 18-19 Mbps with its own value: 64 KB per 23 ms
# round trip fits that. 0.2 s leaves room for a 200 ms round trip; more would only add media that is
# counted as sent but lost when a slow connection closes.
SEND_BUFFER_SECONDS = 0.2
SEND_BUFFER_MIN_BYTES = 64 * 1024
SEND_BUFFER_UNKNOWN_BYTES = 512 * 1024


def send_buffer_bytes(source_bitrate_kbps: int | None) -> int:
    if not source_bitrate_kbps:
        return SEND_BUFFER_UNKNOWN_BYTES
    return max(SEND_BUFFER_MIN_BYTES, round(source_bitrate_kbps * 1_000 / 8 * SEND_BUFFER_SECONDS))


def build_ffmpeg_args(
    media: MediaInfo,
    plan: StreamPlan,
    *,
    video_path: str,
    duration: str | None,
    output_url: str,
    playback_mode: str = "repeat_duration",
    seek_seconds: float = 0.0,
    loop: bool | None = None,
) -> list[str]:
    # Pacing `-re`, queue 1024, copy nguyên video và chỉ encode AAC. Không có filter/scale/FPS/video
    # bitrate làm đổi hình ảnh. `loop` is False for one playlist video (the engine moves to the next).
    looping = playback_mode != "once" if loop is None else loop
    args = [
        "-hide_banner", "-nostats", "-loglevel", "warning",
        "-progress", "pipe:1", "-stats_period", "1",
        "-stream_loop", "-1" if looping else "0", "-re",
        # Speed protection layer 1: after a short network stall FFmpeg may send up to this rate
        # until it is back on the real-time schedule, instead of staying behind for good.
        "-readrate_catchup", READRATE_CATCHUP,
        "-fflags", "+genpts", "-thread_queue_size", "1024",
    ]
    if playback_mode == "once":
        if duration is not None:
            raise MediaProbeError("ONCE_DURATION_FORBIDDEN", "Chế độ một lượt phải phát tới EOF, không cắt theo duration.")
        args.append("-xerror")
    if seek_seconds > 0:
        args.extend(["-ss", f"{seek_seconds:.6f}"])
    args.extend(["-i", video_path])
    if duration:
        args.extend(["-t", duration])
    args.extend(["-map", "0:v:0", "-map", "0:a:0", "-sn", "-dn"])
    if not plan.video_copy or plan.audio_copy or plan.add_silent_audio:
        raise MediaProbeError(
            "SUPER_LIGHT_PLAN_REQUIRED",
            "LiveSolis chỉ cho phép Copy video và chuẩn hóa audio AAC.",
        )
    args.extend([
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", f"{plan.audio_bitrate_kbps}k", "-ar", str(plan.audio_sample_rate),
    ])
    args.extend([
        "-avoid_negative_ts", "make_zero", "-map_metadata", "-1", "-map_chapters", "-1",
        "-metadata", "creation_time=now", "-max_muxing_queue_size", "1024",
        "-flvflags", "no_duration_filesize", "-f", "flv",
    ])
    if output_url.lower().startswith(("rtmp://", "rtmps://")):
        # Timeout I/O + keepalive giúp supervisor nhận biết peer chết; watchdog progress vẫn là lớp
        # bảo vệ thứ hai.
        args.extend(["-rw_timeout", "15000000", "-tcp_keepalive", "1", "-tcp_nodelay", "1", "-rtmp_live", "live",
                     "-send_buffer_size", str(send_buffer_bytes(media.source_bitrate_kbps))])
        if media.video.codec == "hevc":
            args.extend(["-rtmp_enhanced_codecs", "hvc1"])
    args.append(output_url)
    return args
