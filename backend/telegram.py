from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from . import secret_box
from .atomic_store import write_json_atomic
from .notifications import format_connection_test, plain_text

# Alerts use bold/italic markup; links never unfurl into previews.
HTML_OPTIONS = {"parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}


# Service nghiệp vụ duy nhất cho verify/discover/save/test, token mã hóa DPAPI và response tuyệt đối
# không trả bí mật về renderer.
BOT_API_ROOT = "https://api.telegram.org"
TOKEN_PATTERN = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,100}$")
CHAT_ID_PATTERN = re.compile(r"^(?:-?\d{5,30}|@[A-Za-z][A-Za-z0-9_]{4,31})$")
DPAPI_DESCRIPTION = "StreamNexa Telegram Bot Token"
DPAPI_ENTROPY = b"StreamNexa.Telegram.Settings.V1"


class TelegramFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class TelegramCredentials:
    token: str
    chat_id: str
    enabled: bool
    bot_username: str = ""
    chat_title: str = ""
    updated_at: str = ""


def protect_secret(value: str) -> str:
    try:
        # Same flags, entropy and base64 envelope as every stored token so far.
        return secret_box.protect(value, entropy=DPAPI_ENTROPY, description=DPAPI_DESCRIPTION,
                                  flags=secret_box.CRYPTPROTECT_LOCAL_MACHINE)
    except secret_box.SecretBoxError as exc:
        code = "TELEGRAM_STORAGE_UNSUPPORTED" if exc.code == "SECRET_STORAGE_UNSUPPORTED" else "TELEGRAM_ENCRYPT_FAILED"
        raise TelegramFailure(code, "Không thể mã hóa Bot Token trên VPS.") from exc


def unprotect_secret(value: str) -> str:
    try:
        return secret_box.unprotect(value, entropy=DPAPI_ENTROPY)
    except secret_box.SecretBoxError as exc:
        code = {"SECRET_STORAGE_UNSUPPORTED": "TELEGRAM_STORAGE_UNSUPPORTED",
                "SECRET_CORRUPT": "TELEGRAM_CONFIG_CORRUPT"}.get(exc.code, "TELEGRAM_DECRYPT_FAILED")
        message = "Cấu hình Telegram đã hỏng." if code == "TELEGRAM_CONFIG_CORRUPT" else "Bot Token không thể giải mã trên VPS này."
        raise TelegramFailure(code, message) from exc


class TelegramConfigStore:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()

    @property
    def has_record(self) -> bool:
        return self.path.is_file()

    def load(self) -> TelegramCredentials | None:
        if not self.path.is_file():
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TelegramFailure("TELEGRAM_CONFIG_CORRUPT", "Không thể đọc cấu hình Telegram.") from exc
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise TelegramFailure("TELEGRAM_CONFIG_CORRUPT", "Phiên bản cấu hình Telegram không hợp lệ.")
        if payload.get("removed") is True:
            return None
        encrypted = payload.get("encryptedToken")
        chat_id = str(payload.get("chatId") or "").strip()
        if not isinstance(encrypted, str) or not encrypted or not CHAT_ID_PATTERN.fullmatch(chat_id):
            raise TelegramFailure("TELEGRAM_CONFIG_CORRUPT", "Cấu hình Telegram thiếu dữ liệu hợp lệ.")
        token = unprotect_secret(encrypted)
        validate_token(token)
        return TelegramCredentials(
            token=token,
            chat_id=chat_id,
            enabled=bool(payload.get("enabled", True)),
            bot_username=str(payload.get("botUsername") or ""),
            chat_title=str(payload.get("chatTitle") or ""),
            updated_at=str(payload.get("updatedAt") or ""),
        )

    def save(self, credentials: TelegramCredentials) -> None:
        validate_token(credentials.token)
        validate_chat_id(credentials.chat_id)
        payload = {
            "version": 1,
            "encryptedToken": protect_secret(credentials.token),
            "chatId": credentials.chat_id,
            "enabled": credentials.enabled,
            "botUsername": credentials.bot_username,
            "chatTitle": credentials.chat_title,
            "updatedAt": credentials.updated_at or datetime.now().isoformat(timespec="seconds"),
        }
        self._write(payload)

    def remove(self) -> None:
        # Tombstone ngăn biến môi trường legacy tự migrate lại sau reboot.
        self._write({"version": 1, "removed": True, "updatedAt": datetime.now().isoformat(timespec="seconds")})

    def _write(self, payload: dict[str, Any]) -> None:
        # DACL riêng tư áp dụng qua Windows API cho mọi tài khoản, trước khi ghi ciphertext; không
        # còn tiến trình con.
        try:
            write_json_atomic(self.path, payload, indent=None, separators=(",", ":"), trailing_newline=False)
        except OSError as exc:
            raise TelegramFailure("TELEGRAM_SAVE_FAILED", "Không thể lưu cấu hình Telegram trên VPS.") from exc


def validate_token(token: str) -> str:
    normalized = token.strip()
    if not TOKEN_PATTERN.fullmatch(normalized):
        raise TelegramFailure("TELEGRAM_TOKEN_INVALID", "Bot Token không đúng định dạng do BotFather cung cấp.")
    return normalized


def validate_chat_id(chat_id: str) -> str:
    normalized = chat_id.strip()
    if not CHAT_ID_PATTERN.fullmatch(normalized):
        raise TelegramFailure("TELEGRAM_CHAT_ID_INVALID", "Chat ID phải là số Telegram hợp lệ hoặc @username của kênh.")
    return normalized


class TelegramApiClient:
    def call(self, token: str, method: str, payload: dict[str, Any] | None = None) -> Any:
        token = validate_token(token)
        try:
            response = requests.post(
                f"{BOT_API_ROOT}/bot{token}/{method}",
                json=payload or {},
                timeout=(5, 15),
            )
        except requests.Timeout as exc:
            raise TelegramFailure("TELEGRAM_TIMEOUT", "Telegram phản hồi quá chậm. Hãy kiểm tra mạng VPS.") from exc
        except requests.RequestException as exc:
            raise TelegramFailure("TELEGRAM_NETWORK_ERROR", "Không thể kết nối Telegram Bot API từ VPS.") from exc
        try:
            body = response.json()
        except (ValueError, requests.JSONDecodeError) as exc:
            raise TelegramFailure("TELEGRAM_RESPONSE_INVALID", "Telegram trả về dữ liệu không hợp lệ.") from exc
        if response.status_code == 429:
            parameters = body.get("parameters") if isinstance(body, dict) else None
            raw_retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            try:
                retry_after = max(1.0, min(300.0, float(raw_retry_after)))
            except (TypeError, ValueError):
                retry_after = 30.0
            raise TelegramFailure(
                "TELEGRAM_RATE_LIMIT",
                "Telegram đang giới hạn yêu cầu. Hệ thống sẽ tự gửi lại.",
                retry_after=retry_after,
            )
        if response.status_code in {401, 404}:
            raise TelegramFailure("TELEGRAM_TOKEN_REJECTED", "Telegram từ chối Bot Token. Hãy sao chép lại từ BotFather.")
        if response.status_code == 409:
            raise TelegramFailure(
                "TELEGRAM_WEBHOOK_CONFLICT",
                "Bot đang dùng webhook ở hệ thống khác nên không thể tự tìm Chat ID. Hãy nhập Chat ID thủ công.",
            )
        if response.status_code >= 500:
            raise TelegramFailure(
                "TELEGRAM_SERVER_ERROR",
                "Telegram đang tạm gián đoạn. Hệ thống sẽ tự gửi lại.",
            )
        if not isinstance(body, dict) or body.get("ok") is not True:
            description = str(body.get("description") or "") if isinstance(body, dict) else ""
            if "can't parse entities" in description.casefold():
                raise TelegramFailure("TELEGRAM_FORMAT_ERROR", "Telegram không đọc được định dạng tin nhắn.")
            if "chat not found" in description.casefold() or "bot was blocked" in description.casefold():
                raise TelegramFailure("TELEGRAM_CHAT_UNAVAILABLE", "Bot chưa truy cập được cuộc trò chuyện. Hãy gửi /start cho bot rồi thử lại.")
            raise TelegramFailure("TELEGRAM_API_ERROR", "Telegram từ chối yêu cầu. Hãy kiểm tra cấu hình bot.")
        return body.get("result")


class TelegramService:
    def __init__(self, path: Path, client: TelegramApiClient | None = None) -> None:
        self.store = TelegramConfigStore(path)
        self.client = client or TelegramApiClient()
        self._migrate_environment()

    def _migrate_environment(self) -> None:
        if self.store.has_record:
            return
        token = os.environ.get("YTML_TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("YTML_TELEGRAM_CHAT_ID", "").strip()
        try:
            if token and chat_id:
                self.store.save(TelegramCredentials(token, chat_id, True))
        except TelegramFailure:
            # Cấu hình legacy sai không được làm engine mất khả năng khởi động.
            return

    def status(self) -> dict[str, Any]:
        credentials = self.store.load()
        return {
            "configured": credentials is not None,
            "enabled": credentials.enabled if credentials else False,
            "chatId": credentials.chat_id if credentials else "",
            "botUsername": credentials.bot_username if credentials else "",
            "chatTitle": credentials.chat_title if credentials else "",
            "updatedAt": credentials.updated_at if credentials else "",
        }

    def _resolve_token(self, supplied: Any) -> str:
        value = str(supplied or "").strip()
        if value:
            return validate_token(value)
        credentials = self.store.load()
        if credentials is None:
            raise TelegramFailure("TELEGRAM_TOKEN_REQUIRED", "Hãy nhập Bot Token trước.")
        return credentials.token

    def _resolve_chat_id(self, supplied: Any) -> str:
        value = str(supplied or "").strip()
        if value:
            return validate_chat_id(value)
        credentials = self.store.load()
        if credentials is None:
            raise TelegramFailure("TELEGRAM_CHAT_ID_REQUIRED", "Hãy nhập Chat ID trước.")
        return credentials.chat_id

    async def verify(self, token: Any) -> dict[str, Any]:
        resolved = self._resolve_token(token)
        bot = await asyncio.to_thread(self.client.call, resolved, "getMe", {})
        if not isinstance(bot, dict):
            raise TelegramFailure("TELEGRAM_RESPONSE_INVALID", "Không đọc được thông tin bot.")
        return {
            "id": str(bot.get("id") or ""),
            "username": str(bot.get("username") or ""),
            "name": " ".join(filter(None, [str(bot.get("first_name") or ""), str(bot.get("last_name") or "")])).strip(),
        }

    async def discover_chats(self, token: Any) -> dict[str, Any]:
        resolved = self._resolve_token(token)
        updates = await asyncio.to_thread(
            self.client.call,
            resolved,
            "getUpdates",
            {"offset": -100, "limit": 100, "timeout": 0, "allowed_updates": ["message", "channel_post", "my_chat_member"]},
        )
        # Updates arrive oldest first: the last sighting of a chat decides its recency.
        chats: dict[str, dict[str, str]] = {}
        for update in updates if isinstance(updates, list) else []:
            if not isinstance(update, dict):
                continue
            key = next((name for name in ("message", "channel_post", "my_chat_member") if isinstance(update.get(name), dict)), None)
            container = update.get(key) if key else None
            chat = container.get("chat") if isinstance(container, dict) else None
            if not isinstance(chat, dict) or chat.get("id") is None:
                continue
            chat_id = str(chat["id"])
            chats.pop(chat_id, None)
            if key == "my_chat_member":
                status = str(((container.get("new_chat_member") or {}).get("status")) or "")
                if status in {"left", "kicked"}:
                    continue  # the bot was removed: never suggest that chat
            migrated = container.get("migrate_to_chat_id") if key == "message" else None
            if migrated is not None:
                # Group upgraded to a supergroup: only the new id still accepts messages.
                chat_id = str(migrated)
                chats.pop(chat_id, None)
                chat = {**chat, "type": "supergroup"}
            title = str(chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) or chat_id)
            chats[chat_id] = {"chatId": chat_id, "title": title, "type": str(chat.get("type") or "unknown")}
        newest = list(reversed(list(chats.values())))[:10]
        shared = [chat for chat in newest if chat["type"] in {"group", "supergroup", "channel"}]
        recommended = (shared or newest or [{"chatId": ""}])[0]["chatId"]
        return {"chats": newest, "recommended": recommended}

    async def save(self, token: Any, chat_id: Any, enabled: bool) -> dict[str, Any]:
        resolved_token = self._resolve_token(token)
        resolved_chat = self._resolve_chat_id(chat_id)
        bot, chat = await asyncio.gather(
            asyncio.to_thread(self.client.call, resolved_token, "getMe", {}),
            asyncio.to_thread(self.client.call, resolved_token, "getChat", {"chat_id": resolved_chat}),
        )
        if not isinstance(bot, dict) or not isinstance(chat, dict):
            raise TelegramFailure("TELEGRAM_RESPONSE_INVALID", "Không xác minh được bot hoặc cuộc trò chuyện.")
        credentials = TelegramCredentials(
            token=resolved_token,
            chat_id=resolved_chat,
            enabled=bool(enabled),
            bot_username=str(bot.get("username") or ""),
            chat_title=str(chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) or resolved_chat),
            updated_at=datetime.now().isoformat(timespec="seconds"),
        )
        await asyncio.to_thread(self.store.save, credentials)
        return self.status()

    async def test(self, token: Any, chat_id: Any) -> dict[str, Any]:
        resolved_token = self._resolve_token(token)
        resolved_chat = self._resolve_chat_id(chat_id)
        result = await asyncio.to_thread(
            self.client.call,
            resolved_token,
            "sendMessage",
            # Mẫu ba dòng ngắn, nhìn là nhận ra ngay trạng thái kết nối mà không làm lộ Bot Token
            # hoặc Chat ID.
            {"chat_id": resolved_chat, "text": format_connection_test(), **HTML_OPTIONS},
        )
        return {"sent": True, "messageId": str(result.get("message_id") or "") if isinstance(result, dict) else ""}

    async def set_enabled(self, enabled: bool) -> dict[str, Any]:
        credentials = self.store.load()
        if credentials is None:
            raise TelegramFailure("TELEGRAM_NOT_CONFIGURED", "Telegram chưa được cấu hình.")
        await asyncio.to_thread(
            self.store.save,
            TelegramCredentials(**{**asdict(credentials), "enabled": bool(enabled), "updated_at": datetime.now().isoformat(timespec="seconds")}),
        )
        return self.status()

    async def remove(self) -> dict[str, Any]:
        await asyncio.to_thread(self.store.remove)
        return self.status()

    def send_configured(self, message: str) -> bool:
        try:
            self.send_configured_or_raise(message)
            return True
        except TelegramFailure:
            return False

    def send_configured_or_raise(self, message: str) -> None:
        # API strict dành cho notification worker; wrapper bool cũ vẫn giữ để không phá
        # supervisor/consumer hiện hữu.
        credentials = self.store.load()
        if credentials is None:
            raise TelegramFailure("TELEGRAM_NOT_CONFIGURED", "Telegram chưa được cấu hình.")
        if not credentials.enabled:
            raise TelegramFailure("TELEGRAM_DISABLED", "Cảnh báo Telegram đang tắt.")
        payload = {"chat_id": credentials.chat_id, "text": message, **HTML_OPTIONS}
        if len(message) > 3900:
            payload = {"chat_id": credentials.chat_id, "text": plain_text(message)[:3900]}
        try:
            self.client.call(credentials.token, "sendMessage", payload)
        except TelegramFailure as exc:
            if exc.code != "TELEGRAM_FORMAT_ERROR":
                raise
            # Never lose an alert over markup: resend the same words as plain text.
            self.client.call(credentials.token, "sendMessage", {"chat_id": credentials.chat_id, "text": plain_text(message)[:3900]})
