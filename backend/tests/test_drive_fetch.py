"""Playlist Drive links: fetched and checked while the list is edited (loopback Drive, real FFmpeg)."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend import drive_fetch
from backend.downloads import DriveDownloadManager
from backend.drive_fetch import DriveFetchQueue
from backend.engine import StreamingEngine
from backend.models import format_start_at
from backend.tests.drive_lab import DriveLab
from backend.tests.rtmp_lab import FFMPEG, FFPROBE, NO_WINDOW


def encode(path: Path, seconds: float, *, size: str = "640x360", pix_fmt: str = "yuv420p", extra: tuple = (),
           faststart: bool = True) -> None:
    subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", str(seconds),
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", pix_fmt, *extra, "-g", "30",
                    "-c:a", "aac", "-b:a", "128k", *(("-movflags", "+faststart") if faststart else ()),
                    str(path)], check=True, timeout=300, creationflags=NO_WINDOW)


@unittest.skipUnless(sys.platform == "win32" and FFMPEG.is_file() and FFPROBE.is_file(), "needs the project's FFmpeg on Windows")
class DriveFetchTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = tempfile.TemporaryDirectory(prefix="streamnexa-drive-fx-")
        root = Path(cls.fixtures.name)
        cls.good = root / "good.mp4"
        encode(cls.good, 3)
        cls.good_b = root / "good_b.mp4"
        encode(cls.good_b, 4)
        # Small and with its index at the end: nothing to see early, the full check must catch it.
        cls.bad_small = root / "bad_small.mp4"
        encode(cls.bad_small, 2, pix_fmt="yuv444p", faststart=False)
        # Large, index at the front: the header check must stop it long before the end.
        cls.bad_large = root / "bad_large.mp4"
        encode(cls.bad_large, 6, size="1920x1080", pix_fmt="yuv444p", extra=("-qp", "0"))
        cls.big = root / "big.mp4"
        encode(cls.big, 6, size="1920x1080", extra=("-qp", "0"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fixtures.cleanup()

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="streamnexa-drive-run-")
        self.root = Path(self.temp.name)
        self.videos = self.root / "videos"
        self.events: list[tuple[str, dict]] = []
        self.lab = DriveLab().__enter__()
        self.endpoint = patch.object(DriveDownloadManager, "endpoint", self.lab.endpoint)
        self.endpoint.start()
        self.delays = patch.object(drive_fetch, "RETRY_DELAYS_SECONDS", (0.2, 0.4, 0.6))
        self.delays.start()
        self.inspected: list[Path] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.engine = StreamingEngine(self.root / "streams.json", FFMPEG, self.root / "logs", emit)
        self.queue: DriveFetchQueue = self.engine.drive_fetch

    async def asyncTearDown(self) -> None:
        await self.queue.close()
        self.endpoint.stop()
        self.delays.stop()
        self.lab.__exit__(None, None, None)
        self.temp.cleanup()

    async def settle(self, ids: list[str], timeout: float = 60) -> dict[str, dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            items = {item["id"]: item for item in self.queue.snapshot(ids)}
            if all(items.get(i, {}).get("status") in {"ready", "error"} for i in ids):
                return items
            await asyncio.sleep(0.05)
        self.fail(f"items did not settle: {self.queue.snapshot(ids)}")

    def leftovers(self) -> list[str]:
        return sorted(path.name for path in self.videos.glob("*") if path.suffix in {".part", ".head"} or ".part" in path.name)

    async def test_links_download_in_parallel_and_are_checked_before_ready(self) -> None:
        urls = [self.lab.add("fileAAAAAAAAAA", path=self.good, name="Tập 1.mp4"),
                self.lab.add("fileBBBBBBBBBB", path=self.good_b, name="Tập 2.mp4")]
        created = (await self.engine.execute("drive-fetch-add", {"urls": urls}))["items"]
        self.assertTrue(all(item["status"] == "checking" for item in created))
        items = await self.settle([item["id"] for item in created])
        ready = [items[item["id"]] for item in created]
        self.assertEqual([item["status"] for item in ready], ["ready", "ready"])
        self.assertEqual([Path(item["path"]).name for item in ready], ["Tập 1.mp4", "Tập 2.mp4"])
        self.assertTrue(all(Path(item["path"]).parent == self.videos for item in ready))
        self.assertAlmostEqual(ready[0]["durationMs"], 3000, delta=150)
        self.assertEqual(ready[0]["media"]["videoCodec"], "h264")
        self.assertEqual(self.leftovers(), [])
        self.assertTrue(any(event == "drive-fetch-state" for event, _ in self.events))
        logs = [payload["message"] for event, payload in self.events if event == "log"]
        self.assertTrue(any("Đã tải và kiểm tra xong Tập 1.mp4" in message for message in logs))
        self.assertTrue(all(payload["level"] == "INFO" for event, payload in self.events if event == "log"))

    async def test_bad_links_fail_at_once_without_downloading(self) -> None:
        urls = ["https://example.com/video.mp4",
                "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp",
                self.lab.add("privateXXXXXXX", mode="html"),
                self.lab.add("notvideoXXXXXX", name="notes.txt")]
        started = time.monotonic()
        created = (await self.engine.execute("drive-fetch-add", {"urls": urls}))["items"]
        self.assertEqual([item["status"] for item in created[:2]], ["error", "error"])  # no network needed
        self.assertEqual(created[0]["code"], "DRIVE_URL_INVALID")
        self.assertEqual(created[1]["code"], "DRIVE_FOLDER_UNSUPPORTED")
        items = await self.settle([item["id"] for item in created])
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(items[created[2]["id"]]["code"], "DRIVE_ACCESS_DENIED")
        self.assertIn("Anyone with the link", items[created[2]["id"]]["message"])
        self.assertEqual(items[created[3]["id"]]["code"], "DRIVE_FILE_NOT_VIDEO")
        self.assertEqual(self.lab.files["notvideoXXXXXX"].body_bytes, 0)

    async def test_unplayable_video_is_stopped_early_while_still_downloading(self) -> None:
        total = self.bad_large.stat().st_size
        self.assertGreater(total, 3 * drive_fetch.EARLY_PROBE_BYTES, "fixture must be much larger than the probe window")
        url = self.lab.add("badLargeXXXXXX", path=self.bad_large, name="4K 10bit.mp4", rate=8 * 1024 * 1024)
        created = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"]
        started = time.monotonic()
        item = (await self.settle([created[0]["id"]]))[created[0]["id"]]
        self.assertEqual(item["status"], "error")
        self.assertEqual(item["code"], "VIDEO_PIXEL_FORMAT_UNSUPPORTED")
        self.assertIn("Phát hiện sớm", item["message"])
        self.assertLess(self.lab.files["badLargeXXXXXX"].body_bytes, total * 0.75)
        self.assertLess(time.monotonic() - started, total / (8 * 1024 * 1024))
        self.assertEqual(list(self.videos.glob("*")), [])  # nothing left behind

    async def test_unplayable_video_without_early_headers_fails_full_check_and_is_removed(self) -> None:
        url = self.lab.add("badSmallXXXXXX", path=self.bad_small, name="bad.mp4")
        created = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"]
        item = (await self.settle([created[0]["id"]]))[created[0]["id"]]
        self.assertEqual(item["status"], "error")
        self.assertEqual(item["code"], "VIDEO_PIXEL_FORMAT_UNSUPPORTED")
        self.assertIn("không phát được", item["message"])
        self.assertEqual(list(self.videos.glob("*")), [])

    async def test_network_faults_are_retried_then_succeed(self) -> None:
        urls = [self.lab.add("flakyXXXXXXXXX", path=self.good, name="flaky.mp4", fail_first=2),
                self.lab.add("dropXXXXXXXXXX", path=self.good_b, name="drop.mp4", mode="drop")]
        created = (await self.engine.execute("drive-fetch-add", {"urls": urls}))["items"]
        items = await self.settle([item["id"] for item in created])
        self.assertEqual([items[item["id"]]["status"] for item in created], ["ready", "ready"])
        self.assertEqual(self.lab.files["flakyXXXXXXXXX"].requests, 4)  # 2 × 503, then link check + download
        self.assertEqual(self.lab.files["dropXXXXXXXXXX"].requests, 4)  # check, dropped body, check, download
        self.assertEqual(self.leftovers(), [])

    async def test_retries_are_bounded(self) -> None:
        url = self.lab.add("deadXXXXXXXXXX", path=self.good, fail_first=99)
        created = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"]
        item = (await self.settle([created[0]["id"]]))[created[0]["id"]]
        self.assertEqual(item["status"], "error")
        self.assertIn("HTTP 503", item["message"])
        self.assertEqual(self.lab.files["deadXXXXXXXXXX"].requests, 1 + len(drive_fetch.RETRY_DELAYS_SECONDS))

    async def test_low_disk_is_reported_before_downloading(self) -> None:
        url = self.lab.add("diskXXXXXXXXXX", path=self.good)
        with patch.object(drive_fetch.shutil, "disk_usage", return_value=SimpleNamespace(free=drive_fetch.MIN_FREE_DISK_BYTES + 10)):
            created = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"]
            item = (await self.settle([created[0]["id"]]))[created[0]["id"]]
        self.assertEqual(item["code"], "DISK_SPACE_LOW")
        self.assertIn("Ổ đĩa không đủ chỗ", item["message"])
        self.assertEqual(self.lab.files["diskXXXXXXXXXX"].body_bytes, 0)

    async def test_cancel_stops_the_download_and_leaves_nothing(self) -> None:
        url = self.lab.add("slowXXXXXXXXXX", path=self.big, rate=2 * 1024 * 1024)
        created = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"]
        item_id = created[0]["id"]
        deadline = time.monotonic() + 20
        while self.queue.snapshot([item_id])[0]["downloadedBytes"] < 1024 * 1024:
            self.assertLess(time.monotonic(), deadline)
            await asyncio.sleep(0.05)
        task = self.queue.items[item_id].task
        await self.engine.execute("drive-fetch-cancel", {"ids": [item_id]})
        self.assertEqual(self.queue.snapshot([item_id]), [])
        await asyncio.wait_for(task, 10)
        self.assertEqual(list(self.videos.glob("*")), [])
        self.assertLess(self.lab.files["slowXXXXXXXXXX"].body_bytes, self.big.stat().st_size)

    async def test_at_most_two_downloads_at_a_time(self) -> None:
        urls = [self.lab.add(f"parallel{index}XXXXX", path=self.good, name=f"p{index}.mp4", rate=1024 * 1024)
                for index in range(4)]
        original = DriveDownloadManager._download_direct
        counter = {"now": 0, "peak": 0}
        guard = __import__("threading").Lock()

        def counted(manager, active, url):
            with guard:
                counter["now"] += 1
                counter["peak"] = max(counter["peak"], counter["now"])
            try:
                return original(manager, active, url)
            finally:
                with guard:
                    counter["now"] -= 1

        with patch.object(DriveDownloadManager, "_download_direct", counted):
            created = (await self.engine.execute("drive-fetch-add", {"urls": urls}))["items"]
            items = await self.settle([item["id"] for item in created])
        self.assertTrue(all(item["status"] == "ready" for item in items.values()))
        self.assertEqual(counter["peak"], drive_fetch.FETCH_PARALLEL)

    async def test_same_link_again_reuses_the_checked_file(self) -> None:
        url = self.lab.add("reuseXXXXXXXXX", path=self.good, name="reuse.mp4")
        first = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"][0]
        ready = (await self.settle([first["id"]]))[first["id"]]
        again = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"][0]
        self.assertEqual(again["status"], "ready")
        self.assertEqual(again["path"], ready["path"])
        self.assertEqual(self.lab.files["reuseXXXXXXXXX"].requests, 2)  # no second download
        Path(ready["path"]).unlink()  # gone from the library: fetched again
        third = (await self.engine.execute("drive-fetch-add", {"urls": [url]}))["items"][0]
        self.assertEqual((await self.settle([third["id"]]))[third["id"]]["status"], "ready")

    async def test_fetched_videos_make_a_valid_playlist(self) -> None:
        await self.engine.manager.initialize()
        try:
            urls = [self.lab.add("plAXXXXXXXXXXX", path=self.good, name="a.mp4"),
                    self.lab.add("plBXXXXXXXXXXX", path=self.good_b, name="b.mp4")]
            created = (await self.engine.execute("drive-fetch-add", {"urls": urls}))["items"]
            items = await self.settle([item["id"] for item in created])
            paths = [items[item["id"]]["path"] for item in created]
            saved = await self.engine.execute("add", {"stream": {
                "name": "Drive list", "video": paths[0], "playlist": paths, "playlistOrder": "sequential",
                "streamKey": "abcd-efgh-ijkl-mnop", "playbackMode": "repeat_forever", "run247": True,
                "startAt": format_start_at(datetime.now()), "duration": "01:00:00"}})
            self.assertEqual(saved["playlist"], paths)
        finally:
            await self.engine.manager.close(preserve_sessions=False)

    async def test_rejects_malformed_requests(self) -> None:
        from backend.downloads import DownloadFailure
        for value in (None, [], "https://drive.google.com/file/d/x/view", ["u"] * 201):
            with self.assertRaises(DownloadFailure):
                await self.engine.execute("drive-fetch-add", {"urls": value})
        with self.assertRaises(DownloadFailure):
            await self.engine.execute("drive-fetch-cancel", {"ids": "abc"})
        await self.engine.execute("drive-fetch-cancel", {"ids": ["unknown-id"]})  # unknown ids are ignored


class PartialSweepTests(unittest.TestCase):
    def test_startup_sweep_removes_only_partial_downloads(self) -> None:
        with tempfile.TemporaryDirectory(prefix="streamnexa-sweep-") as folder:
            videos = Path(folder)
            keep = ["Tập 1.mp4", "notes.part.txt", "video.part.mp4", "clip.short.part"]
            drop = ["Tập 2.mp4.0123456789abcdef.part", "Tập 2.mp4.0123456789abcdef.part.head",
                    "x.mkv.drive-AbC_12345678.part"]
            for name in keep + drop:
                (videos / name).write_bytes(b"x")
            (videos / "sub.mp4.0123456789abcdef.part").mkdir()  # folders are never touched
            self.assertEqual(drive_fetch.sweep_partials(videos), len(drop))
            self.assertEqual(sorted(path.name for path in videos.iterdir()),
                             sorted(keep + ["sub.mp4.0123456789abcdef.part"]))
            self.assertEqual(drive_fetch.sweep_partials(videos / "missing"), 0)


if __name__ == "__main__":
    unittest.main()
