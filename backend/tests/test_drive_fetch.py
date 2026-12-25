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

    async def restart(self) -> None:
        """The engine stops and starts again on the same data."""
        await self.queue.close()
        self.engine = StreamingEngine(self.root / "streams.json", FFMPEG, self.root / "logs", self.engine.manager.emit)
        self.queue = self.engine.drive_fetch

    async def fetch(self, *urls: str) -> list[dict]:
        items = (await self.engine.execute("drive-fetch-add", {"urls": list(urls)}))["items"]
        settled = await self.settle([item["id"] for item in items])
        return [settled[item["id"]] for item in items]

    async def test_a_downloaded_video_is_found_again_after_a_restart(self) -> None:
        url = self.lab.add("againXXXXXXXXX", path=self.good, name="again.mp4")
        first = (await self.fetch(url))[0]
        asked = self.lab.files["againXXXXXXXXX"].requests
        await self.restart()
        same = "https://drive.google.com/uc?export=download&id=againXXXXXXXXX"  # another way to write the same link
        again = (await self.fetch(same))[0]
        self.assertEqual((again["status"], again["path"], again["durationMs"]), ("ready", first["path"], first["durationMs"]))
        self.assertEqual(self.lab.files["againXXXXXXXXX"].requests, asked)  # Drive was not even asked
        self.assertEqual([path.name for path in self.videos.iterdir()], ["again.mp4"])
        # Changed or deleted since: what the index says no longer holds.
        await self.restart()
        Path(first["path"]).write_bytes(b"something else")
        fresh = (await self.fetch(url))[0]
        self.assertEqual((fresh["status"], Path(fresh["path"]).name), ("ready", "again (2).mp4"))
        self.assertEqual(Path(first["path"]).read_bytes(), b"something else")  # never overwritten or removed
        await self.restart()
        Path(fresh["path"]).unlink()
        self.assertEqual((await self.fetch(url))[0]["status"], "ready")

    async def test_videos_downloaded_by_older_versions_are_recognised(self) -> None:
        url = self.lab.add("olderXXXXXXXXX", path=self.good, name="older.mp4")
        self.videos.mkdir(parents=True, exist_ok=True)
        (self.videos / "older.mp4").write_bytes(self.good.read_bytes())
        found = (await self.fetch(url))[0]
        self.assertEqual((found["status"], [path.name for path in self.videos.iterdir()]), ("ready", ["older.mp4"]))
        spec = self.lab.files["olderXXXXXXXXX"]
        self.assertEqual((spec.requests, spec.range_requests), (1, 1))  # only the one-byte link check
        # Same name and size but not a video: downloaded beside it.
        broken = self.lab.add("brokenXXXXXXXX", path=self.good_b, name="broken.mp4")
        (self.videos / "broken.mp4").write_bytes(b"x" * self.good_b.stat().st_size)
        self.assertEqual(Path((await self.fetch(broken))[0]["path"]).name, "broken (2).mp4")

    async def test_two_links_to_one_file_download_it_once(self) -> None:
        url = self.lab.add("twiceXXXXXXXXX", path=self.good, name="twice.mp4")
        items = await self.fetch(url, "https://drive.google.com/open?id=twiceXXXXXXXXX", url)
        self.assertEqual({item["path"] for item in items}, {str(self.videos / "twice.mp4")})
        self.assertEqual([path.name for path in self.videos.iterdir()], ["twice.mp4"])

    async def test_a_waiting_twin_downloads_when_the_first_is_cancelled(self) -> None:
        url = self.lab.add("cancelXXXXXXXX", path=self.good, name="cancel.mp4", rate=60_000)
        first, second = (await self.engine.execute("drive-fetch-add", {"urls": [url, url]}))["items"]
        deadline = time.monotonic() + 20
        while self.queue.snapshot([first["id"]])[0]["status"] != "downloading" and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self.lab.files["cancelXXXXXXXX"].rate = 0
        await self.engine.execute("drive-fetch-cancel", {"ids": [first["id"]]})
        self.assertEqual((await self.settle([second["id"]]))[second["id"]]["status"], "ready")
        self.assertEqual([path.name for path in self.videos.iterdir()], ["cancel.mp4"])

    async def test_a_damaged_or_read_only_index_only_costs_a_download(self) -> None:
        url = self.lab.add("indexXXXXXXXXX", path=self.good, name="index.mp4")
        index = self.root / "drive-library.json"
        for content in ("{", "[]", '{"files": {"indexXXXXXXXXX": 5}}', '{"files": {"indexXXXXXXXXX": {"name": "..\\\\x.mp4", "size": 1, "mtimeNs": 1}}}'):
            await self.restart()
            index.write_text(content, encoding="utf-8")
            self.assertEqual((await self.fetch(url))[0]["status"], "ready", content)
        await self.restart()
        with patch.object(drive_fetch, "write_json_atomic", side_effect=PermissionError("read only")):
            other = self.lab.add("writeXXXXXXXXX", path=self.good_b, name="write.mp4")
            self.assertEqual((await self.fetch(other))[0]["status"], "ready")

    async def test_a_single_live_uses_a_video_that_is_already_here(self) -> None:
        url = self.lab.add("singleXXXXXXXX", path=self.good, name="single.mp4")
        first = (await self.fetch(url))[0]
        asked = self.lab.files["singleXXXXXXXX"].requests
        await self.engine.initialize()
        try:
            stream = {"name": "Đơn", "video": "", "streamKey": "abcd-efgh-1234", "schedule": False, "startAt": format_start_at(datetime.now()),
                      "duration": "00:10:00", "run247": False, "mode": "Copy", "bitrate": "20M", "playbackMode": "repeat_duration"}
            await self.engine.queue_drive_stream({"stream": stream, "url": url, "clientId": "drive-single-again"})
            deadline = time.monotonic() + 20
            while not self.engine.manager.streams and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            self.assertEqual([item.config.video for item in self.engine.manager.streams.values()], [first["path"]])
            self.assertEqual(self.lab.files["singleXXXXXXXX"].requests, asked)
        finally:
            await self.engine.close(preserve_sessions=False)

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
