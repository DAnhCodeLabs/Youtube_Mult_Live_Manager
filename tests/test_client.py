from __future__ import annotations

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from streamnexa_ui.client import ENGINE_PROTOCOL_VERSION, REQUIRED_CAPABILITIES, EngineClient, request_timeout_seconds
from streamnexa_ui.contract import build_stream_input, combine_duration, compact_text, paginate, validate_start_at


class ClientContractTests(unittest.TestCase):
    def test_pagination_never_requires_a_scrollbar(self) -> None:
        visible, page, pages = paginate(list(range(13)), 99, 5)
        self.assertEqual(visible, [10, 11, 12])
        self.assertEqual(page, 2)
        self.assertEqual(pages, 3)

    def test_compact_text_preserves_width_contract(self) -> None:
        self.assertEqual(compact_text("abc", 5), "abc")
        self.assertEqual(compact_text("abcdefgh", 5), "abcd…")

    def test_date_and_millisecond_contract_matches_backend(self) -> None:
        self.assertEqual(validate_start_at("07-10-2026", "09:08:07"), "07-10-2026 09:08:07")
        self.assertEqual(combine_duration("01:02:03", "7"), "01:02:03.007")
        with self.assertRaises(ValueError):
            validate_start_at("31-02-2026", "09:00:00")

    def test_stream_input_is_copy_only_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            video = Path(temporary) / "source.mp4"
            video.write_bytes(b"media")
            result = build_stream_input(
                {
                    "name": "Live 1",
                    "video": str(video),
                    "streamKey": "secret",
                    "schedule": True,
                    "date": "07-10-2026",
                    "time": "12:00:00",
                    "duration": "01:00:00",
                    "durationMs": "0",
                    "run247": False,
                    "bitrate": "30M",
                }
            )
        self.assertEqual(result["mode"], "Copy")
        self.assertEqual(result["duration"], "01:00:00.000")


class PlaylistContractTests(unittest.TestCase):
    def test_playlist_input_is_validated_and_mirrors_the_first_video(self):
        with tempfile.TemporaryDirectory() as directory:
            videos = []
            for name in ("a.mp4", "b.mp4"):
                path = Path(directory, name)
                path.write_bytes(b"x")
                videos.append(str(path))
            base = {"name": "L", "streamKey": "k", "date": "01-01-2030", "time": "10:00:00", "duration": "01:00:00",
                    "usePlaylist": True, "playlistOrder": "shuffle"}
            payload = build_stream_input({**base, "playlist": videos}, require_local_file=True)
            self.assertEqual((payload["video"], payload["playlist"], payload["playlistOrder"]), (videos[0], videos, "shuffle"))
            for bad, message in (([videos[0]], "ít nhất 2"), ([videos[0], str(Path(directory, "x.mp4"))], "x.mp4")):
                with self.assertRaises(ValueError) as raised:
                    build_stream_input({**base, "playlist": bad}, require_local_file=True)
                self.assertIn(message, str(raised.exception))
            single = build_stream_input({**base, "usePlaylist": False, "video": videos[0], "playlist": videos})
            self.assertEqual(single["playlist"], [])
            with self.assertRaises(ValueError):
                build_stream_input({**base, "playlist": videos, "playlistOrder": "random"})


class EngineClientTests(unittest.TestCase):
    def test_media_preflight_commands_receive_extended_default_timeout(self) -> None:
        self.assertEqual(request_timeout_seconds("add"), 120.0)
        self.assertEqual(request_timeout_seconds("update"), 120.0)
        self.assertEqual(request_timeout_seconds("list"), 30.0)
        self.assertEqual(request_timeout_seconds("add", 2.0), 2.0)

    def test_authenticated_client_routes_events_and_correlated_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            token_file = Path(temporary) / "engine.token"
            token_file.write_text("x" * 64, encoding="utf-8")
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            server_error: list[BaseException] = []

            def server() -> None:
                try:
                    connection, _address = listener.accept()
                    with connection:
                        reader = connection.makefile("rb")
                        hello = json.loads(reader.readline().decode("utf-8"))
                        self.assertEqual(hello, {"type": "hello", "token": "x" * 64})
                        ready = {
                            "event": "ready",
                            "payload": {
                                "protocolVersion": ENGINE_PROTOCOL_VERSION,
                                "capabilities": sorted(REQUIRED_CAPABILITIES),
                            },
                        }
                        connection.sendall((json.dumps(ready) + "\n").encode())
                        connection.sendall((json.dumps({"event": "state", "payload": {"streams": []}}) + "\n").encode())
                        request = json.loads(reader.readline().decode("utf-8"))
                        response = {"id": request["id"], "ok": True, "result": {"streams": []}}
                        connection.sendall((json.dumps(response) + "\n").encode())
                except BaseException as exc:  # pragma: no cover - surfaced below
                    server_error.append(exc)
                finally:
                    listener.close()

            thread = threading.Thread(target=server, daemon=True)
            thread.start()
            events: list[str] = []
            client = EngineClient(token_file, port=port, on_event=lambda event, _payload: events.append(event))
            client.start()
            self.assertTrue(client.wait_ready(2))
            self.assertEqual(client.request("list", timeout=2), {"streams": []})
            client.close()
            thread.join(timeout=2)
            if server_error:
                raise server_error[0]
            self.assertIn("ready", events)
            self.assertIn("state", events)

