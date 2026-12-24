"""Playlist ordering, persistence and validation (no FFmpeg)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend import playlist
from backend.config_store import ConfigStore
from backend.models import RuntimeStream, StreamConfig, ValidationError, validate_config
from backend.session_recovery import SessionRecoveryMixin
from backend.single_pass import REPLAY_LIMIT_US, balanced_resume_us


def config(items: list[str], *, mode: str = "repeat_duration", order: str = "sequential") -> StreamConfig:
    return StreamConfig("List", items[0] if items else "", "abcd-1234", False, "01-01-2030 00:00:00",
                        "01:00:00", mode == "repeat_forever", "Copy", "20M", playback_mode=mode,
                        playlist=items, playlist_order=order)


class OrderTests(unittest.TestCase):
    def test_sequential_pass_and_loop(self) -> None:
        order, position, pass_index = playlist.start(3, "sequential")
        self.assertEqual((order, position, pass_index), ([0, 1, 2], 0, 0))
        seen = []
        state = (order, position, pass_index)
        for _ in range(7):
            seen.append(state[0][state[1]])
            state = playlist.advance(*state, count=3, mode="sequential", loop=True)
        self.assertEqual(seen, [0, 1, 2, 0, 1, 2, 0])

    def test_single_pass_ends(self) -> None:
        state = playlist.start(2, "sequential")
        state = playlist.advance(*state, count=2, mode="sequential", loop=False)
        self.assertEqual(state[1], 1)
        self.assertIsNone(playlist.advance(*state, count=2, mode="sequential", loop=False))

    def test_shuffle_is_a_permutation_and_never_repeats_across_passes(self) -> None:
        for _ in range(300):
            order = playlist.pass_order(5, "shuffle")
            self.assertTrue(playlist.valid_order(order, 5))
            following = playlist.pass_order(5, "shuffle", avoid_first=order[-1])
            self.assertNotEqual(following[0], order[-1])
        shuffled = {tuple(playlist.pass_order(6, "shuffle")) for _ in range(50)}
        self.assertGreater(len(shuffled), 1)

    def test_order_validation(self) -> None:
        self.assertTrue(playlist.valid_order([2, 0, 1], 3))
        for bad in ([0, 1], [0, 0, 1], [0, 1, 3], "012", [0, 1, 2.0], None):
            self.assertFalse(playlist.valid_order(bad, 3), bad)

    def test_resume_rewinds_and_end_detection(self) -> None:
        self.assertEqual(playlist.resume_point_us(0), 0)
        self.assertEqual(playlist.resume_point_us(300_000), 0)
        self.assertEqual(playlist.resume_point_us(60_000_000), 59_500_000)  # then snapped to the real keyframe
        self.assertEqual(playlist.resume_point_us(60_000_000, playlist.FALLBACK_REWIND_US), 55_000_000)
        self.assertTrue(playlist.item_finished(29_000_000, 30_000_000))
        self.assertFalse(playlist.item_finished(20_000_000, 30_000_000))
        self.assertFalse(playlist.item_finished(0, 0))


class BalancedResumeTests(unittest.TestCase):
    def test_replays_are_kept_small_and_never_add_up(self) -> None:
        for gop in (1_000_000, 2_000_000, 4_000_000, 10_000_000):
            with self.subTest(gop=gop):
                surplus, position = 0, 0
                for step in range(1, 200):  # a drop about every 7.3 s of a very bad connection
                    position += 7_300_000
                    before = position // gop * gop
                    start = balanced_resume_us(position, before, before + gop, surplus)
                    surplus += position - start
                    self.assertLessEqual(abs(surplus), max(REPLAY_LIMIT_US, gop), f"after {step} drops")

    def test_a_few_drops_replay_and_skip_nothing(self) -> None:
        self.assertEqual(balanced_resume_us(9_500_000, 8_000_000, 10_000_000, 0), 8_000_000)
        self.assertEqual(balanced_resume_us(9_500_000, 8_000_000, 10_000_000, 1_500_000), 10_000_000)
        self.assertEqual(balanced_resume_us(9_500_000, 8_000_000, None, 9_000_000), 8_000_000)  # last GOP of the file


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.items = []
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            path = Path(self.directory.name, name)
            path.write_bytes(b"x")
            self.items.append(str(path))

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_playlist_envelope_round_trips_and_single_video_stays_legacy(self) -> None:
        store = ConfigStore(Path(self.directory.name, "streams.json"))
        listed = config(self.items, order="shuffle")
        single = config([self.items[0]])
        self.assertEqual(single.playlist, [])
        self.assertNotIn("Playlist", single.to_persisted())
        store.save([listed, single])
        loaded = store.load()
        self.assertEqual(loaded[0].playlist, self.items)
        self.assertEqual(loaded[0].playlist_order, "shuffle")
        self.assertEqual(loaded[0].video, self.items[0])
        self.assertEqual(loaded[1].playlist, [])
        self.assertEqual(StreamConfig.from_api(listed.to_api()).playlist, self.items)

    def test_playlist_once_is_not_the_single_file_once(self) -> None:
        listed = config(self.items, mode="once")
        self.assertFalse(listed.once)
        self.assertTrue(listed.playlist_once)
        self.assertEqual(listed.to_persisted()["PlaybackMode"], "once")
        validate_config(listed, check_schedule_time=False)  # no duration needed for one pass

    def test_every_video_must_exist_and_the_list_is_bounded(self) -> None:
        missing = config([self.items[0], str(Path(self.directory.name, "gone.mp4"))])
        with self.assertRaises(ValidationError) as raised:
            validate_config(missing, check_schedule_time=False)
        self.assertEqual(raised.exception.code, "VIDEO_NOT_FOUND")
        self.assertIn("video 2", str(raised.exception))
        with self.assertRaises(ValidationError) as raised:
            validate_config(config(self.items * 70), check_schedule_time=False)
        self.assertEqual(raised.exception.code, "PLAYLIST_TOO_LONG")

    def test_projection_names_current_and_next_video(self) -> None:
        stream = RuntimeStream(id=1, config=config(self.items), status="Live")
        stream.playlist_order, stream.playlist_position = [0, 1, 2], 2
        view = stream.to_api()
        self.assertEqual((view["playlistIndex"], view["playlistCount"], view["playlistCurrent"], view["playlistNext"]),
                         (3, 3, "c.mp4", "a.mp4"))
        once = RuntimeStream(id=2, config=config(self.items, mode="once"), status="Live")
        once.playlist_order, once.playlist_position = [0, 1, 2], 2
        self.assertIsNone(once.to_api()["playlistNext"])

    def test_restore_position_accepts_only_a_consistent_record(self) -> None:
        stream = RuntimeStream(id=1, config=config(self.items))
        SessionRecoveryMixin._restore_playlist_position(stream, {"playlistOrder": [2, 0, 1], "playlistPosition": 1,
                                                                 "playlistPass": 4, "playlistOffsetUs": 12_000_000})
        self.assertEqual((stream.playlist_order, stream.playlist_position, stream.playlist_pass,
                          stream.playlist_item_offset_us), ([2, 0, 1], 1, 4, 12_000_000))
        for damaged in ({"playlistOrder": [0, 1], "playlistPosition": 0},
                        {"playlistOrder": [0, 1, 2], "playlistPosition": 3},
                        {"playlistOrder": [0, 1, 2], "playlistPosition": "1"}):
            fresh = RuntimeStream(id=2, config=config(self.items))
            fresh.playlist_item_offset_us = 99
            SessionRecoveryMixin._restore_playlist_position(fresh, damaged)
            self.assertEqual((fresh.playlist_order, fresh.playlist_position, fresh.playlist_item_offset_us), ([], 0, 0))


if __name__ == "__main__":
    unittest.main()
