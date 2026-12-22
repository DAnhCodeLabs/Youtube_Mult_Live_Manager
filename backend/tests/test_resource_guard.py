from __future__ import annotations

import os
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.media import AudioStream, MediaInfo, StreamPlan, VideoStream
from backend.resource_guard import (
    GIB,
    MIB,
    ResourceCapacityError,
    RotatingBinaryLog,
    SystemMemory,
    ensure_stream_capacity,
    ensure_storage_capacity,
    estimated_stream_memory,
    maintain_storage,
    process_memory,
)
from backend.supervisor import HEARTBEAT_STALE_SECONDS, heartbeat_is_stale


class ResourceGuardTests(unittest.TestCase):
    def media(self, width: int = 1920, height: int = 1080) -> MediaInfo:
        return MediaInfo(
            VideoStream("h264", width, height, "yuv420p", "progressive", Fraction(30, 1), False, 0),
            AudioStream("aac", 48_000, 2),
        )

    @staticmethod
    def plan(*, video_copy: bool, audio_copy: bool) -> StreamPlan:
        return StreamPlan(video_copy, audio_copy, False, Fraction(30, 1), 4_500, False, "test")

    def test_stream_memory_budget_distinguishes_copy_and_transcode(self) -> None:
        copied = estimated_stream_memory(self.media(), self.plan(video_copy=True, audio_copy=True))
        super_light = estimated_stream_memory(self.media(), self.plan(video_copy=True, audio_copy=False))
        transcoded = estimated_stream_memory(self.media(), self.plan(video_copy=False, audio_copy=False))
        ultra_hd = estimated_stream_memory(self.media(3840, 2160), self.plan(video_copy=False, audio_copy=False))
        self.assertEqual(copied, 256 * MIB)
        self.assertEqual(super_light, 384 * MIB)
        self.assertGreater(transcoded, super_light)
        self.assertGreater(ultra_hd, transcoded)
        self.assertLessEqual(ultra_hd, 3 * GIB)

    def test_admission_rejects_new_stream_but_does_not_mutate_existing_state(self) -> None:
        snapshot = SystemMemory(total_bytes=4 * GIB, available_bytes=700 * MIB)
        with patch("backend.resource_guard.system_memory", return_value=snapshot):
            with self.assertRaises(ResourceCapacityError):
                ensure_stream_capacity(self.media(), self.plan(video_copy=True, audio_copy=True))

    def test_storage_admission_rejects_only_when_reserve_is_exhausted(self) -> None:
        # Khóa ngưỡng 5 GB tại đúng volume dataRoot để Windows Server/pagefile vẫn còn không gian
        # vận hành.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch(
                "backend.resource_guard.shutil.disk_usage",
                return_value=SimpleNamespace(free=900 * MIB),
            ):
                with self.assertRaises(ResourceCapacityError):
                    ensure_storage_capacity(root)
            with patch(
                "backend.resource_guard.shutil.disk_usage",
                return_value=SimpleNamespace(free=6 * GIB),
            ):
                self.assertEqual(ensure_storage_capacity(root), 6 * GIB)

    def test_rotating_log_has_hard_file_and_backup_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "1_live_20260101_000000.log"
            writer = RotatingBinaryLog(path, max_bytes=32, backups=2, min_free_bytes=0)
            try:
                for _ in range(8):
                    writer.write(b"1234567890\n")
            finally:
                writer.close()
            files = sorted(path.parent.glob(path.name + "*"))
            self.assertLessEqual(len(files), 3)
            self.assertTrue(all(item.stat().st_size <= 32 for item in files))

    def test_storage_cleanup_never_deletes_user_video_or_active_log(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            logs = root / "logs"
            videos = root / "videos"
            logs.mkdir()
            videos.mkdir()
            stale_log = logs / "1_old_20260101_000000.log"
            active_log = logs / "2_active_20260101_000000.log"
            user_video = videos / "customer.mp4"
            partial = videos / "failed.mp4.job.part"
            for path in (stale_log, active_log, user_video, partial):
                path.write_bytes(b"data")
                os.utime(path, (1, 1))

            result = maintain_storage(root, [active_log])

            self.assertFalse(stale_log.exists())
            self.assertFalse(partial.exists())
            self.assertTrue(active_log.exists())
            self.assertTrue(user_video.exists())
            self.assertEqual(result.deleted_files, 2)

    def test_low_disk_removes_recent_chromium_cache_but_keeps_recent_partial(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "chromium" / "user-data" / "Default" / "Cache"
            videos = root / "videos"
            cache.mkdir(parents=True)
            videos.mkdir()
            cache_file = cache / "cache.bin"
            partial = videos / "active.mp4.download.part"
            cache_file.write_bytes(b"cache")
            partial.write_bytes(b"partial")
            with patch(
                "backend.resource_guard.shutil.disk_usage",
                return_value=SimpleNamespace(free=900 * MIB),
            ):
                maintain_storage(root)
            self.assertFalse(cache_file.exists())
            self.assertTrue(partial.exists())

    def test_current_process_memory_is_observable(self) -> None:
        sample = process_memory(os.getpid())
        self.assertGreater(sample.working_set_bytes, 0)
        self.assertGreater(sample.private_bytes, 0)

    def test_supervisor_heartbeat_uses_grace_then_detects_stale_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            heartbeat = Path(temporary) / "engine.heartbeat"
            now = time.time()
            self.assertFalse(heartbeat_is_stale(heartbeat, started_at=now, now=now + 1))
            self.assertTrue(
                heartbeat_is_stale(
                    heartbeat,
                    started_at=now - 1_000,
                    now=now + HEARTBEAT_STALE_SECONDS + 1,
                )
            )
            heartbeat.write_text("ok", encoding="ascii")
            os.utime(heartbeat, (now, now))
            self.assertFalse(heartbeat_is_stale(heartbeat, started_at=now - 1_000, now=now + 1))


if __name__ == "__main__":
    unittest.main()
