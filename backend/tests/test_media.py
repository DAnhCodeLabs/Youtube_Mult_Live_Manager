from __future__ import annotations

import asyncio
import hashlib
import socket
import subprocess
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.media import (
    AudioStream,
    MediaInfo,
    MediaProbeError,
    VideoStream,
    build_ffmpeg_args, send_buffer_bytes,
    create_stream_plan,
    media_advisories,
    parse_probe,
    probe_media,
)


def video(
    codec: str = "h264",
    *,
    fps: Fraction = Fraction(30, 1),
    pixel_format: str = "yuv420p",
    field_order: str = "progressive",
    width: int = 1920,
    height: int = 1080,
    variable: bool = False,
) -> VideoStream:
    return VideoStream(codec, width, height, pixel_format, field_order, fps, variable, 0)


AAC = AudioStream("aac", 48_000, 2)


class MediaPlanTests(unittest.TestCase):
    def test_standard_editor_export_uses_super_light_path(self) -> None:
        plan = create_stream_plan(MediaInfo(video(), AAC))
        self.assertTrue(plan.video_copy)
        self.assertFalse(plan.audio_copy)
        self.assertEqual(plan.audio_bitrate_kbps, 128)
        self.assertEqual(plan.audio_sample_rate, 44_100)

    def test_other_codecs_are_rejected_instead_of_encoded(self) -> None:
        for codec in ("vp9", "av1", "mpeg4"):
            with self.subTest(codec=codec), self.assertRaises(MediaProbeError) as raised:
                create_stream_plan(MediaInfo(video(codec, fps=Fraction(60_000, 1_001)), AAC))
            self.assertEqual(raised.exception.code, "VIDEO_CODEC_UNSUPPORTED")

    def test_hevc_is_copied_as_enhanced_rtmp(self) -> None:
        media = MediaInfo(video("hevc", width=3840, height=2160), AAC)
        plan = create_stream_plan(media)
        args = build_ffmpeg_args(media, plan, video_path="4k.mp4", duration=None, output_url="rtmps://example/key")
        self.assertIn("H.265", plan.label)
        self.assertEqual(args[args.index("-c:v") + 1], "copy")
        self.assertEqual(args[args.index("-rtmp_enhanced_codecs") + 1], "hvc1")
        h264 = MediaInfo(video(), AAC)
        self.assertNotIn("-rtmp_enhanced_codecs", build_ffmpeg_args(
            h264, create_stream_plan(h264), video_path="a.mp4", duration=None, output_url="rtmps://example/key"))

    def test_120_fps_is_rejected_instead_of_changed(self) -> None:
        with self.assertRaises(MediaProbeError) as raised:
            create_stream_plan(MediaInfo(video(fps=Fraction(120, 1)), AAC))
        self.assertEqual(raised.exception.code, "VIDEO_FRAME_RATE_UNSUPPORTED")

    def test_super_light_plan_copies_video_and_normalizes_audio(self) -> None:
        media = MediaInfo(video(width=3840, height=2160), AAC)
        plan = create_stream_plan(media)
        args = build_ffmpeg_args(media, plan, video_path="source.mp4", duration=None, output_url="rtmps://example/key")
        self.assertTrue(plan.video_copy)
        self.assertFalse(plan.audio_copy)
        self.assertEqual(args[args.index("-c:v") + 1], "copy")
        self.assertEqual(args[args.index("-c:a") + 1], "aac")
        self.assertEqual(args[args.index("-b:a") + 1], "128k")
        self.assertEqual(args[args.index("-ar") + 1], "44100")
        self.assertNotIn("libx264", args)
        self.assertNotIn("-b:v", args)

    def test_multichannel_audio_keeps_channels_with_youtube_profile(self) -> None:
        media = MediaInfo(video(width=3840, height=2160), AudioStream("aac", 48_000, 6))
        plan = create_stream_plan(media)
        args = build_ffmpeg_args(media, plan, video_path="source-51.mp4", duration=None, output_url="rtmps://example/key")
        self.assertEqual(plan.audio_bitrate_kbps, 384)
        self.assertEqual(plan.audio_sample_rate, 48_000)
        self.assertEqual(args[args.index("-b:a") + 1], "384k")
        self.assertEqual(args[args.index("-ar") + 1], "48000")
        self.assertNotIn("-ac", args)

    def test_vfr_interlaced_and_ten_bit_sources_are_rejected(self) -> None:
        cases = (
            (video(variable=True), "VIDEO_VFR_UNSUPPORTED"),
            (video(field_order="tt"), "VIDEO_INTERLACED_UNSUPPORTED"),
            (video(pixel_format="yuv420p10le"), "VIDEO_PIXEL_FORMAT_UNSUPPORTED"),
        )
        for source, code in cases:
            with self.subTest(code=code), self.assertRaises(MediaProbeError) as raised:
                create_stream_plan(MediaInfo(source, AAC))
            self.assertEqual(raised.exception.code, code)

    def test_keyframe_interval_over_four_seconds_is_advisory(self) -> None:
        media = MediaInfo(
            video(),
            AAC,
            duration_seconds=60,
            starts_with_keyframe=True,
            max_keyframe_interval_seconds=5.0,
            keyframe_check_complete=True,
        )
        self.assertTrue(create_stream_plan(media).video_copy)
        self.assertIn("vượt khuyến nghị 4 giây", " ".join(media_advisories(media)))

    def test_incompatible_audio_is_rejected_without_hybrid_path(self) -> None:
        media = MediaInfo(video(), AudioStream("pcm_s24le", 96_000, 8))
        with self.assertRaises(MediaProbeError) as raised:
            create_stream_plan(media)
        self.assertEqual(raised.exception.code, "AUDIO_CODEC_UNSUPPORTED")

    def test_mp3_audio_is_rejected(self) -> None:
        with self.assertRaises(MediaProbeError) as raised:
            create_stream_plan(MediaInfo(video(), AudioStream("mp3", 48_000, 2)))
        self.assertEqual(raised.exception.code, "AUDIO_CODEC_UNSUPPORTED")

    def test_8k_is_copied_without_scale_or_encoder(self) -> None:
        media = MediaInfo(video(width=7_680, height=4_320), AAC)
        plan = create_stream_plan(media)
        args = build_ffmpeg_args(media, plan, video_path="8k.mp4", duration=None, output_url="rtmps://example/key")
        self.assertTrue(plan.video_copy)
        self.assertFalse(plan.audio_copy)
        self.assertNotIn("-vf", args)
        self.assertNotIn("libx264", args)
        self.assertEqual(args[args.index("-c:v") + 1], "copy")
        self.assertEqual(args[args.index("-c:a") + 1], "aac")

    def test_video_without_audio_is_rejected_instead_of_getting_silent_track(self) -> None:
        media = MediaInfo(video(), None)
        with self.assertRaises(MediaProbeError) as raised:
            create_stream_plan(media)
        self.assertEqual(raised.exception.code, "AUDIO_STREAM_REQUIRED")

    def test_probe_parser_rejects_audio_only_file(self) -> None:
        with self.assertRaisesRegex(MediaProbeError, "không có luồng hình ảnh"):
            parse_probe({"streams": [{"codec_type": "audio", "codec_name": "aac"}]})

    def test_ntsc_5994_export_is_not_misclassified_as_variable_frame_rate(self) -> None:
        # Regression cho Premiere/DaVinci 59.94 FPS.
        parsed = parse_probe(
            {
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 3840, "height": 2160, "pix_fmt": "yuv420p", "field_order": "progressive", "avg_frame_rate": "60000/1001", "r_frame_rate": "60/1"},
                    {"index": 1, "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
                ],
                "format": {"duration": "10", "bit_rate": "30000000"},
                "packets": [
                    {"stream_index": 0, "pts_time": "0.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "2.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "3.900", "flags": "__"},
                ],
            }
        )
        self.assertFalse(parsed.video.variable_frame_rate)
        self.assertEqual(parsed.source_bitrate_kbps, 30_000)
        self.assertTrue(create_stream_plan(parsed).video_copy)

    def test_probe_reports_missing_keyframe_in_observed_tail_without_blocking(self) -> None:
        # Khoảng đuôi 7.9 giây phải bị phát hiện.
        parsed = parse_probe(
            {
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "pix_fmt": "yuv420p", "field_order": "progressive", "avg_frame_rate": "30/1", "r_frame_rate": "30/1"},
                    {"index": 1, "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
                ],
                "format": {"duration": "60"},
                "packets": [
                    {"stream_index": 0, "pts_time": "0.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "2.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "4.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "11.900", "flags": "__"},
                ],
            }
        )
        self.assertGreater(parsed.max_keyframe_interval_seconds or 0, 4.05)
        self.assertTrue(create_stream_plan(parsed).video_copy)
        self.assertIn("vượt khuyến nghị 4 giây", " ".join(media_advisories(parsed)))

    def test_incomplete_keyframe_sampling_is_advisory(self) -> None:
        media = MediaInfo(
            video(),
            AAC,
            duration_seconds=60,
            keyframe_check_complete=False,
            max_keyframe_interval_seconds=None,
        )
        self.assertTrue(create_stream_plan(media).video_copy)
        warnings = " ".join(media_advisories(media))
        self.assertIn("không kiểm tra được đầy đủ keyframe", warnings)
        self.assertIn("không xác định được khoảng keyframe", warnings)

    def test_non_monotonic_decode_timestamps_are_rejected_before_live(self) -> None:
        parsed = parse_probe(
            {
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "pix_fmt": "yuv420p", "field_order": "progressive", "avg_frame_rate": "30/1", "r_frame_rate": "30/1"},
                    {"index": 1, "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2},
                ],
                "format": {"duration": "10"},
                "packets": [
                    {"stream_index": 0, "pts_time": "0.000", "dts_time": "0.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "2.000", "dts_time": "2.000", "flags": "K_"},
                    {"stream_index": 0, "pts_time": "2.500", "dts_time": "1.000", "flags": "__"},
                ],
            }
        )
        self.assertFalse(parsed.timestamps_monotonic)
        with self.assertRaises(MediaProbeError) as raised:
            create_stream_plan(parsed)
        self.assertEqual(raised.exception.code, "VIDEO_TIMESTAMPS_INVALID")

    def test_command_keeps_unicode_path_as_single_argument(self) -> None:
        media = MediaInfo(video(), AAC)
        plan = create_stream_plan(media)
        path = "D:/Video/你意外获得了自由穿梭现实.mp4"
        args = build_ffmpeg_args(media, plan, video_path=path, duration=None, output_url="rtmps://example/key")
        self.assertEqual(args.count(path), 1)

    def test_rtmps_command_has_progress_and_dead_socket_protection(self) -> None:
        media = MediaInfo(video(), AAC)
        plan = create_stream_plan(media)
        args = build_ffmpeg_args(
            media,
            plan,
            video_path="video.mp4",
            duration=None,
            output_url="rtmps://a.rtmps.youtube.com/live2/key",
        )
        self.assertEqual(args[args.index("-progress") + 1], "pipe:1")
        self.assertEqual(args[args.index("-rw_timeout") + 1], "15000000")
        self.assertEqual(args[args.index("-tcp_keepalive") + 1], "1")
        # Windows Server 2012 R2 capped each 20 Mbps live at 18-19 Mbps with its own small send buffer.
        self.assertGreaterEqual(int(args[args.index("-send_buffer_size") + 1]), 512 * 1024)  # bitrate unknown here
        self.assertEqual(send_buffer_bytes(20_552), 513_800)  # the video that ran at 0.89x: 8 times the 64 KB
        self.assertEqual(send_buffer_bytes(1_600), 64 * 1024)
        self.assertLess(args.index("-send_buffer_size"), args.index("rtmps://a.rtmps.youtube.com/live2/key"))
        self.assertIn("-re", args)
        self.assertNotIn("-readrate", args)
        # Layer 1 of speed protection: a bounded catch-up after short stalls, never a burst.
        self.assertLessEqual(float(args[args.index("-readrate_catchup") + 1]), 1.10)
        self.assertLess(args.index("-readrate_catchup"), args.index("-i"))
        self.assertNotIn("-flush_packets", args)
        self.assertEqual(args[args.index("-thread_queue_size") + 1], "1024")
        self.assertEqual(args[args.index("-max_muxing_queue_size") + 1], "1024")

    def test_bundled_ffmpeg_copy_and_hevc_rejection_end_to_end(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        ffprobe = root / "bin" / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg tools are unavailable on this platform")
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            fixtures = [
                (work / "standard.mp4", "libx264", "yuv420p", True),
                (work / "hevc-8bit.mp4", "libx265", "yuv420p", True),
                (work / "hevc-10bit.mp4", "libx265", "yuv420p10le", False),
            ]
            for source, encoder, pixel_format, expected_copy in fixtures:
                generated = subprocess.run(
                    [
                        str(ffmpeg), "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30000/1001",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                        "-t", "1", "-c:v", encoder, "-pix_fmt", pixel_format,
                        "-c:a", "aac", "-y", str(source),
                    ],
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
                media = asyncio.run(probe_media(ffprobe, source))
                if not expected_copy:
                    with self.assertRaises(MediaProbeError):
                        create_stream_plan(media)
                    continue
                plan = create_stream_plan(media)
                self.assertTrue(plan.video_copy)
                self.assertFalse(plan.audio_copy)
                output = work / f"{source.stem}.flv"
                args = build_ffmpeg_args(
                    media,
                    plan,
                    video_path=str(source),
                    duration="00:00:01",
                    output_url=str(output),
                )
                streamed = subprocess.run([str(ffmpeg), *args], capture_output=True, timeout=20)
                self.assertEqual(streamed.returncode, 0, streamed.stderr.decode(errors="replace"))
                self.assertGreater(output.stat().st_size, 0)
                remuxed = asyncio.run(probe_media(ffprobe, output))
                self.assertEqual(remuxed.video.codec, media.video.codec)
                self.assertEqual((remuxed.video.width, remuxed.video.height), (media.video.width, media.video.height))
                # Container FLV biểu diễn average rate bằng timebase khác MP4;
                # sai số metadata nhỏ không phải encode hay đổi frame cadence.
                self.assertAlmostEqual(float(remuxed.video.frame_rate), float(media.video.frame_rate), places=2)
                self.assertIsNotNone(remuxed.audio)
                self.assertEqual(remuxed.audio.codec, media.audio.codec)  # type: ignore[union-attr]
                self.assertEqual(remuxed.audio.sample_rate, 44_100)  # type: ignore[union-attr]
                self.assertEqual(remuxed.audio.channels, media.audio.channels)  # type: ignore[union-attr]

                # framemd5 giải mã ở tầng kiểm thử và đối chiếu checksum từng frame; đường chạy ứng
                # dụng vẫn tuyệt đối dùng -c:v copy và chỉ encode audio AAC.
                def decoded_video_hashes(path: Path) -> list[str]:
                    checked = subprocess.run(
                        [
                            str(ffmpeg), "-hide_banner", "-loglevel", "error",
                            "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-",
                        ],
                        capture_output=True,
                        timeout=20,
                    )
                    self.assertEqual(checked.returncode, 0, checked.stderr.decode(errors="replace"))
                    return [
                        line.rsplit(",", 1)[-1].strip()
                        for line in checked.stdout.decode("ascii").splitlines()
                        if line and not line.startswith("#")
                    ]

                source_hashes = decoded_video_hashes(source)
                output_hashes = decoded_video_hashes(output)
                self.assertGreaterEqual(len(output_hashes), len(source_hashes))
                self.assertEqual(output_hashes[: len(source_hashes)], source_hashes)

    def test_bundled_ffmpeg_super_light_preserves_51_channel_layout(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        ffprobe = root / "bin" / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg tools are unavailable on this platform")
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source-51.mp4"
            output = Path(temporary) / "super-light-51.flv"
            generated = subprocess.run(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=5.1:sample_rate=48000",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "30",
                    "-c:a", "aac", "-b:a", "512k", "-y", str(source),
                ],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            media = asyncio.run(probe_media(ffprobe, source))
            plan = create_stream_plan(media)
            streamed = subprocess.run(
                [str(ffmpeg), *build_ffmpeg_args(media, plan, video_path=str(source), duration="00:00:00.800", output_url=str(output))],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(streamed.returncode, 0, streamed.stderr.decode(errors="replace"))
            remuxed = asyncio.run(probe_media(ffprobe, output))
            self.assertIsNotNone(remuxed.audio)
            self.assertEqual(remuxed.audio.channels, 6)  # type: ignore[union-attr]
            self.assertEqual(remuxed.audio.sample_rate, 48_000)  # type: ignore[union-attr]

    def test_super_light_command_contains_no_video_quality_changing_option(self) -> None:
        media = MediaInfo(video(width=3840, height=2160, fps=Fraction(60_000, 1_001)), AAC)
        args = build_ffmpeg_args(
            media,
            create_stream_plan(media),
            video_path="D:/CapCut/Premiere Resolve 4K.mp4",
            duration="02:39:29.123",
            output_url="rtmps://example/key",
        )
        forbidden = {"-vf", "-af", "libx264", "-b:v", "-r", "-s", "-pix_fmt", "anullsrc"}
        self.assertTrue(forbidden.isdisjoint(args))
        self.assertEqual(args[args.index("-c:v") + 1], "copy")
        self.assertEqual(args[args.index("-c:a") + 1], "aac")
        self.assertEqual(args[args.index("-b:a") + 1], "128k")

    def test_copy_only_stream_never_modifies_source_file(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        ffprobe = root / "bin" / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg tools are unavailable on this platform")
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source-4k-profile.mp4"
            output = Path(temporary) / "optimized-output.flv"
            generated = subprocess.run(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-g", "60", "-c:a", "aac", "-y", str(source),
                ],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            original_hash = hashlib.sha256(source.read_bytes()).digest()
            media = asyncio.run(probe_media(ffprobe, source))
            plan = create_stream_plan(media)
            streamed = subprocess.run(
                [str(ffmpeg), *build_ffmpeg_args(media, plan, video_path=str(source), duration="00:00:00.800", output_url=str(output))],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(streamed.returncode, 0, streamed.stderr.decode(errors="replace"))
            self.assertTrue(output.is_file())
            self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original_hash)

    def test_davinci_mp4_timecode_track_does_not_block_sampled_keyframe_probe(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        ffprobe = root / "bin" / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg tools are unavailable on this platform")
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "davinci-resolve-timecode.mp4"
            generated = subprocess.run(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=size=160x90:rate=30000/1001:color=navy",
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    # MP4 26 giây, CFR 29.97 và timecode DaVinci-style buộc toàn bộ ba cửa sổ
                    # keyframe phải chạy.
                    "-t", "26", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
                    "-c:a", "aac", "-timecode", "01:00:00:00",
                    "-y", str(source),
                ],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            media = asyncio.run(probe_media(ffprobe, source))
            self.assertTrue(media.keyframe_check_complete)
            self.assertTrue(media.timestamps_monotonic)
            self.assertLessEqual(media.max_keyframe_interval_seconds or 99, 4.05)
            plan = create_stream_plan(media)
            args = build_ffmpeg_args(
                media,
                plan,
                video_path=str(source),
                duration="00:00:00.800",
                output_url=str(Path(temporary) / "editor-copy.flv"),
            )
            self.assertEqual(args[args.index("-c:v") + 1], "copy")
            self.assertEqual(args[args.index("-c:a") + 1], "aac")
            self.assertIn("-dn", args)

            with patch(
                "backend.media._probe_packet_window",
                new=AsyncMock(side_effect=MediaProbeError("MEDIA_PROBE_TIMEOUT", "sample timeout")),
            ):
                fallback = asyncio.run(probe_media(ffprobe, source))
            self.assertFalse(fallback.keyframe_check_complete)
            self.assertTrue(create_stream_plan(fallback).video_copy)
            self.assertIn("không kiểm tra được đầy đủ keyframe", " ".join(media_advisories(fallback)))

    def test_bundled_ffmpeg_streams_looped_video_to_local_rtmp_ingest(self) -> None:
        root = Path(__file__).resolve().parents[2]
        ffmpeg = root / "bin" / "ffmpeg.exe"
        ffprobe = root / "bin" / "ffprobe.exe"
        if not ffmpeg.is_file() or not ffprobe.is_file():
            self.skipTest("Bundled FFmpeg tools are unavailable on this platform")
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "rtmp-source.mp4"
            generated = subprocess.run(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000",
                    "-t", "0.7", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-y", str(source),
                ],
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            url = f"rtmp://127.0.0.1:{port}/live/test"
            # FFmpeg listen làm YouTube ingest giả lập; sender dùng đúng command production, kể cả
            # loop và timeout mạng.
            receiver = subprocess.Popen(
                [
                    str(ffmpeg), "-hide_banner", "-loglevel", "warning",
                    "-listen", "1", "-rw_timeout", "8000000", "-i", url,
                    "-t", "1.5", "-f", "null", "-",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                time.sleep(0.35)
                media = asyncio.run(probe_media(ffprobe, source))
                args = build_ffmpeg_args(
                    media,
                    create_stream_plan(media),
                    video_path=str(source),
                    duration="00:00:01.500",
                    output_url=url,
                )
                sender = subprocess.run([str(ffmpeg), *args], capture_output=True, timeout=15)
                receiver_stdout, receiver_stderr = receiver.communicate(timeout=15)
            finally:
                if receiver.poll() is None:
                    receiver.kill()
                    receiver.communicate()
            self.assertEqual(sender.returncode, 0, sender.stderr.decode(errors="replace"))
            self.assertEqual(receiver.returncode, 0, receiver_stderr.decode(errors="replace"))
            self.assertIn(b"progress=end", sender.stdout)
            progress_values = [
                int(line.split(b"=", 1)[1])
                for line in sender.stdout.splitlines()
                if line.startswith(b"out_time_us=")
            ]
            self.assertTrue(progress_values)
            self.assertGreaterEqual(max(progress_values), 1_450_000)
            self.assertLessEqual(max(progress_values), 1_600_000)


if __name__ == "__main__":
    unittest.main()
