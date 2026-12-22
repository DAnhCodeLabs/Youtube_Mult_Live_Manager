from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from backend.calibration_store import CalibrationError, CalibrationStore
from backend.config_store import ConfigStore
from backend.manager import StreamManager
from backend.models import StreamConfig


class CalibrationStoreTests(unittest.TestCase):
    def test_profile_is_secret_free_and_scoped_by_machine_and_stream_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "duration-calibration.json")
            first = CalibrationStore(path, machine_fingerprint="vps-a")
            first.record(
                "secret-stream-key",
                requested_ms=3_600_000,
                actual_ms=3_582_000,
                applied_compensation_ms=0,
                session_id="session-1",
            )
            self.assertEqual(first.compensation_us("secret-stream-key"), 18_000_000)
            self.assertEqual(first.compensation_us("other-key"), 0)
            self.assertNotIn("secret-stream-key", path.read_text(encoding="utf-8"))
            second_machine = CalibrationStore(path, machine_fingerprint="vps-b")
            self.assertEqual(second_machine.compensation_us("secret-stream-key"), 0)

    def test_residual_updates_existing_compensation_without_oscillation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = CalibrationStore(Path(directory, "duration-calibration.json"), machine_fingerprint="vps")
            store.mark_pending(
                "key",
                requested_ms=3_600_000,
                applied_compensation_ms=0,
                session_id="first",
            )
            first = store.record_pending("key", actual_ms=3_582_000)
            self.assertEqual(first["compensationMs"], 18_000)
            store.mark_pending(
                "key",
                requested_ms=3_600_000,
                applied_compensation_ms=18_000,
                session_id="second",
            )
            second = store.record_pending("key", actual_ms=3_600_000)
            self.assertEqual(second["compensationMs"], 18_000)
            self.assertFalse(second["eligible"])

    def test_outlier_is_rejected_and_pending_sample_remains_available(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = CalibrationStore(Path(directory, "duration-calibration.json"), machine_fingerprint="vps")
            store.mark_pending("key", requested_ms=3_600_000, applied_compensation_ms=0, session_id="bad")
            with self.assertRaises(CalibrationError) as raised:
                store.record_pending("key", actual_ms=3_000_000)
            self.assertEqual(raised.exception.code, "CALIBRATION_OUTLIER")
            self.assertTrue(store.summary("key")["eligible"])

    def test_atomic_backup_recovers_valid_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "duration-calibration.json")
            store = CalibrationStore(path, machine_fingerprint="vps")
            store.record("key", requested_ms=60_000, actual_ms=55_000, applied_compensation_ms=0, session_id="a")
            store.record("key", requested_ms=60_000, actual_ms=60_000, applied_compensation_ms=5_000, session_id="b")
            path.write_text("{broken", encoding="utf-8")
            recovered = CalibrationStore(path, machine_fingerprint="vps")
            self.assertGreaterEqual(recovered.summary("key")["sampleCount"], 1)
            self.assertIsInstance(json.loads(recovered.backup_path.read_text(encoding="utf-8")), dict)


class CalibrationManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_clean_completion_creates_durable_feedback_and_updates_next_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "video.mp4"
            video.write_bytes(b"fixture")
            events: list[tuple[str, dict]] = []

            async def emit(event: str, payload: dict) -> None:
                events.append((event, payload))

            calibration = CalibrationStore(root / "duration-calibration.json", machine_fingerprint="vps")
            manager = StreamManager(
                ConfigStore(root / "streams.json"),
                Path(sys.executable),
                root / "logs",
                emit,
                calibration_store=calibration,
            )
            runtime = manager._append(StreamConfig(
                "Live calibration", str(video), "stream-key", False, "01-01-2030 00:00:00",
                "01:00:00.000", False, "Copy", "2500k",
            ))
            runtime.status = "Live"
            runtime.session_id = "clean-session"
            runtime.requested_media_us = 3_600_000_000
            runtime.session_target_media_us = 3_600_000_000
            runtime.session_media_sent_us = 3_600_010_000
            await manager._complete_stream(runtime, reason="test")
            self.assertTrue(manager.calibration_status(runtime.id)["eligible"])
            result = await manager.record_calibration(runtime.id, "00:59:42.000")
            self.assertEqual(result["compensationMs"], 18_000)
            self.assertFalse(result["eligible"])
            self.assertTrue(any(event == "lifecycle" for event, _ in events))
            await manager.close()


if __name__ == "__main__":
    unittest.main()
