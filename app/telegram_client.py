import logging
from typing import Any

import httpx

from .config import Settings
from .meeting_summary import TELEGRAM_LIMIT, split_for_telegram
from .models import Manager

LOGGER = logging.getLogger(__name__)


class MessageNotModified(RuntimeError):
    """Telegram refused an edit because the message already shows exactly that.

    Not a failure: the message is in the state the edit asked for. It is kept
    apart from real errors so no caller retries it forever, which is what the
    sheet-edit sync did every cycle with a long follow-up whose visible part
    had not changed.
    """


class TelegramClient:
    def __init__(self, settings: Settings):
        if not settings.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")
        self.base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"

    def send_parts(
        self,
        chat_id: str,
        text: str,
        thread_id: str = "",
        reply_markup: dict | None = None,
    ) -> list[int]:
        """Send a text as one or more messages. Returns every message id, in order.

        A follow-up over Telegram's 4096-character limit goes out as several
        messages, and all their ids matter: a reply to any part must find the
        draft, and an edit must reach every part, not only the last one.
        """
        if not chat_id:
            raise ValueError("Telegram chat ID is required")
        chunks = split_for_telegram(text)
        message_ids: list[int] = []
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if thread_id:
                payload["message_thread_id"] = int(thread_id)
            # Buttons belong on the final chunk, where the reader ends up.
            if reply_markup and index == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            message_ids.append(self._call("sendMessage", payload)["message_id"])
        return message_ids

    def send_message(
        self,
        chat_id: str,
        text: str,
        thread_id: str = "",
        reply_markup: dict | None = None,
    ) -> int:
        """Send a message, splitting it if needed. Returns the last message id."""
        return self.send_parts(chat_id, text, thread_id, reply_markup)[-1]

    def edit_message(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
    ) -> bool:
        """Rewrite one message in place. False when it already showed exactly this.

        One message holds at most 4096 characters, so a long follow-up is
        edited part by part. Anything longer is cut, and the cut is logged:
        the reader never sees the rest.
        """
        if len(text) > TELEGRAM_LIMIT:
            LOGGER.warning(
                "Edit of message %s cut from %s to %s characters",
                message_id,
                len(text),
                TELEGRAM_LIMIT,
            )
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:TELEGRAM_LIMIT],
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self._call("editMessageText", payload)
        except MessageNotModified:
            return False
        return True

    def edit_reply_markup(self, chat_id: str, message_id: int, reply_markup: dict) -> bool:
        """Swap a message's buttons, leaving its text alone. False when unchanged."""
        payload = {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup}
        try:
            self._call("editMessageReplyMarkup", payload)
        except MessageNotModified:
            return False
        return True

    def set_webhook(self, url: str, secret: str) -> dict:
        """Point Telegram at a URL. This also ends any long polling on this bot."""
        return self._call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret,
                "allowed_updates": ["message", "edited_message", "callback_query"],
                "drop_pending_updates": False,
            },
        )

    def delete_webhook(self) -> dict:
        """Back to long polling."""
        return self._call("deleteWebhook", {"drop_pending_updates": False})

    def webhook_info(self) -> dict:
        return self._call("getWebhookInfo", {})

    def send_typing(self, chat_id: str) -> None:
        """Show "typing…" while the bot works on an edit."""
        self._call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    def download_file(self, file_id: str) -> bytes:
        """Fetch a file a user sent to the bot, e.g. a voice note."""
        path = self._call("getFile", {"file_id": file_id}).get("file_path", "")
        if not path:
            raise RuntimeError("Telegram getFile returned no file_path")
        url = f"{self.base_url.replace('/bot', '/file/bot', 1)}/{path}"
        # The URL carries the bot token: no httpx error may reach a log with it.
        try:
            response = httpx.get(url, timeout=40)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Telegram file download failed: {type(exc).__name__}") from None
        if response.status_code >= 400:
            raise RuntimeError(f"Telegram file download failed with {response.status_code}")
        return response.content

    def get_username(self) -> str:
        """The bot's @username, so status lines can say where to connect."""
        return self._call("getMe", {}).get("username", "")

    def delete_message(self, chat_id: str, message_id: int) -> None:
        """Remove one of the bot's own messages (Telegram allows this for 48h)."""
        self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        self._call("answerCallbackQuery", payload)

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        response = httpx.post(
            f"{self.base_url}/getUpdates",
            json={
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "edited_message", "callback_query"],
            },
            timeout=timeout + 10,
        )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram rejected getUpdates: {result}")
        return result["result"]

    def send_followup(self, manager: Manager, text: str) -> int:
        if not manager.telegram_chat_id:
            raise ValueError(f"No Telegram chat ID configured for {manager.manager_name}")
        return self.send_message(manager.telegram_chat_id, text, manager.telegram_thread_id)

    def _call(self, method: str, payload: dict) -> dict:
        response = httpx.post(f"{self.base_url}/{method}", json=payload, timeout=40)
        # Never `raise_for_status()` here: httpx puts the request URL in the
        # message, and our URL carries the bot token. One 400 would print the
        # token into Cloud Logging, where it is enough to take the bot over.
        if response.status_code >= 400:
            if "message is not modified" in _description(response):
                raise MessageNotModified(f"Telegram {method}: message is not modified")
            raise RuntimeError(
                f"Telegram {method} failed with {response.status_code}: {response.text[:300]}"
            )
        result = response.json()
        if not result.get("ok"):
            raise RuntimeError(f"Telegram rejected {method}: {result}")
        return result.get("result", {})


def _description(response: httpx.Response) -> str:
    """Telegram's own explanation of a refusal, or "" when the body is not JSON."""
    try:
        return str(response.json().get("description", ""))
    except ValueError:
        return ""
