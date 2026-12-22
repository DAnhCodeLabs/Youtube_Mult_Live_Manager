from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.telegram import TelegramApiClient, TelegramConfigStore, TelegramCredentials, TelegramFailure, TelegramService


TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghi"
SECOND_TOKEN = "987654321:abcdefghijklmnopqrstuvwxyz_ABCDEFGHI"


class FakeTelegramClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def call(self, token: str, method: str, payload: dict | None = None):  # type: ignore[no-untyped-def]
        self.calls.append((token, method, payload or {}))
        if method == "getMe":
            return {"id": 42, "username": "streamnexa_test_bot", "first_name": "StreamNexa"}
        if method == "getChat":
            return {"id": int((payload or {})["chat_id"]), "type": "private", "first_name": "Operator"}
        if method == "getUpdates":
            return [
                {"update_id": 1, "message": {"chat": {"id": 7491762771, "type": "private", "first_name": "Operator"}}},
                {"update_id": 2, "message": {"chat": {"id": -1001234567890, "type": "supergroup", "title": "VPS Alerts"}}},
            ]
        if method == "sendMessage":
            return {"message_id": 99}
        raise AssertionError(f"Unexpected method: {method}")


class TelegramServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "telegram-settings.json"
        self.client = FakeTelegramClient()
        with patch.dict("os.environ", {"YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""}):
            self.service = TelegramService(self.path, self.client)  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        self.temporary.cleanup()

    async def test_full_setup_flow_never_returns_or_persists_plaintext_token(self) -> None:
        bot = await self.service.verify(TOKEN)
        self.assertEqual(bot["username"], "streamnexa_test_bot")

        chats = await self.service.discover_chats(TOKEN)
        self.assertEqual({item["chatId"] for item in chats["chats"]}, {"7491762771", "-1001234567890"})

        status = await self.service.save(TOKEN, "7491762771", True)
        self.assertTrue(status["configured"])
        self.assertEqual(status["botUsername"], "streamnexa_test_bot")
        self.assertNotIn("token", json.dumps(status).casefold())
        self.assertNotIn(TOKEN, self.path.read_text(encoding="utf-8"))
        self.assertEqual(self.service.store.load().token, TOKEN)  # type: ignore[union-attr]

        sent = await self.service.test("", "")
        self.assertTrue(sent["sent"])
        self.assertEqual(self.client.calls[-1][1], "sendMessage")

    async def test_discovery_recommends_newest_shared_chat_for_auto_fill(self) -> None:
        self.assertEqual((await self.service.discover_chats(TOKEN))["recommended"], "-1001234567890")
        updates = [
            {"update_id": 1, "message": {"chat": {"id": -100111, "type": "supergroup", "title": "Old group"}}},
            {"update_id": 2, "message": {"chat": {"id": -100222, "type": "supergroup", "title": "Removed group"}}},
            {"update_id": 3, "message": {"chat": {"id": -4001, "type": "group", "title": "Ops"}, "migrate_to_chat_id": -1009990001}},
            {"update_id": 4, "my_chat_member": {"chat": {"id": -100222, "type": "supergroup", "title": "Removed group"},
                                                "new_chat_member": {"status": "kicked"}}},
            {"update_id": 5, "message": {"chat": {"id": 7491762771, "type": "private", "first_name": "Operator"}}},
            {"update_id": 6, "message": {"chat": {"id": -100111, "type": "supergroup", "title": "Old group"}}},
        ]
        with patch.object(self.client, "call", return_value=updates):
            result = await self.service.discover_chats(TOKEN)
        # Newest first; the removed chat and the pre-migration id are never offered.
        self.assertEqual([chat["chatId"] for chat in result["chats"]], ["-100111", "7491762771", "-1009990001"])
        self.assertEqual(result["recommended"], "-100111")
        with patch.object(self.client, "call", return_value=[updates[4]]):
            self.assertEqual((await self.service.discover_chats(TOKEN))["recommended"], "7491762771")
        with patch.object(self.client, "call", return_value=[]):
            self.assertEqual(await self.service.discover_chats(TOKEN), {"chats": [], "recommended": ""})

    async def test_alerts_are_sent_as_html_and_fall_back_to_plain_text(self) -> None:
        await self.service.save(TOKEN, "-1001234567890", True)
        self.service.send_configured_or_raise("✅ <b>Hoàn thành</b> · A &amp; B")
        payload = self.client.calls[-1][2]
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(payload["text"], "✅ <b>Hoàn thành</b> · A &amp; B")
        self.assertTrue(payload["link_preview_options"]["is_disabled"])
        sent = []

        def reject_markup(token, method, body=None):
            sent.append(body)
            if "parse_mode" in body:
                raise TelegramFailure("TELEGRAM_FORMAT_ERROR", "markup")
            return {"message_id": 1}

        with patch.object(self.client, "call", side_effect=reject_markup):
            self.service.send_configured_or_raise("❌ <b>Cần xử lý</b> · A &amp; B")
        self.assertEqual(sent[-1], {"chat_id": "-1001234567890", "text": "❌ Cần xử lý · A & B"})
        await self.service.test("", "")
        self.assertIn("<b>Kết nối Telegram thành công</b>", self.client.calls[-1][2]["text"])

    async def test_saved_token_can_be_replaced_or_reused_without_echo(self) -> None:
        await self.service.save(TOKEN, "7491762771", True)
        await self.service.save("", "-1001234567890", True)
        self.assertEqual(self.service.store.load().token, TOKEN)  # type: ignore[union-attr]
        await self.service.save(SECOND_TOKEN, "7491762771", True)
        self.assertEqual(self.service.store.load().token, SECOND_TOKEN)  # type: ignore[union-attr]

    async def test_enable_toggle_controls_dynamic_alert_delivery(self) -> None:
        await self.service.save(TOKEN, "7491762771", True)
        self.assertTrue(self.service.send_configured("warning"))
        await self.service.set_enabled(False)
        before = len(self.client.calls)
        self.assertFalse(self.service.send_configured("should not send"))
        self.assertEqual(len(self.client.calls), before)

    async def test_remove_writes_tombstone_and_prevents_legacy_remigration(self) -> None:
        await self.service.save(TOKEN, "7491762771", True)
        status = await self.service.remove()
        self.assertFalse(status["configured"])
        self.assertTrue(self.path.is_file())
        with patch.dict(
            "os.environ",
            {"YTML_TELEGRAM_BOT_TOKEN": SECOND_TOKEN, "YTML_TELEGRAM_CHAT_ID": "7491762771"},
        ):
            restarted = TelegramService(self.path, self.client)  # type: ignore[arg-type]
        self.assertFalse(restarted.status()["configured"])

    async def test_invalid_values_fail_before_network_or_disk(self) -> None:
        with self.assertRaises(TelegramFailure) as token_error:
            await self.service.verify("not-a-token")
        self.assertEqual(token_error.exception.code, "TELEGRAM_TOKEN_INVALID")
        with self.assertRaises(TelegramFailure) as chat_error:
            await self.service.save(TOKEN, "abc", True)
        self.assertEqual(chat_error.exception.code, "TELEGRAM_CHAT_ID_INVALID")
        self.assertFalse(self.path.exists())

    async def test_environment_configuration_is_migrated_to_dpapi_once(self) -> None:
        migrated_path = Path(self.temporary.name) / "migrated.json"
        with patch.dict(
            "os.environ",
            {"YTML_TELEGRAM_BOT_TOKEN": TOKEN, "YTML_TELEGRAM_CHAT_ID": "7491762771"},
        ):
            migrated = TelegramService(migrated_path, self.client)  # type: ignore[arg-type]
        self.assertTrue(migrated.status()["configured"])
        self.assertNotIn(TOKEN, migrated_path.read_text(encoding="utf-8"))


class TelegramConfigStoreTests(unittest.TestCase):
    def test_corrupt_record_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "telegram-settings.json"
            path.write_text('{"version":1,"encryptedToken":"bad","chatId":"7491762771"}', encoding="utf-8")
            with self.assertRaises(TelegramFailure):
                TelegramConfigStore(path).load()

    def test_store_round_trip_uses_machine_dpapi(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "telegram-settings.json"
            store = TelegramConfigStore(path)
            store.save(TelegramCredentials(TOKEN, "7491762771", True))
            loaded = store.load()
            self.assertIsNotNone(loaded)
            self.assertEqual((loaded.token, loaded.chat_id, loaded.enabled), (TOKEN, "7491762771", True))  # type: ignore[union-attr]
            self.assertTrue(loaded.updated_at)  # type: ignore[union-attr]


class TelegramApiClientTests(unittest.TestCase):
    def test_rate_limit_exposes_bounded_retry_after(self) -> None:
        response = Mock(status_code=429)
        response.json.return_value = {"ok": False, "parameters": {"retry_after": 17}}
        with patch("backend.telegram.requests.post", return_value=response):
            with self.assertRaises(TelegramFailure) as raised:
                TelegramApiClient().call(TOKEN, "sendMessage", {"chat_id": "7491762771", "text": "test"})
        self.assertEqual(raised.exception.code, "TELEGRAM_RATE_LIMIT")
        self.assertEqual(raised.exception.retry_after, 17.0)

    def test_server_error_is_retryable_code(self) -> None:
        response = Mock(status_code=503)
        response.json.return_value = {"ok": False, "description": "temporarily unavailable"}
        with patch("backend.telegram.requests.post", return_value=response):
            with self.assertRaises(TelegramFailure) as raised:
                TelegramApiClient().call(TOKEN, "sendMessage", {"chat_id": "7491762771", "text": "test"})
        self.assertEqual(raised.exception.code, "TELEGRAM_SERVER_ERROR")


if __name__ == "__main__":
    unittest.main()
