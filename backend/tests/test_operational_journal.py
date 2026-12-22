from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.operational_journal import OperationalJournal


class OperationalJournalTests(unittest.TestCase):
    def test_persists_whitelisted_event_and_redacts_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operations.jsonl"
            journal = OperationalJournal(path)
            self.assertTrue(
                journal.append(
                    "lifecycle",
                    {
                        "type": "retrying",
                        "sessionId": "session-1",
                        "streamUid": "stream-1",
                        "name": "Live 1",
                        "reason": "rtmps://server/live/secret-key",
                        "streamKey": "secret-key",
                    },
                )
            )
            record = json.loads(path.read_text(encoding="utf-8"))
            serialized = json.dumps(record, ensure_ascii=False)
            self.assertEqual(record["event"], "lifecycle")
            self.assertNotIn("secret-key", serialized)
            self.assertIn("***", serialized)

    def test_speed_kind_is_kept_only_when_present(self) -> None:
        self.assertEqual(OperationalJournal._payload_for("log", {"level": "WARN", "category": "speed", "message": "m",
                                                                  "kind": "slow_reconnect", "extra": 1})["kind"], "slow_reconnect")
        self.assertNotIn("kind", OperationalJournal._payload_for("log", {"level": "INFO", "message": "m"}))

    def test_unknown_and_state_events_are_not_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operations.jsonl"
            journal = OperationalJournal(path)
            self.assertFalse(journal.append("state", {"streams": [{"streamKey": "secret"}]}))
            self.assertFalse(path.exists())

    def test_rotation_keeps_a_bounded_number_of_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "operations.jsonl"
            journal = OperationalJournal(path, max_bytes=180, backups=2)
            for index in range(30):
                journal.append("engine", {"status": "sample", "index": index})
            self.assertLessEqual(len(list(path.parent.glob("operations.jsonl*"))), 3)


if __name__ == "__main__":
    unittest.main()
