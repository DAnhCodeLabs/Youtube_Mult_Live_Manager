from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from backend.models import StreamConfig, ValidationError, duration_seconds, format_start_at, is_valid_bitrate, parse_start_at, validate_config


class ModelTests(unittest.TestCase):
    def test_legacy_date_formats_are_supported(self) -> None:
        self.assertEqual(format_start_at(parse_start_at("2026-08-22 12:30:45")), "22-08-2026 12:30:45")
        self.assertEqual(format_start_at(parse_start_at("22/08/2026 12:30:45")), "22-08-2026 12:30:45")

    def test_duration_and_bitrate_contract(self) -> None:
        self.assertEqual(duration_seconds("01:02:03"), 3723)
        self.assertEqual(duration_seconds("02:39:00.029"), 9540.029)
        self.assertEqual(duration_seconds("00:00:00.1"), 0.1)
        self.assertIsNone(duration_seconds("00:00:00.000"))
        self.assertIsNone(duration_seconds("00:00:01.0000"))
        self.assertIsNone(duration_seconds("00:00:00"))
        self.assertTrue(is_valid_bitrate("2500k"))
        self.assertTrue(is_valid_bitrate("6M"))
        self.assertFalse(is_valid_bitrate("2500k&whoami"))

    def test_validation_rechecks_video_and_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory, "video.mp4")
            video.write_bytes(b"test")
            config = StreamConfig("Live", str(video), "secret", True, "01-01-2020 00:00:00", "01:00:00", False, "Copy", "2500k")
            with self.assertRaises(ValidationError) as raised:
                validate_config(config, check_schedule_time=True, now=datetime(2026, 8, 22, 12, 0, 0))
            self.assertEqual(raised.exception.code, "SCHEDULE_IN_PAST")

    def test_encode_mode_is_rejected_by_copy_only_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory, "video.mp4")
            video.write_bytes(b"test")
            config = StreamConfig("Live", str(video), "secret", False, "01-01-2030 00:00:00", "01:00:00", False, "Encode", "200M")
            with self.assertRaises(ValidationError) as raised:
                validate_config(config, check_schedule_time=False)
            self.assertEqual(raised.exception.code, "MODE_INVALID")

    def test_stream_key_cannot_change_the_rtmp_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory, "video.mp4")
            video.write_bytes(b"test")
            for key in ("ab cd", "abc/def", "abc?x=1", "abc#x", "khóa"):
                config = StreamConfig("Live", str(video), key, False, "01-01-2030 00:00:00", "01:00:00", False, "Copy", "20M")
                with self.subTest(key=key), self.assertRaises(ValidationError) as raised:
                    validate_config(config, check_schedule_time=False)
                self.assertEqual(raised.exception.code, "STREAM_KEY_INVALID")
            valid = StreamConfig("Live", str(video), "abcd-1234-efgh-5678-ijkl", False, "01-01-2030 00:00:00", "01:00:00",
                                 False, "Copy", "20M")
            validate_config(valid, check_schedule_time=False)


if __name__ == "__main__":
    unittest.main()
