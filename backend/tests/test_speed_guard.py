"""Speed protection layers 2-4, driven with a synthetic clock (no FFmpeg, no network)."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from backend import speed_guard
from backend.models import RuntimeStream, StreamConfig
from backend.speed_guard import SpeedGuardMixin


class FakeProcess:
    returncode = None


class Host(SpeedGuardMixin):
    def __init__(self, mode: str = "auto", capacity: float | None = None) -> None:
        self.streams: dict[int, RuntimeStream] = {}
        self.settings = SimpleNamespace(speed_guard=mode, upload_mbps=capacity)
        self.resource_alerts: set[str] = set()
        self.closing = False
        self.logs: list[dict] = []
        self.live_lines: list[tuple[str, str, str]] = []
        self.terminated: list[RuntimeStream] = []
        self.kbps = 0
        self.last_slow_reconnect_at = 0.0
        self.uplink_alerted = False

    def upload_kbps(self, *, exclude=None) -> int:
        return self.kbps

    async def _log(self, message: str, *, level: str = "INFO", category: str = "operations", kind: str = "",
                   stream=None) -> None:
        self.logs.append({"message": message, "level": level, "category": category, "kind": kind})

    def _live_line(self, stream, level: str, message: str) -> None:
        self.live_lines.append((stream.config.name, level, message))

    async def _terminate_process(self, process) -> None:
        stream = next(item for item in self.streams.values() if item.process is process)
        self.terminated.append(stream)

    def add(self, name: str, *, target_seconds: float | None = None, backup: bool = False) -> RuntimeStream:
        config = StreamConfig(name, "video.mp4", "key-0001", False, "01-01-2030 00:00:00",
                              "01:00:00" if target_seconds else "00:00:00", target_seconds is None, "Copy", "20M",
                              backup_ingest=backup)
        stream = RuntimeStream(id=len(self.streams) + 1, config=config, status="Live", process=FakeProcess())
        stream.attempt_media_origin_at = 0.0
        stream.attempt_media_origin_us = 0
        stream.session_target_media_us = int(target_seconds * 1_000_000) if target_seconds else None
        self.streams[stream.id] = stream
        return stream

    def kinds(self) -> list[str]:
        return [entry["kind"] for entry in self.logs]


def at(now: float, stream: RuntimeStream, debt: float) -> None:
    """Media sent so that the stream is `debt` seconds behind real time at `now`."""
    stream.last_output_us = round(max(0.0, now - debt) * 1_000_000)


async def run(host: Host, start: float, end: float, debt_of, step: float = 10.0, cpu: float | None = 20.0) -> None:
    now = start
    while now <= end:
        for stream in host.streams.values():
            at(now, stream, debt_of(stream, now))
        await host._evaluate_speed(cpu, now)
        now += step


class SpeedGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_stall_repaid_by_catch_up_is_never_reported(self) -> None:
        host = Host()
        stream = host.add("A", target_seconds=3600)
        # 20 s stall at 100-120 s, then layer 1 repays it at +0.1 s per second.
        def debt(_s, now):
            if now < 100:
                return 0.5
            if now < 120:
                return 0.5 + (now - 100)
            return max(0.5, 20.5 - (now - 120) * 0.1)
        await run(host, 0, 600, debt)
        self.assertNotIn("slow_reconnect", host.kinds())
        self.assertEqual(host.terminated, [])

    async def test_no_judgement_during_warm_up(self) -> None:
        host = Host()
        host.add("A", target_seconds=3600)
        await run(host, 0, 80, lambda _s, now: now * 0.5)
        self.assertEqual(host.logs, [])

    async def test_isolated_slow_connection_reports_once_then_reconnects_once(self) -> None:
        host = Host()
        slow = host.add("A", target_seconds=7200)
        healthy = host.add("B", target_seconds=7200)
        def debt(stream, now):
            return 0.3 if stream is healthy else max(0.0, (now - 90) * 0.25)
        await run(host, 0, 600, debt)
        self.assertEqual(host.kinds().count("slow"), 1)
        self.assertEqual(host.kinds().count("slow_reconnect"), 1)  # cooldown blocks a second one in 10 min
        self.assertEqual(host.terminated, [slow])
        self.assertTrue(slow.slow_reconnect_requested)
        self.assertIn("kết nối riêng", host.logs[0]["message"])

    async def test_whole_uplink_slow_warns_once_and_never_reconnects(self) -> None:
        host = Host()
        streams = [host.add(name, target_seconds=7200) for name in "ABC"]
        await run(host, 0, 900, lambda _s, now: max(0.0, (now - 90) * 0.2))
        self.assertEqual(host.kinds(), ["uplink"])
        self.assertEqual(host.terminated, [])
        self.assertTrue(all(stream.slow_alerted for stream in streams))
        # The link recovers: one all-clear, no per-stream noise.
        await run(host, 910, 960, lambda _s, now: 0.2)
        self.assertEqual(host.kinds(), ["uplink", "uplink_ok"])

    async def test_uplink_alert_does_not_flap_while_lives_are_still_behind(self) -> None:
        host = Host()
        for name in "AB":
            host.add(name, target_seconds=7200)
        await run(host, 0, 300, lambda _s, now: max(0.0, (now - 90) * 0.2))
        # Congestion eases for a while: the debt stops growing but is still ~40 s.
        await run(host, 310, 400, lambda _s, now: 42.0)
        await run(host, 410, 500, lambda _s, now: 42.0 + (now - 410) * 0.2)
        self.assertEqual(host.kinds(), ["uplink"])
        await run(host, 510, 560, lambda _s, now: 0.5)
        self.assertEqual(host.kinds(), ["uplink", "uplink_ok"])

    async def test_declared_capacity_exceeded_is_an_uplink_problem(self) -> None:
        host = Host(capacity=10)
        host.kbps = 14_000
        host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        await run(host, 0, 600, lambda s, now: max(0.0, (now - 90) * 0.3) if s.id == 1 else 0.2)
        self.assertEqual(host.kinds()[0], "uplink")
        self.assertEqual(host.terminated, [])

    async def test_busy_machine_is_reported_but_not_reconnected(self) -> None:
        host = Host()
        host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        await run(host, 0, 600, lambda s, now: max(0.0, (now - 90) * 0.3) if s.id == 1 else 0.2, cpu=97.0)
        self.assertEqual(host.kinds(), ["slow"])
        self.assertIn("CPU", host.logs[0]["message"])
        self.assertEqual(host.terminated, [])

    async def test_warn_mode_reports_only_and_off_mode_is_silent(self) -> None:
        for mode, expected in (("warn", ["slow"]), ("off", [])):
            host = Host(mode)
            host.add("A", target_seconds=7200)
            host.add("B", target_seconds=7200)
            await run(host, 0, 600, lambda s, now: max(0.0, (now - 90) * 0.3) if s.id == 1 else 0.2)
            self.assertEqual(host.kinds(), expected, mode)
            self.assertEqual(host.terminated, [], mode)

    async def test_no_reconnect_close_to_the_end_or_the_hard_cap(self) -> None:
        host = Host()
        stream = host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        stream.session_media_sent_us = 7200_000_000 - 120_000_000  # two minutes left
        await run(host, 0, 600, lambda s, now: max(0.0, (now - 90) * 0.3) if s is stream else 0.2)
        self.assertEqual(host.terminated, [])
        host2 = Host()
        capped = host2.add("A", target_seconds=7200)
        host2.add("B", target_seconds=7200)
        capped.hard_end_at = datetime.now() + timedelta(seconds=60)
        await run(host2, 0, 600, lambda s, now: max(0.0, (now - 90) * 0.3) if s is capped else 0.2)
        self.assertEqual(host2.terminated, [])

    async def test_backup_ingest_after_repeated_reconnects_then_budget_pause(self) -> None:
        host = Host()
        stream = host.add("A", target_seconds=86_400, backup=True)
        host.add("B", target_seconds=86_400)
        original = (speed_guard.RECONNECT_COOLDOWN_SECONDS,)
        speed_guard.RECONNECT_COOLDOWN_SECONDS = 200.0
        try:
            # Debt keeps growing across reconnects (simulated by never resetting the origin).
            await run(host, 0, 1500, lambda s, now: max(0.0, (now - 90) * 0.3) if s is stream else 0.2)
        finally:
            (speed_guard.RECONNECT_COOLDOWN_SECONDS,) = original
        self.assertEqual(host.kinds().count("slow_reconnect"), 3)
        third = [entry for entry in host.logs if entry["kind"] == "slow_reconnect"][2]
        self.assertIn("server dự phòng", third["message"])
        self.assertTrue(stream.ingest_backup_active)
        self.assertEqual(host.kinds().count("slow_exhausted"), 1)
        self.assertGreater(stream.slow_guard_paused_until, 1500)

    async def test_one_reconnect_at_a_time_per_machine(self) -> None:
        host = Host()
        first = host.add("A", target_seconds=7200)
        second = host.add("B", target_seconds=7200)
        for _ in range(3):
            host.add("healthy", target_seconds=7200)
        await run(host, 0, 300, lambda s, now: max(0.0, (now - 90) * 0.3) if s in (first, second) else 0.2)
        self.assertEqual(len(host.terminated), 1)  # never two in the same minute
        await run(host, 310, 340, lambda s, now: max(0.0, (now - 90) * 0.3) if s in (first, second) else 0.2)
        self.assertEqual(sorted(stream.id for stream in host.terminated), [first.id, second.id])

    async def test_recovered_message_when_debt_is_repaid(self) -> None:
        host = Host("warn")
        stream = host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        await run(host, 0, 200, lambda s, now: max(0.0, (now - 90) * 0.3) if s is stream else 0.2)
        await run(host, 210, 260, lambda s, now: 1.0 if s is stream else 0.2)
        self.assertEqual(host.kinds(), ["slow", "slow_recovered"])
        self.assertFalse(stream.slow_alerted)

    async def test_reconnect_waits_until_the_debt_was_significant_for_the_whole_window(self) -> None:
        host = Host()
        stream = host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        slope = lambda s, now: max(0.0, (now - 90) * 0.45) if s is stream else 0.2  # a link at ~55 %
        crossed = 90 + speed_guard.SLOW_DEBT_SECONDS / 0.45
        await run(host, 0, crossed + speed_guard.STUCK_WINDOW_SECONDS - 10, slope)
        self.assertEqual(host.terminated, [])
        await run(host, crossed + speed_guard.STUCK_WINDOW_SECONDS, crossed + speed_guard.STUCK_WINDOW_SECONDS + 20, slope)
        self.assertEqual(host.terminated, [stream])

    async def test_shared_slowdown_starting_one_tick_apart_is_one_uplink_alert(self) -> None:
        host = Host()
        first = host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        await run(host, 0, 400, lambda s, now: max(0.0, (now - (90 if s is first else 100)) * 0.3))
        self.assertEqual(host.kinds(), ["uplink"])

    async def test_live_joining_a_shared_slowdown_gets_no_contradictory_cause(self) -> None:
        # VPS log 2026-12-24: two lives at 0.89x raised the shared alert; the third (0.94x) was then told
        # its own connection was at fault and that the app would reconnect, which it never did.
        host = Host()
        third = host.add("C", target_seconds=7200)
        for name in "AB":
            host.add(name, target_seconds=7200)
        await run(host, 0, 700, lambda s, now: max(0.0, (now - 90) * (0.06 if s is third else 0.113)))
        self.assertEqual(host.kinds(), ["uplink"])
        self.assertEqual(host.terminated, [])
        self.assertNotIn("Đường upload của máy không đủ", host.logs[0]["message"])
        self.assertIn("bitrate", host.logs[0]["message"])

    async def test_large_debt_being_repaid_is_not_a_new_slowdown(self) -> None:
        host = Host()
        stream = host.add("A", target_seconds=7200)
        host.add("B", target_seconds=7200)
        # A 40 s link outage builds debt (reported once), then catch-up repays 0.1 s per second:
        # the shrinking debt is neither a new slowdown nor a reason to reconnect.
        def debt(s, now):
            if s is not stream or now < 100:
                return 0.2
            if now < 140:
                return now - 100
            return max(0.2, 40 - (now - 140) * 0.1)
        await run(host, 0, 600, debt)
        self.assertEqual(host.kinds(), ["slow", "slow_recovered"])
        self.assertEqual(host.terminated, [])

    def test_cpu_sampler_reports_a_percentage_on_windows(self) -> None:
        sampler = speed_guard.CpuSampler()
        self.assertIsNone(sampler.percent())
        value = sampler.percent()
        self.assertTrue(value is None or 0.0 <= value <= 100.0)


if __name__ == "__main__":
    unittest.main()
