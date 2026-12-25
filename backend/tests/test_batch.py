"""Batch scheduling through the real engine: draft, checks, scheduling, restarts, Drive links."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import batch as batch_module
from backend.batch import MAX_ROWS, BatchDraftStore, normalize_defaults
from backend.engine import StreamingEngine
from backend.manager import BusinessError
from backend.models import StreamConfig, format_start_at
from backend.tests.rtmp_lab import FFMPEG, FFPROBE, NO_WINDOW

SECRET = "batch-secret-key-0001"


def at(minutes: float) -> str:
    return format_start_at(datetime.now() + timedelta(minutes=minutes))


@unittest.skipUnless(sys.platform == "win32" and FFMPEG.is_file() and FFPROBE.is_file(), "needs the project's FFmpeg on Windows")
class BatchTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixtures = tempfile.TemporaryDirectory(prefix="streamnexa-batch-")
        cls.clips = {}
        for name, size, seconds in (("a", "640x360", 4), ("b", "640x360", 6), ("big", "1280x720", 3)):
            cls.clips[name] = str(Path(cls.fixtures.name) / f"{name}.mp4")
            subprocess.run([str(FFMPEG), "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30", "-f", "lavfi", "-i",
                            "sine=sample_rate=48000", "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "30",
                            "-c:a", "aac", cls.clips[name]], check=True, timeout=60, creationflags=NO_WINDOW)
        cls.clips["broken"] = str(Path(cls.fixtures.name) / "broken.mp4")
        Path(cls.clips["broken"]).write_bytes(b"not a video")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fixtures.cleanup()

    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-batch-run-")
        self.root = Path(self.temporary.name)
        self.events: list[tuple[str, dict]] = []
        self.memory = patch("backend.manager.ensure_stream_capacity")  # this machine's free RAM is not under test
        self.memory.start()
        self.engine = await self.open()

    async def asyncTearDown(self) -> None:
        await self.engine.close(preserve_sessions=True)
        self.memory.stop()
        self.temporary.cleanup()

    async def open(self) -> StreamingEngine:
        async def emit(event: str, payload: dict) -> None:
            self.events.append((event, json.loads(json.dumps(payload))))  # everything sent must be plain JSON
        engine = StreamingEngine(self.root / "streams.json", FFMPEG, self.root / "logs", emit)
        await engine.initialize()
        return engine

    async def reopen(self) -> None:
        await self.engine.close(preserve_sessions=True)
        self.engine = await self.open()

    def row(self, name: str = "Live", **values) -> dict:
        return {"uid": uuid.uuid4().hex, "name": name, "key": f"key-{uuid.uuid4().hex[:12]}", "videos": [self.clips["a"]],
                "mode": "repeat_duration", "duration": "01:00:00.000", "startAt": at(60), "order": "sequential", **values}

    async def save(self, *rows: dict, **extra) -> dict:
        return await self.engine.execute("batch-save", {"rows": list(rows), "revision": self.engine.batch.revision + 1, **extra})

    async def checked(self) -> dict:
        batch = self.engine.batch
        await self.wait(lambda: batch.phase == "idle" and not batch.wakeup.is_set() and batch.status.keys() == {row["uid"] for row in batch.rows}
                        and self.last("batch-state").get("revision") == batch.revision, "check")
        return batch.status

    async def schedule(self, *rows: dict) -> dict:
        await self.engine.execute("batch-schedule", {"uids": [row["uid"] for row in rows]})
        await self.wait(lambda: self.engine.batch.report is not None and self.engine.batch.phase == "idle", "scheduling")
        return self.engine.batch.report

    async def wait(self, predicate, label: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"timeout: {label}; {self.engine.batch.state()}")
            await asyncio.sleep(0.02)

    def last(self, event: str) -> dict:
        return next((payload for name, payload in reversed(self.events) if name == event), {})

    def lives(self) -> dict[str, str]:
        return {stream.config.name: stream.status for stream in self.engine.manager.streams.values()}

    # -------------------------------------------------------------- draft
    async def test_draft_survives_restart_and_never_exposes_a_key(self) -> None:
        row = self.row("Nháp", key=SECRET, videos=[self.clips["a"], self.clips["b"]], order="shuffle")
        reply = await self.save(row, defaults={"backupIngest": False, "recoveryTimeoutSeconds": 600})
        self.assertEqual(reply["keys"][row["uid"]], {"keySaved": True, "keyHint": "0001"})
        await self.checked()
        for name in ("batch-draft.json", "streams.json"):
            path = self.root / name
            self.assertNotIn(SECRET, path.read_text(encoding="utf-8") if path.exists() else "")
        await self.reopen()
        view = await self.engine.execute("batch-load", {})
        self.assertNotIn(SECRET, json.dumps(view))
        self.assertEqual((view["rows"][0]["name"], view["rows"][0]["order"], len(view["rows"][0]["videos"])), ("Nháp", "shuffle", 2))
        self.assertEqual(view["defaults"], {"backupIngest": False, "recoveryTimeoutSeconds": 600})
        self.assertEqual(self.engine.batch.rows[0]["key"], SECRET)
        self.assertNotIn(SECRET, json.dumps(self.events))

    async def test_blank_key_keeps_the_stored_one_and_clearing_or_copying_is_explicit(self) -> None:
        first, second = self.row(key=SECRET), self.row("Khác", key="")
        await self.save(first)
        blank = {**first, "key": ""}
        await self.save(blank, {**second, "keyFrom": first["uid"]})
        self.assertEqual([row["key"] for row in self.engine.batch.rows], [SECRET, SECRET])
        await self.save(second)  # the first row is deleted …
        await self.save(blank, second)  # … and undone: its key comes back
        self.assertEqual(self.engine.batch.rows[0]["key"], SECRET)
        await self.save({**blank, "keyCleared": True}, second)
        self.assertEqual(self.engine.batch.rows[0]["key"], "")

    async def test_damaged_or_foreign_draft_never_stops_the_engine(self) -> None:
        await self.save(self.row("Một", key=SECRET))
        await self.save(self.row("Hai", key=SECRET))
        await self.engine.close(preserve_sessions=True)
        path = self.root / "batch-draft.json"
        path.write_text("{broken", encoding="utf-8")
        self.engine = await self.open()
        self.assertEqual([row["name"] for row in self.engine.batch.rows], ["Một"])  # the backup
        document = {"version": 1, "rows": [{**self.row("Máy khác"), "key": "", "streamKeyProtected": "AAAA"}]}
        path.write_text(json.dumps(document), encoding="utf-8")
        rows, defaults = BatchDraftStore(path).load()
        self.assertEqual((rows[0]["name"], rows[0]["key"], defaults), ("Máy khác", "", normalize_defaults(None)))

    async def test_limits_and_a_failed_write(self) -> None:
        with self.assertRaises(BusinessError) as caught:
            await self.save(*[self.row() for _ in range(MAX_ROWS + 1)])
        self.assertEqual(caught.exception.code, "BATCH_TOO_LONG")
        with self.assertRaises(BusinessError):
            await self.save({"uid": "../x"})
        with self.assertRaises(BusinessError):
            await self.engine.execute("batch-schedule", {"uids": ["unknown-row-id"]})
        await self.save(self.row("Cũ"))
        with patch.object(self.engine.batch.store, "save", side_effect=OSError("disk full")), self.assertRaises(BusinessError) as caught:
            await self.save(self.row("Mới"))
        self.assertEqual(caught.exception.code, "BATCH_SAVE_FAILED")
        self.assertEqual(self.engine.batch.rows[0]["name"], "Cũ")

    # -------------------------------------------------------------- checks
    async def test_every_row_gets_a_clear_verdict_and_nothing_is_created(self) -> None:
        rows = {
            "ok": self.row(),
            "todo": self.row("", key="", videos=[], duration=""),
            "past": self.row(startAt=at(-30)),
            "duration": self.row(duration="abc"),
            "date": self.row(startAt="hôm nào đó"),
            "key": self.row(key="có dấu/cách"),
            "broken": self.row(videos=[self.clips["a"], self.clips["broken"]]),
            "gone": self.row(videos=[self.clips["a"] + ".missing"]),
            "mixed": self.row(videos=[self.clips["a"], self.clips["big"]]),
            "once": self.row(mode="once", videos=[self.clips["a"], self.clips["b"]], duration="", startAt=""),
        }
        await self.save(*rows.values())
        status = await self.checked()
        verdict = {name: status[row["uid"]] for name, row in rows.items()}
        self.assertEqual({name: entry["level"] for name, entry in verdict.items()},
                         {"ok": "ok", "todo": "todo", "past": "error", "duration": "error", "date": "error", "key": "error",
                          "broken": "error", "gone": "error", "mixed": "warn", "once": "ok"})
        self.assertIn("tên live, khóa luồng, video, thời lượng", verdict["todo"]["messages"][0])
        self.assertIn("Video 2 (broken.mp4)", verdict["broken"]["messages"][0])
        self.assertIn("không tìm thấy file", verdict["gone"]["messages"][0])
        self.assertAlmostEqual(verdict["once"]["durationMs"], 10_000, delta=150)
        summary = self.engine.batch.summary
        self.assertEqual((summary["ready"], summary["failed"], summary["unfinished"], summary["scheduled"]), (3, 6, 1, 2))
        self.assertEqual(self.lives(), {})
        self.assertFalse((self.root / "streams.json").exists() and json.loads((self.root / "streams.json").read_text(encoding="utf-8")))

    async def test_one_key_cannot_carry_two_lives_at_once(self) -> None:
        first = self.row("Trước", key=SECRET, startAt=at(60))
        inside = self.row("Chồng giờ", key=SECRET, startAt=at(90))
        after = self.row("Nối tiếp", key=SECRET, startAt=at(121))
        manual = self.row("Thủ công", key=SECRET, startAt="")
        await self.save(first, inside, after, manual)
        status = await self.checked()
        self.assertEqual([status[row["uid"]]["level"] for row in (first, inside, after, manual)], ["ok", "error", "ok", "warn"])
        self.assertIn("dòng 1", status[inside["uid"]]["messages"][0])
        self.assertNotIn(SECRET, json.dumps(status))
        report = await self.schedule(first)
        self.assertEqual(report["scheduled"], 1)
        status = await self.checked()  # now it clashes with the live in the app, not with a row
        self.assertIn("“Trước”", status[inside["uid"]]["messages"][0])
        # The single-live form is protected the same way.
        single = StreamConfig("Đơn lẻ", self.clips["a"], SECRET, True, at(70), "00:10:00.000", False, "Copy", "20M")
        stream_id = (await self.engine.manager.add(single))["id"]
        with self.assertRaises(BusinessError) as caught:
            await self.engine.manager.start(stream_id)
        self.assertEqual(caught.exception.code, "STREAM_KEY_IN_USE")
        self.assertEqual(self.lives()["Đơn lẻ"], "Ready")

    async def test_an_endless_live_blocks_its_key_for_good(self) -> None:
        endless = self.row("24/7", key=SECRET, mode="repeat_forever", duration="")
        later = self.row("Ngày mai", key=SECRET, startAt=at(3 * 24 * 60))
        earlier = self.row("Trước đó", key=SECRET, startAt=at(5), duration="00:30:00.000")
        await self.save(endless, later, earlier)
        status = await self.checked()
        self.assertEqual([status[row["uid"]]["level"] for row in (endless, later, earlier)], ["ok", "error", "ok"])
        self.assertIn("24/7", status[later["uid"]]["messages"][0])

    async def test_busiest_moment_counts_overlaps_and_warns(self) -> None:
        self.engine.settings.update({"uploadMbps": 1})
        rows = [self.row(startAt=at(60)), self.row(startAt=at(90)), self.row(startAt=at(100)), self.row(startAt=at(200))]
        await self.save(*rows)
        await self.checked()
        summary = self.engine.batch.summary
        self.assertEqual(summary["peakLives"], 3)
        self.assertEqual(summary["peakAt"], datetime.strptime(rows[2]["startAt"], "%d-%m-%Y %H:%M:%S").isoformat())
        self.assertTrue(any("vượt 1 Mbps" in text for text in summary["warnings"]), summary)

    async def test_a_newer_table_wins_over_a_check_in_progress(self) -> None:
        gate = asyncio.Event()
        original = self.engine.batch._inspect

        async def slow(path):
            await gate.wait()
            return await original(path)
        with patch.object(self.engine.batch, "_inspect", slow):
            await self.save(self.row("Cũ", videos=[self.clips["broken"]]))
            await asyncio.sleep(0.1)
            newer = self.row("Mới")
            await self.save(newer)
            gate.set()
            status = await self.checked()
        self.assertEqual({uid: entry["level"] for uid, entry in status.items()}, {newer["uid"]: "ok"})

    async def test_a_replaced_file_is_checked_again(self) -> None:
        video = self.root / "v.mp4"
        video.write_bytes(b"half copied")
        row = self.row(videos=[str(video)])
        await self.save(row)
        self.assertEqual((await self.checked())[row["uid"]]["level"], "error")
        video.write_bytes(Path(self.clips["a"]).read_bytes())
        await self.save(row, retry=True)
        self.assertEqual((await self.checked())[row["uid"]]["level"], "ok")

    # -------------------------------------------------------------- scheduling
    async def test_schedules_the_good_rows_and_leaves_the_rest(self) -> None:
        good = [self.row(f"Tốt {number}", startAt=at(60 + number)) for number in range(5)]
        manual = self.row("Thủ công", startAt="")
        bad = self.row("Hỏng", videos=[self.clips["broken"]])
        await self.save(good[0], bad, *good[1:], manual)
        await self.checked()
        report = await self.schedule(*good, manual, bad)
        self.assertEqual((report["scheduled"], report["saved"], [item["name"] for item in report["failed"]]), (5, 1, ["Hỏng"]))
        self.assertEqual(self.lives(), {**{row["name"]: "Waiting" for row in good}, "Thủ công": "Ready"})
        self.assertEqual([row["name"] for row in self.engine.batch.rows], ["Hỏng"])
        self.assertEqual(set(self.last("batch-state")["finished"]), {row["uid"] for row in (*good, manual)})
        # A late autosave from the desktop must not bring finished rows back.
        await self.save(*good, bad)
        self.assertEqual([row["name"] for row in self.engine.batch.rows], ["Hỏng"])
        before = self.engine.batch.summary["peakMbps"]
        # Armed for real: the schedule survives an engine restart, the draft keeps only the bad row.
        await self.reopen()
        self.assertEqual(sorted(self.lives().values()), ["Ready"] + ["Waiting"] * 5)
        await self.checked()
        self.assertGreater(before, 0)
        self.assertEqual(self.engine.batch.summary["peakMbps"], before)  # lives restored from disk are measured too
        self.assertEqual([row["name"] for row in self.engine.batch.rows], ["Hỏng"])

    async def test_a_row_that_cannot_be_armed_is_taken_back_whole(self) -> None:
        row, other = self.row("Không lên được"), self.row("Vẫn lên")
        await self.save(row, other)
        await self.checked()
        start = self.engine.manager.start

        async def refuse(stream_id, **options):
            if self.engine.manager.streams[stream_id].config.name == "Không lên được":
                raise BusinessError("RESOURCE_INSUFFICIENT", "VPS không còn đủ RAM")
            await start(stream_id, **options)
        with patch.object(self.engine.manager, "start", refuse):
            report = await self.schedule(row, other)
        self.assertEqual(report["failed"][0]["message"], "VPS không còn đủ RAM")
        self.assertEqual(self.lives(), {"Vẫn lên": "Waiting"})
        self.assertEqual([item["name"] for item in self.engine.batch.rows], ["Không lên được"])
        await self.checked()
        self.assertEqual((await self.schedule(row))["scheduled"], 1)  # and it can go later
        self.assertEqual(self.lives(), {"Vẫn lên": "Waiting", "Không lên được": "Waiting"})

    async def test_crash_between_creating_and_arming_never_loses_or_doubles_a_live(self) -> None:
        row = self.row("Dở dang", key=SECRET)
        await self.save(row)
        await self.checked()
        batch = self.engine.batch
        await self.engine.manager.add(batch.config(batch.rows[0], datetime.now()))  # the engine dies right here
        await self.reopen()
        self.assertEqual(len(self.engine.batch.rows), 1, "still a draft row: it was never armed")
        self.engine.batch.report = None
        await self.save({**row, "key": "", "name": "Dở dang (sửa)"})
        await self.checked()
        self.assertEqual((await self.schedule(row))["scheduled"], 1)
        self.assertEqual(self.lives(), {"Dở dang (sửa)": "Waiting"})
        # Dying after arming but before the draft is rewritten.
        self.engine.batch.store.save([{**row, "key": SECRET}], normalize_defaults(None))
        await self.reopen()
        self.assertEqual((self.engine.batch.rows, self.lives()), ([], {"Dở dang (sửa)": "Waiting"}))

    async def test_the_table_is_locked_and_a_second_click_refused_while_scheduling(self) -> None:
        rows = [self.row(f"L{number}") for number in range(3)]
        await self.save(*rows)
        await self.checked()
        request = {"uids": [row["uid"] for row in rows]}
        await self.engine.execute("batch-schedule", request)
        for command, params in (("batch-schedule", request), ("batch-save", {"rows": rows})):
            with self.assertRaises(BusinessError) as caught:
                await self.engine.execute(command, params)
            self.assertEqual(caught.exception.code, "BATCH_BUSY")
        await self.wait(lambda: self.engine.batch.report is not None, "end")
        self.assertEqual(len(self.lives()), 3)

    async def test_engine_stop_in_the_middle_keeps_the_rest_as_draft(self) -> None:
        rows = [self.row(f"M{number}", startAt=at(60 + number)) for number in range(4)]
        await self.save(*rows)
        await self.checked()
        add, calls = self.engine.manager.add, []

        async def slow(config, **options):
            calls.append(config.name)
            if len(calls) == 3:
                await asyncio.sleep(60)
            return await add(config, **options)
        with patch.object(self.engine.manager, "add", slow):
            await self.engine.execute("batch-schedule", {"uids": [row["uid"] for row in rows]})
            await self.wait(lambda: len(calls) == 3, "third row")
            await self.reopen()
        self.assertEqual(self.lives(), {"M0": "Waiting", "M1": "Waiting"})
        self.assertEqual([row["name"] for row in self.engine.batch.rows], ["M2", "M3"])

    async def test_fifty_lives(self) -> None:
        rows = [self.row(f"Live {number:02d}", startAt=at(60 + number)) for number in range(50)]
        started = time.monotonic()
        await self.save(*rows)
        await self.checked()
        self.assertEqual(self.engine.batch.summary["ready"], 50)
        report = await self.schedule(*rows)
        self.assertEqual((report["scheduled"], report["failed"]), (50, []))
        self.assertEqual(set(self.lives().values()), {"Waiting"})
        self.assertLess(time.monotonic() - started, 60)

    # -------------------------------------------------------------- Drive links
    def drive(self, outcomes: dict[str, str]):
        """A download queue that finishes when told to; the real one has its own tests."""
        items: dict[str, SimpleNamespace] = {}

        async def add(urls):
            made = []
            for url in urls:
                item = SimpleNamespace(id=uuid.uuid4().hex, url=url, cancelled=False, status="downloading")
                items[item.id] = item
                made.append({"id": item.id, "status": item.status})
            return made

        async def cancel(ids):
            for item_id in ids:
                items.pop(item_id, None)

        def snapshot(_ids=None):
            result = []
            for item in items.values():
                item.status = outcomes.get(item.url, "downloading")
                ready = item.status not in {"downloading", "error"}
                result.append({"id": item.id, "status": "ready" if ready else item.status, "path": item.status if ready else "",
                               "downloadedBytes": 45, "totalBytes": 100, "message": "Link chưa chia sẻ công khai."})
            return result
        return SimpleNamespace(add=add, cancel=cancel, snapshot=snapshot, items=items, close=AsyncMock())

    async def test_drive_links_download_become_files_and_are_protected(self) -> None:
        link, bad = "https://drive.google.com/file/d/GOODGOODGOOD/view", "https://drive.google.com/file/d/BADBADBADBAD/view"
        outcomes: dict[str, str] = {bad: "error"}
        self.engine.batch.drive_fetch = queue = self.drive(outcomes)
        good, wrong, twin = self.row("Tải", videos=[link]), self.row("Sai", videos=[bad]), self.row("Chung link", videos=[link])
        with patch.object(batch_module, "DOWNLOAD_POLL_SECONDS", 0.05):
            await self.save(good, wrong, twin)
            await self.wait(lambda: self.engine.batch.status.get(good["uid"], {}).get("progress") == 45, "progress")
            self.assertEqual(self.engine.batch.status[good["uid"]]["level"], "busy")
            self.assertIn("chưa chia sẻ", self.engine.batch.status[wrong["uid"]]["messages"][0])
            self.assertEqual(sum(item.url == link for item in queue.items.values()), 1, "one download for both rows")
            outcomes[link] = self.clips["a"]
            await self.wait(lambda: self.engine.batch.status.get(good["uid"], {}).get("level") == "ok", "downloaded")
        self.assertEqual(self.engine.batch.rows[0]["videos"], [self.clips["a"]])
        self.assertEqual(json.loads((self.root / "batch-draft.json").read_text(encoding="utf-8"))["rows"][2]["videos"], [self.clips["a"]])
        self.assertIn(self.clips["a"], self.engine.batch.video_paths())
        # A desktop that still shows the link saves it again: the file stays.
        await self.save(good, twin)
        self.assertEqual(self.engine.batch.rows[0]["videos"], [self.clips["a"]])
        await self.wait(lambda: not queue.items or all(item.url != bad for item in queue.items.values()), "dropped link is cancelled")

    async def test_a_window_download_of_the_same_link_is_adopted(self) -> None:
        link = "https://drive.google.com/file/d/SHAREDSHARED/view"
        self.engine.batch.drive_fetch = queue = self.drive({})
        existing = (await queue.add([link]))[0]["id"]
        with patch.object(batch_module, "DOWNLOAD_POLL_SECONDS", 0.05):
            await self.save(self.row(videos=[link]))
            await self.wait(lambda: self.engine.batch.fetches.get(link), "adopted")
        self.assertEqual((self.engine.batch.fetches[link], len(queue.items)), (existing, 1))


if __name__ == "__main__":
    unittest.main()
