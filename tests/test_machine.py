"""The machine window: figures, log file and window behaviour."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide2.QtCore import QSize

from streamnexa_ui import machine
from streamnexa_ui.app import MainWindow
from streamnexa_ui.machine import FfmpegUse, MachineLog, MachineMonitor, MachineSampler, Sample, log_line, warnings
from streamnexa_ui.monitor import MachineWindow, beside, dashboard, live_state
from streamnexa_ui.runtime import RuntimePaths
from tests.test_qt_ui import APP, ROOT, FakeBridge


class FakeProbe:
    def __init__(self) -> None:
        self.core_rows = [(0, 0), (0, 0)]
        self.net, self.segments = (7, 0, 0), (0, 0)
        self.names = {10: "ffmpeg.exe", 11: "chrome.exe"}
        self.uses = {10: ((1.0, 0.0), 20 * machine.MB), 11: ((1.0, 0.0), None)}
        self.thread_uses = {100: (1.0, 0.0), 101: (1.0, 0.0)}

    memory = lambda self: (8 * machine.GB, 6 * machine.GB)
    cores = lambda self: list(self.core_rows)
    network = lambda self: self.net
    tcp = lambda self: self.segments
    processes = lambda self: dict(self.names)
    process_use = lambda self, pid, memory=False: self.uses[pid]
    threads = lambda self, owners: [(10, 100), (10, 101)]
    thread_use = lambda self, tid: self.thread_uses[tid]


class SamplerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 0.0
        self.probe = FakeProbe()
        self.sampler = MachineSampler(ROOT, self.probe, lambda: self.now)

    def test_rates_between_two_readings(self) -> None:
        self.probe.segments = (2 ** 32 - 100, 0)
        first = self.sampler.sample()
        self.assertIsNone(first.cpu)  # nothing to compare with yet
        self.assertEqual(first.memory_free, 6 * machine.GB)
        self.now = 2.0
        self.probe.core_rows = [(100, 400), (400, 400)]
        self.probe.net = (7, 5_000_000, 250_000)
        self.probe.segments = (880, 20)  # the 32-bit counter wrapped: 980 segments, 20 sent again
        self.probe.uses = {10: ((1.0, 1.0), 20 * machine.MB), 11: ((1.0, 0.4), None)}
        self.probe.thread_uses = {100: (1.0, 0.9), 101: (1.0, 0.1)}
        sample = self.sampler.sample()
        self.assertEqual([round(core) for core in sample.cores], [75, 0])
        self.assertAlmostEqual(sample.cpu, 37.5)
        self.assertAlmostEqual(sample.send_mbps, 20.0)
        self.assertAlmostEqual(sample.receive_mbps, 1.0)
        self.assertAlmostEqual(sample.segments, 490)
        self.assertAlmostEqual(sample.retransmit, 2.0)
        self.assertEqual((sample.ffmpeg[0].pid, round(sample.ffmpeg[0].cpu), round(sample.ffmpeg[0].busiest_thread),
                          sample.ffmpeg[0].memory_mb), (10, 50, 45, 20))
        self.assertEqual([(name, round(load)) for name, load in sample.top], [("ffmpeg", 25), ("chrome", 10)])

    def test_reused_pid_and_changed_adapter_give_no_false_figure(self) -> None:
        self.sampler.sample()
        self.now = 2.0
        self.probe.net = (9, 10 ** 12, 10 ** 12)
        self.probe.uses[10] = ((5.0, 500.0), None)
        sample = self.sampler.sample()
        self.assertIsNone(sample.send_mbps)
        self.assertIsNone(sample.ffmpeg[0].cpu)

    def test_one_unreadable_figure_does_not_hide_the_others(self) -> None:
        def broken(*_args):
            raise OSError("denied")
        self.probe.network = self.probe.tcp = self.probe.memory = broken
        self.sampler.sample()
        self.now, self.probe.core_rows = 2.0, [(0, 100), (0, 100)]
        sample = self.sampler.sample()
        self.assertEqual((sample.cpu, sample.send_mbps, sample.memory_free, sample.segments), (100.0, None, None, None))
        self.assertIn("gui=?", log_line(sample, []))
        self.assertIn("CPU máy gần đầy", warnings(sample, []))
        dashboard(sample, [])

    @unittest.skipUnless(os.name == "nt", "Windows figures")
    def test_real_machine(self) -> None:
        sampler = MachineSampler(ROOT)
        sampler.sample()
        time.sleep(0.4)
        sample = sampler.sample()
        self.assertEqual(len(sample.cores), os.cpu_count())
        self.assertTrue(all(0 <= core <= 100 for core in sample.cores))
        self.assertGreater(sample.memory_total, sample.memory_free)
        self.assertGreater(sample.disk_free, 0)
        self.assertIsNotNone(sample.segments)
        self.assertGreaterEqual(len(machine.machine_facts(sampler.probe)), 2)


class LogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-machine-")
        self.folder = Path(self.temporary.name) / "logs"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_one_file_per_day_with_facts_and_two_weeks_kept(self) -> None:
        self.folder.mkdir()
        start = datetime(2026, 12, 24, 23, 59, 50)
        for days in range(1, 20):
            (self.folder / f"thong-so-may_{start - timedelta(days=days):%Y%m%d}.log").write_text("old", encoding="utf-8")
        other = self.folder / "engine-daemon.log"
        other.write_text("engine", encoding="utf-8")
        log = MachineLog(self.folder, ["Windows Server 2012 R2", "KVM"])
        for seconds in (0, 5, 20):
            sample = Sample(start + timedelta(seconds=seconds))
            log.write(sample, log_line(sample, []))
        today = (self.folder / "thong-so-may_20261224.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(today[:2], ["# Windows Server 2012 R2", "# KVM"])
        self.assertEqual(len(today), 4)
        self.assertEqual(len((self.folder / "thong-so-may_20261225.log").read_text(encoding="utf-8").splitlines()), 3)
        self.assertEqual(len(list(self.folder.glob("thong-so-may_*.log"))), 14)
        self.assertTrue(other.exists())

    def test_write_error_is_reported_and_recovers(self) -> None:
        self.folder.parent.mkdir(exist_ok=True)
        self.folder.write_text("a file where the folder should be", encoding="utf-8")
        log = MachineLog(self.folder, ["facts"])
        log.write(Sample(datetime.now()), "one")
        self.assertTrue(log.error)
        self.folder.unlink()
        log.write(Sample(datetime.now()), "two")
        self.assertEqual(log.error, "")
        self.assertEqual(next(self.folder.glob("*.log")).read_text(encoding="utf-8"), "# facts\ntwo\n")

    def test_record_is_one_line_with_the_live_speeds(self) -> None:
        sample = Sample(datetime(2026, 12, 24, 18, 40), cpu=91, cores=[91], segments=500, retransmit=3.0, ping_failed=True,
                        ffmpeg=[FfmpegUse(5, 97, 95, 20)])
        line = log_line(sample, [{"name": "Lò sưởi\n4K", "speed": 0.887, "lag": 31.4, "slow": True, "mbps": 20.55}])
        self.assertNotIn("\n", line)
        for text in ("2026-12-24 18:40:00", "live[Lò sưởi 4K]=0.89x cham 31s video 20.6Mbps", "ffmpeg[5]=cpu 97% luong 95%",
                     "youtube=loi", "FFmpeg dùng hết một nhân CPU", "Mạng mất gói nhiều", "1 live phát chậm"):
            self.assertIn(text, line)


class MonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-machine-")
        self.data = Path(self.temporary.name)
        self.paths = RuntimePaths(ROOT, self.data, 39876, False)
        self.fast = patch.multiple(machine, SAMPLE_SECONDS=0.05, LOG_IDLE_SECONDS=0.1, LOG_BUSY_SECONDS=0.1)
        self.fast.start()

    def tearDown(self) -> None:
        self.fast.stop()
        self.temporary.cleanup()

    def wait(self, predicate, label: str) -> None:
        deadline = time.monotonic() + 10
        while not predicate():
            APP.processEvents()
            if time.monotonic() > deadline:
                self.fail(f"timeout: {label}")
            time.sleep(0.02)

    def test_a_failed_reading_does_not_end_the_monitor(self) -> None:
        results = iter([Sample(datetime.now()), RuntimeError("once"), *[Sample(datetime.now()) for _ in range(500)]])

        def sample():
            value = next(results)
            if isinstance(value, Exception):
                raise value
            return value
        monitor = MachineMonitor(self.data, network=False, sampler=SimpleNamespace(sample=sample))
        monitor.start()
        try:
            self.wait(lambda: monitor.latest and monitor.latest[0] >= 4, "samples after the error")
            self.assertEqual(monitor.failure, "")
        finally:
            monitor.stop()
        self.assertFalse(monitor.threads[0].is_alive())

    def test_window_lives_with_the_app(self) -> None:
        main = MainWindow(FakeBridge(), self.paths)
        window = MachineWindow(self.paths, main.machine_lives, network=False)
        main.machine = window
        try:
            main.show()
            window.start()
            main.set_streams({"streams": [{"id": 1, "name": "Đêm <b>Noel</b>", "video": "C:/a.mp4", "streamKey": "SECRET-KEY-1",
                                           "startAt": "01-12-2026 10:00:00", "duration": "01:00:00", "status": "Live",
                                           "speed": 0.9, "lagMs": 5000, "slow": True},
                                          {"id": 2, "name": "Chờ", "video": "C:/a.mp4", "startAt": "01-12-2026 10:00:00",
                                           "duration": "01:00:00", "status": "Ready"}]})
            self.wait(lambda: window.shown and any("Noel" in line for line in window.monitor.records), "a record with the live")
            self.wait(lambda: "Noel" in window.screen.text(), "the live on screen")
            self.assertIn("&lt;b&gt;Noel", window.screen.text())  # a name is text, never markup
            self.assertNotIn("Chờ", window.screen.text())
            window.close()  # closing it hides it only
            count = len(window.monitor.records)
            self.wait(lambda: len(window.monitor.records) > count, "logging while hidden")
            main.machine_button.click()
            self.assertTrue(window.isVisible())
            window.copy_log()
            self.assertIn("Noel", APP.clipboard().text())
        finally:
            main.close()
        self.assertFalse(window.isVisible())
        self.assertFalse(window.monitor.threads[0].is_alive())
        written = "".join(path.read_text(encoding="utf-8") for path in (self.data / "logs").glob("thong-so-may_*.log"))
        self.assertIn("Noel", written)
        self.assertNotIn("SECRET-KEY-1", written)
        window.deleteLater()
        main.deleteLater()

    def test_words_for_every_live_state(self) -> None:
        for speed, lag, status, words in ((1.0, 0.4, "Live", "mượt"), (0.96, 1.0, "Live", "mượt"), (0.94, 1.0, "Live", "hơi chậm"), (0.96, 3.0, "Live", "chậm 3s"), (0.88, 31.4, "Live", "chậm 31s"),
                                          (1.08, 12, "Live", "đang đuổi kịp, còn 12s"), (1.0, 12, "Live", "trễ 12s"), (0.0, 8, "Live", "đang đứng, chậm 8s"),
                                          (None, 0, "Live", "đang đo…"), (None, 0, "Retrying", "mất mạng, đang nối lại")):
            self.assertEqual(live_state({"speed": speed, "lag": lag, "status": status})[0], words)

    def test_speed_redraws_with_every_report_and_the_log_is_hidden(self) -> None:
        main = MainWindow(FakeBridge(), self.paths)
        window = MachineWindow(self.paths, main.machine_lives, network=False)
        main.machine = window
        live = {"id": 1, "name": "Praha", "video": "C:/a.mp4", "startAt": "01-12-2026 10:00:00", "duration": "01:00:00", "status": "Live", "speed": 0.5, "lagMs": 9000}
        try:
            window.start()
            self.wait(lambda: window.shown, "first sample")
            self.assertLess(window.screen.text().index("LIVE ("), window.screen.text().index("CPU"), "lives come first")
            window.monitor.stop()  # no new machine figures from here on: only the engine's reports
            for speed, lag, shown in ((1.0, 200, "1,00x"), (0.89, 31_000, "0,89x"), (0.0, 40_000, "0,00x")):
                main.set_streams({"streams": [{**live, "speedNow": speed, "lagNowMs": lag}]})
                window.refresh()
                self.assertIn(shown, window.screen.text())
            self.assertIn("1 live phát chậm", window.screen.text())  # never "Máy đang ổn" beside a slow live
            APP.processEvents()
            self.assertFalse(window.history.isVisible())
            self.assertFalse(window.caption.isVisible())
            small = window.height()
            window.log_button.click()
            APP.processEvents()
            self.assertTrue(window.history.isVisible())
            self.assertGreater(window.height(), small)
            self.assertEqual(window.log_button.text(), "Ẩn log")
            window.log_button.click()
            APP.processEvents()
            self.assertEqual((window.history.isVisible(), window.height()), (False, small))
            self.assertGreaterEqual(window.screen.height(), window.screen.heightForWidth(window.screen.width()) if window.screen.hasHeightForWidth() else window.screen.sizeHint().height())
            # The only way to the logs since the log page is gone: visible without unfolding anything.
            self.assertTrue(window.folder_button.isVisible())
            with patch("streamnexa_ui.monitor.QDesktopServices.openUrl") as opened:
                window.folder_button.click()
            self.assertEqual(Path(opened.call_args[0][0].toLocalFile()), window.paths.data / "logs")
            self.assertTrue((window.paths.data / "logs").is_dir())
            window.monitor.log.error = "ổ đĩa đầy"
            window.refresh()
            self.assertIn("Không ghi được log", window.caption.text())
            self.assertFalse(window.caption.isHidden(), "a log problem shows even while the log is hidden")
        finally:
            main.close()
            window.deleteLater()
            main.deleteLater()

    def test_placement_beside_the_app(self) -> None:
        self.assertEqual(beside(QSize(1280, 760), 1920), (1280, 116, 1404))
        self.assertEqual(beside(QSize(1280, 760), 1536), (1128, 0, 1136))  # the app gives way, never below its minimum
        width, left, monitor = beside(QSize(1280, 760), 1366)  # too small for both: stay on the screen
        self.assertEqual((width, left, monitor), (1120, 0, 966))

    def test_dashboard_with_everything_or_nothing(self) -> None:
        dashboard(Sample(datetime.now()), [])
        full = Sample(datetime.now(), 97, [97] * 64, 8 * machine.GB, machine.GB, 60, 1, 5000, 4, 5 * machine.GB, 20, False,
                      [FfmpegUse(pid, None, None, None) for pid in range(12)], [("x" * 80, 90)])
        text = dashboard(full, [{"name": "n" * 60, "speed": None, "lag": 0, "slow": False, "mbps": None}] * 12)
        self.assertIn("2 live khác", text)  # ten are listed


if __name__ == "__main__":
    unittest.main()
