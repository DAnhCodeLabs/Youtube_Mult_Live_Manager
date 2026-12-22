from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from backend.downloads import ActiveDownload, DownloadCancelled, DownloadFailure, DriveDownloadManager, delete_video_asset, list_video_assets


class FakeDownloadManager(DriveDownloadManager):
    def _download_direct(self, active, url: str) -> Path:  # type: ignore[no-untyped-def]
        destination = self._unique_destination("holiday.mp4")
        active.destination = destination
        active.file_name = destination.name
        destination.write_bytes(b"video")
        active.downloaded_bytes = 5
        return destination


class SlowDownloadManager(FakeDownloadManager):
    def _download_direct(self, active, url: str) -> Path:  # type: ignore[no-untyped-def]
        destination = self._unique_destination("holiday.mp4")
        active.destination = destination
        active.partial_path = destination.with_name(destination.name + ".test.part")
        active.partial_path.write_bytes(b"partial")
        active.cancel_event.wait()
        raise DownloadCancelled


class FakeResponse:
    headers = {
        "Content-Type": "video/mp4",
        "Content-Disposition": "attachment; filename*=UTF-8''direct%20video.mp4",
        "Content-Length": "10",
    }

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):  # type: ignore[no-untyped-def]
        yield b"video"
        yield b"bytes"


class FakeSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.request: dict | None = None

    def get(self, url: str, **kwargs):  # type: ignore[no-untyped-def]
        self.request = {"url": url, **kwargs}
        return FakeResponse()

    def close(self) -> None:
        return None


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.events: list[tuple[str, dict]] = []

        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, payload))

        self.emit = emit
        self.video_dir = Path(self.temporary.name) / "videos"

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    def test_rejects_non_drive_and_folder_urls(self) -> None:
        with self.assertRaises(DownloadFailure):
            DriveDownloadManager.validate_url("https://example.com/video.mp4")
        with self.assertRaises(DownloadFailure):
            DriveDownloadManager.validate_url("https://drive.google.com/drive/folders/abc")

    def test_sanitizes_and_validates_video_filename(self) -> None:
        self.assertEqual(DriveDownloadManager._safe_video_name('my:video?.MP4'), "my_video_.MP4")
        with self.assertRaises(DownloadFailure):
            DriveDownloadManager._safe_video_name("document.pdf")

    # Mô phỏng requests stream hoàn toàn offline.
    def test_direct_requests_download_uses_timeout_and_atomic_file(self) -> None:
        manager = DriveDownloadManager(self.video_dir, self.emit)
        active = ActiveDownload(id="direct-test")
        session = FakeSession()
        with patch("backend.downloads.requests.Session", return_value=session):
            destination = manager._download_direct(active, "https://drive.google.com/file/d/example12345/view")

        self.assertEqual(destination.name, "direct video.mp4")
        self.assertEqual(destination.read_bytes(), b"videobytes")
        self.assertEqual(active.downloaded_bytes, 10)
        self.assertEqual(session.request["timeout"], (10, 30))  # type: ignore[index]
        self.assertFalse(list(self.video_dir.glob("*.part")))

    def test_direct_requests_timeout_has_safe_error(self) -> None:
        manager = DriveDownloadManager(self.video_dir, self.emit)
        session = FakeSession()
        session.get = lambda *args, **kwargs: (_ for _ in ()).throw(requests.Timeout())  # type: ignore[method-assign]
        with patch("backend.downloads.requests.Session", return_value=session):
            with self.assertRaises(DownloadFailure) as raised:
                manager._download_direct(ActiveDownload(id="timeout-test"), "https://drive.google.com/file/d/example12345/view")
        self.assertEqual(raised.exception.code, "DRIVE_TIMEOUT")

    def test_direct_requests_rejects_truncated_file(self) -> None:
        manager = DriveDownloadManager(self.video_dir, self.emit)
        session = FakeSession()
        response = FakeResponse()
        response.headers = {**response.headers, "Content-Length": "11"}
        session.get = lambda *args, **kwargs: response  # type: ignore[method-assign]
        with patch("backend.downloads.requests.Session", return_value=session):
            with self.assertRaises(DownloadFailure) as raised:
                manager._download_direct(ActiveDownload(id="short-test"), "https://drive.google.com/file/d/example12345/view")
        self.assertEqual(raised.exception.code, "DOWNLOAD_INCOMPLETE")

    def test_download_refuses_to_fill_vps_disk(self) -> None:
        manager = DriveDownloadManager(self.video_dir, self.emit)
        session = FakeSession()
        with (
            patch("backend.downloads.requests.Session", return_value=session),
            patch("backend.downloads.shutil.disk_usage", return_value=SimpleNamespace(free=5)),
        ):
            with self.assertRaises(DownloadFailure) as raised:
                manager._download_direct(ActiveDownload(id="disk-test"), "https://drive.google.com/file/d/example12345/view")
        self.assertEqual(raised.exception.code, "DISK_SPACE_LOW")
        self.assertFalse(list(self.video_dir.glob("*.part")))

    def test_unknown_length_download_checks_reserve_before_reading_body(self) -> None:
        manager = DriveDownloadManager(self.video_dir, self.emit)
        response = FakeResponse()
        response.headers = {name: value for name, value in response.headers.items() if name != "Content-Length"}
        response.iter_content = Mock(side_effect=AssertionError("must not read body below reserve"))
        session = FakeSession()
        session.get = Mock(return_value=response)
        with patch("backend.downloads.requests.Session", return_value=session), \
             patch("backend.downloads.shutil.disk_usage", return_value=SimpleNamespace(free=4 * 1024**3)):
            with self.assertRaises(DownloadFailure) as raised:
                manager._download_direct(ActiveDownload(id="unknown-length"), "https://drive.google.com/file/d/example12345/view")
        self.assertEqual(raised.exception.code, "DISK_SPACE_LOW")
        response.iter_content.assert_not_called()
        self.assertFalse(list(self.video_dir.glob("*.part")))

    async def test_cancel_bracket_filename_removes_only_owned_partial(self) -> None:
        self.video_dir.mkdir()
        destination = self.video_dir / "clip[1].mp4"
        neighbor = self.video_dir / "clip1.mp4.other.part"
        neighbor.write_bytes(b"keep unrelated fixture")
        existing = self.video_dir / "clip[1].mp4.backup.mp4"
        existing.write_bytes(b"keep existing video")
        manager = SlowDownloadManager(self.video_dir, self.emit)
        with patch.object(manager, "_unique_destination", return_value=destination):
            result = await manager.start("https://drive.google.com/file/d/example12345/view")
            active = manager.active
            await asyncio.sleep(0.03)
            await manager.cancel(result["downloadId"])
            await active.task
        self.assertFalse(destination.with_name(destination.name + ".test.part").exists())
        self.assertEqual(neighbor.read_bytes(), b"keep unrelated fixture")
        self.assertEqual(existing.read_bytes(), b"keep existing video")

    async def test_download_completes_to_unique_atomic_path(self) -> None:
        self.video_dir.mkdir()
        (self.video_dir / "holiday.mp4").write_bytes(b"old")
        manager = FakeDownloadManager(self.video_dir, self.emit)
        result = await manager.start("https://drive.google.com/file/d/example12345/view")
        active = manager.active
        self.assertIsNotNone(active)
        await active.task  # type: ignore[union-attr]
        completed = [payload for event, payload in self.events if event == "download-complete"]
        self.assertEqual(completed[0]["downloadId"], result["downloadId"])
        self.assertEqual(completed[0]["fileName"], "holiday (2).mp4")
        self.assertEqual((self.video_dir / "holiday.mp4").read_bytes(), b"old")

    async def test_cancel_removes_partial_file(self) -> None:
        manager = SlowDownloadManager(self.video_dir, self.emit)
        result = await manager.start("https://drive.google.com/file/d/example12345/view")
        active = manager.active
        self.assertIsNotNone(active)
        await asyncio.sleep(0.03)
        await manager.cancel(result["downloadId"])
        await active.task  # type: ignore[union-attr]
        self.assertFalse(list(self.video_dir.glob("*.part")))
        self.assertTrue(any(event == "download-cancelled" for event, _ in self.events))

    # Xác minh hợp nhất, loại trùng và bỏ qua file rác/mất.
    def test_lists_managed_and_configured_videos_without_duplicates(self) -> None:
        self.video_dir.mkdir()
        managed = self.video_dir / "managed.mp4"
        managed.write_bytes(b"managed")
        external = Path(self.temporary.name) / "external.mkv"
        external.write_bytes(b"external")
        (self.video_dir / "readme.txt").write_text("not a video", encoding="utf-8")

        assets = list_video_assets(
            self.video_dir,
            [str(managed), str(external), str(Path(self.temporary.name) / "missing.mp4")],
        )

        self.assertEqual({asset["name"] for asset in assets}, {"managed.mp4", "external.mkv"})
        by_name = {asset["name"]: asset for asset in assets}
        self.assertEqual(by_name["managed.mp4"]["source"], "managed")
        self.assertTrue(by_name["managed.mp4"]["inUse"])
        self.assertFalse(by_name["managed.mp4"]["deletable"])
        self.assertEqual(by_name["external.mkv"]["source"], "configured")
        self.assertEqual(by_name["external.mkv"]["sizeBytes"], len(b"external"))

    def test_delete_video_allows_only_unused_managed_file(self) -> None:
        self.video_dir.mkdir()
        managed = self.video_dir / "finished.mp4"
        managed.write_bytes(b"video")
        delete_video_asset(self.video_dir, str(managed), [])
        self.assertFalse(managed.exists())

    def test_delete_video_rejects_configured_and_external_files(self) -> None:
        self.video_dir.mkdir()
        managed = self.video_dir / "active.mp4"
        managed.write_bytes(b"video")
        with self.assertRaisesRegex(DownloadFailure, "đang được một cấu hình"):
            delete_video_asset(self.video_dir, str(managed), [str(managed)])
        self.assertTrue(managed.exists())

        external = Path(self.temporary.name) / "external.mp4"
        external.write_bytes(b"video")
        with self.assertRaisesRegex(DownloadFailure, "thuộc kho ứng dụng"):
            delete_video_asset(self.video_dir, str(external), [])
        self.assertTrue(external.exists())


if __name__ == "__main__":
    unittest.main()
