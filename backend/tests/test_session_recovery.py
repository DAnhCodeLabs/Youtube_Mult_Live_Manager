from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.config_store import ConfigStore
from backend.manager import StreamManager
from backend.models import StreamConfig, format_start_at
from backend.session_store import SessionStore


class SessionStoreTests(unittest.TestCase):
    def test_atomic_round_trip_and_backup_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "runtime-state.json")
            store = SessionStore(path)
            first = {"stream-a": {"desired": "armed", "targetStart": "2026-08-24T01:00:00"}}
            second = {"stream-a": {"desired": "running", "plannedEnd": None}}
            store.save(first)
            store.save(second)
            self.assertEqual(store.load(), second)
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(store.load(), first)
            store.save(first)
            path.write_text("{broken-again", encoding="utf-8")
            self.assertEqual(store.load(), first)
            self.assertFalse(any(path.parent.glob("*.tmp")))


class SessionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.video = self.root / "video.mp4"
        self.video.write_bytes(b"fixture")
        self.config_store = ConfigStore(self.root / "streams.json")
        self.session_store = SessionStore(self.root / "runtime-state.json")
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.emit = emit
        self.manager: StreamManager | None = None

    async def asyncTearDown(self) -> None:
        if self.manager is not None:
            await self.manager.close(preserve_sessions=True)
        self.temporary.cleanup()

    def save_config(self, uid: str, *, run247: bool = False, duration: str = "00:10:00") -> None:
        self.config_store.save([
            StreamConfig(
                "Recovery",
                str(self.video),
                "secret",
                True,
                format_start_at(datetime.now() + timedelta(minutes=1)),
                duration,
                run247,
                "Copy",
                "2500k",
                uid,
            )
        ])

    async def make_manager(self) -> StreamManager:
        manager = StreamManager(
            self.config_store,
            Path(sys.executable),
            self.root / "logs",
            self.emit,
            self.session_store,
        )
        self.manager = manager
        return manager

    async def test_future_armed_schedule_is_restored_without_auto_starting_early(self) -> None:
        uid = "armed-stream"
        self.save_config(uid)
        target = datetime.now() + timedelta(minutes=5)
        end = target + timedelta(minutes=10)
        self.session_store.save({uid: {
            "desired": "armed",
            "targetStart": target.isoformat(),
            "plannedEnd": end.isoformat(),
        }})
        manager = await self.make_manager()
        await manager.initialize()
        runtime = manager.streams[1]
        self.assertEqual(runtime.status, "Waiting")
        self.assertEqual(runtime.target_start, target)
        self.assertEqual(runtime.planned_end_at, end)
        self.assertIsNone(runtime.process)

    async def test_running_247_session_requests_immediate_recovery(self) -> None:
        uid = "always-live"
        self.save_config(uid, run247=True)
        self.session_store.save({uid: {"desired": "running", "targetStart": None, "plannedEnd": None}})
        manager = await self.make_manager()
        with patch.object(manager, "_recover_stream", new=AsyncMock()) as recover:
            await manager.initialize()
            recover.assert_awaited_once_with(manager.streams[1])

    async def test_legacy_timed_recovery_preserves_absolute_wall_deadline(self) -> None:
        uid = "timed-live"
        self.save_config(uid, duration="02:00:00.000")
        planned_end = datetime.now() + timedelta(seconds=30)
        self.session_store.save({uid: {
            "desired": "running",
            "targetStart": None,
            "plannedEnd": planned_end.isoformat(),
        }})
        manager = await self.make_manager()
        with patch.object(manager, "_recover_stream", new=AsyncMock()):
            await manager.initialize()
            runtime = manager.streams[1]
            self.assertEqual(runtime.session_target_media_us, 7_200_000_000)
            self.assertEqual(runtime.session_media_sent_us, 0)
            self.assertEqual(runtime.planned_end_at, planned_end)
            self.assertEqual(runtime.hard_end_at, planned_end + timedelta(seconds=1800))  # recovery budget
            self.assertIsNone(runtime.planned_end_monotonic)

    async def test_time_the_engine_was_off_counts_as_interruption(self) -> None:
        # A ten-minute power loss used to be reported as the two seconds the reconnect took.
        uid = "power-loss"
        self.save_config(uid, run247=True)
        now = datetime.now()
        base = {"desired": "running", "sessionStartedAt": (now - timedelta(hours=1)).isoformat()}
        for updated, expected in ((now - timedelta(minutes=10), 600), ("damaged", None)):
            text = updated if isinstance(updated, str) else updated.isoformat()
            self.session_store.save({uid: {**base, "updatedAt": text}})
            manager = await self.make_manager()
            with patch.object(manager, "_launch", new=AsyncMock()):
                await manager.initialize()
            off = manager.streams[1].downtime_ms(time.monotonic()) / 1_000
            self.assertAlmostEqual(off, expected or 0, delta=2)
            await manager.close(preserve_sessions=True)

    async def test_slow_airtime_survives_a_restart(self) -> None:
        uid = "slow-live"
        self.save_config(uid, duration="01:00:00.000")
        base = {"desired": "running", "targetStart": None, "plannedEnd": (datetime.now() + timedelta(minutes=5)).isoformat(),
                "requestedMediaUs": 3_600_000_000, "targetMediaUs": 3_600_000_000, "mediaSentUs": 3_000_000_000}
        for stored, expected in ((70_000_000, 70_000_000), (None, 0), ("x", 0), (-5, 0)):  # older/damaged files count nothing
            self.session_store.save({uid: {**base, "slowAirtimeUs": stored}})
            manager = await self.make_manager()
            with patch.object(manager, "_recover_stream", new=AsyncMock()):
                await manager.initialize()
                runtime = manager.streams[1]
                self.assertEqual(runtime.slow_airtime_us, expected)
                runtime.attempt_lag_us = 6_000_000  # the running attempt is behind when the machine loses power
                manager._persist_intent(runtime, "running", planned_end=runtime.planned_end_at)
                self.assertEqual(self.session_store.load()[uid]["slowAirtimeUs"], expected + 6_000_000)
                runtime.attempt_lag_us = 900_000  # ordinary jitter is not airtime
                self.assertEqual(runtime.on_air_us(), 3_000_000_000 + expected)
                await manager.close(preserve_sessions=True)

    async def test_expired_timed_session_is_not_restarted(self) -> None:
        uid = "expired-live"
        self.save_config(uid)
        self.session_store.save({uid: {
            "desired": "running",
            "targetStart": None,
            # Past the whole recovery budget (30 min): too late to make anything up.
            "plannedEnd": (datetime.now() - timedelta(seconds=1801)).isoformat(),
        }})
        manager = await self.make_manager()
        with patch.object(manager, "_recover_stream", new=AsyncMock()) as recover:
            await manager.initialize()
            recover.assert_not_awaited()
        self.assertEqual(manager.streams[1].status, "Ended")
        payload = json.loads((self.root / "runtime-state.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["sessions"], {})

    async def test_v2_media_checkpoint_does_not_extend_expired_wall_deadline(self) -> None:
        uid = "media-clock-live"
        self.save_config(uid, duration="00:10:00.000")
        self.session_store.save({uid: {
            "desired": "running",
            "sessionId": "durable-session",
            "targetStart": None,
            "plannedEnd": (datetime.now() - timedelta(minutes=31)).isoformat(),
            "requestedMediaUs": 600_000_000,
            "compensationUs": 18_000_000,
            "targetMediaUs": 618_000_000,
            "mediaSentUs": 120_000_000,
        }})
        manager = await self.make_manager()
        with patch.object(manager, "_recover_stream", new=AsyncMock()) as recover:
            await manager.initialize()
            recover.assert_not_awaited()
        runtime = manager.streams[1]
        self.assertEqual(runtime.session_target_media_us, 618_000_000)
        self.assertEqual(runtime.session_media_sent_us, 120_000_000)
        self.assertEqual(runtime.status, "Ended")

    async def test_power_loss_past_planned_end_still_makes_up_the_missing_media(self) -> None:
        # The VPS came back 5 minutes after the planned end with 8 of 10 minutes sent: the live must
        # resume and send the remaining 2 minutes (the recovery budget is 30 minutes).
        uid = "late-restart"
        self.save_config(uid, duration="00:10:00.000")
        self.session_store.save({uid: {
            "desired": "running",
            "sessionId": "durable-session",
            "targetStart": None,
            "plannedEnd": (datetime.now() - timedelta(minutes=5)).isoformat(),
            "requestedMediaUs": 600_000_000,
            "targetMediaUs": 600_000_000,
            "mediaSentUs": 480_000_000,
        }})
        manager = await self.make_manager()
        with patch.object(manager, "_recover_stream", new=AsyncMock()) as recover:
            await manager.initialize()
            recover.assert_awaited_once()
        runtime = manager.streams[1]
        self.assertEqual(runtime.session_media_sent_us, 480_000_000)
        self.assertEqual(runtime.session_target_media_us, 600_000_000)
        self.assertGreater(runtime.hard_end_at, datetime.now() + timedelta(minutes=20))


if __name__ == "__main__":
    unittest.main()
