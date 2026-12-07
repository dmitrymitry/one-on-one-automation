import logging
import threading
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from .draft_edits import INSTRUCTION, UNCLEAR, EditRefused
from .llm_analyzer import describe_failure
from .service import VegasAutomationService

LOGGER = logging.getLogger(__name__)

# Gemini takes an inline request up to 20 MB, and encoding grows audio by a
# third. A voice minute is about 0.25 MB.
MAX_VOICE_BYTES = 10 * 1024 * 1024


class TelegramBot:
    """Long-polling loop: confirm a draft with the button, edit it by replying.

    Editing is a reply to the draft message. The reply carries the message id,
    which is all the bot needs to know which draft it belongs to. A reply is
    either an instruction (any voice note, or a short text) or the new text of
    the replied part. A message that is not a reply never changes a follow-up.
    """

    def __init__(self, automation: VegasAutomationService):
        self.automation = automation
        self.settings = automation.settings
        self.telegram = automation.telegram
        self.offset = 0
        self._stop = threading.Event()
        self._username = ""
        # Telegram redelivers an update that was answered too slowly, and an
        # instruction takes a model call: applied twice it would edit twice.
        self._seen_replies: deque = deque(maxlen=200)
        self._seen_lock = threading.Lock()

    def run_forever(self) -> None:
        conflicts = 0
        while not self._stop.is_set():
            try:
                for update in self.telegram.get_updates(self.offset):
                    self.offset = update["update_id"] + 1
                    self.handle(update)
                conflicts = 0
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 409:
                    LOGGER.exception("Telegram polling cycle failed")
                    self._stop.wait(5)
                    continue
                # Another instance is polling the same bot. Back off instead of
                # fighting it: whichever one the user meant to keep will win.
                conflicts += 1
                delay = min(60, 5 * conflicts)
                LOGGER.warning(
                    "Another process is polling this bot (409). Retrying in %ss. "
                    "Only one instance may poll: set ENABLE_TELEGRAM_BOT=false on the other.",
                    delay,
                )
                self._stop.wait(delay)
            except Exception:
                LOGGER.exception("Telegram polling cycle failed")
                self._stop.wait(5)

    def stop(self) -> None:
        self._stop.set()

    def handle(self, update: dict) -> None:
        # Which branch an update takes is otherwise invisible: a message that is
        # not a reply is dropped in silence, and that looks exactly like a dead
        # button. Keys only — never the text, which is the follow-up itself.
        LOGGER.info(
            "Update %s: keys=%s callback=%s reply=%s",
            update.get("update_id"),
            sorted(k for k in update if k != "update_id"),
            (update.get("callback_query") or {}).get("data", "")[:20],
            bool((update.get("message") or {}).get("reply_to_message")),
        )
        # Temporary: identify a new chat's id (e.g. a group the bot was just
        # added to) from Cloud Run logs, without printing any message text.
        chat = (
            (update.get("message") or {}).get("chat")
            or (update.get("edited_message") or {}).get("chat")
            or (update.get("my_chat_member") or {}).get("chat")
            or (update.get("chat_member") or {}).get("chat")
            or {}
        )
        if chat:
            LOGGER.info(
                "Update %s chat: id=%s type=%s title=%r",
                update.get("update_id"),
                chat.get("id"),
                chat.get("type"),
                chat.get("title", ""),
            )
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        message = update.get("message") or update.get("edited_message")
        if message:
            self._handle_message(message)

    def _ack(self, callback_id: str, text: str = "") -> None:
        """Best-effort toast. An expired query must never sink the whole update."""
        try:
            self.telegram.answer_callback(callback_id, text)
        except Exception as exc:
            LOGGER.warning("Could not answer callback %s: %s", callback_id, exc)

    def _handle_callback(self, callback: dict) -> None:
        chat_id = str(callback.get("message", {}).get("chat", {}).get("id", ""))
        data = callback.get("data", "")
        if self._is_host(chat_id) and data.startswith("confirm:"):
            self._confirm(
                chat_id,
                callback["id"],
                data.removeprefix("confirm:"),
                str(callback.get("message", {}).get("message_id", "")),
            )
        else:
            self._ack(callback["id"])

    def _confirm(
        self, chat_id: str, callback_id: str, meeting_id: str, message_id: str = ""
    ) -> None:
        """Send the follow-up exactly as it stands on screen right now."""
        # Telegram invalidates a callback query within seconds, and sending the
        # follow-up takes an LLM call plus several messages. Acknowledge first,
        # then work: the real outcome arrives as a status message anyway.
        self._ack(callback_id, "Надсилаю…")
        try:
            result = self.automation.send_meeting_summary(meeting_id, message_id)
        except Exception:
            LOGGER.exception("Could not send summary for %s", meeting_id)
            self._ack(callback_id, "Не вдалося надіслати")
            self.telegram.send_message(chat_id, "Не вдалося надіслати фоллоуап, глянь логи.")
            return
        status = result.get("status")
        if status == "superseded":
            self._ack(callback_id, "Це стара версія")
            self._tell_host(
                chat_id,
                "Це кнопка старої версії чернетки. Нічого не надіслано. Натисни "
                "«Підтвердити» під новою чернеткою внизу чату.",
            )
            return
        if status == "already_sent":
            self._ack(callback_id, "Уже надіслано раніше")
            return
        # One terse line per recipient: who, when, what happened.
        stamp = datetime.now(ZoneInfo(self.settings.app_timezone)).strftime("%H:%M")
        delivered = result.get("delivered", [])
        lines = []
        # The date only means something next to a delivery line.
        if delivered and result.get("meeting_date"):
            lines.append(f"Фоллоуап від {result['meeting_date']}")
        lines += [f"{who} {stamp} доставлено" for who in delivered]
        missing = result.get("failed", [])
        if missing:
            handle = self._bot_handle()
            where = f"написати боту {handle}" if handle else "написати боту"
            lines += [f"{who} — не підключений, має {where}" for who in missing]
        cal = result.get("calendar") or {}
        if cal.get("created"):
            note = f"У календар: {cal['created']}"
            if cal.get("without_deadline"):
                note += f" (без строку: {cal['without_deadline']})"
            lines.append(note)
        elif cal.get("reason") == "extraction":
            # Not a calendar problem: the tasks never got pulled out of the text.
            lines.append(f"У календар не додано: задачі не витягнуто, {cal.get('error', '')}")
        elif cal.get("status") == "failed":
            lines.append("У календар не додано: немає прав або помилка, глянь логи")
        self._ack(callback_id, "Надіслано" if status == "sent" else "Не дійшло")
        self.telegram.send_message(chat_id, "\n".join(lines) or "Нікому надсилати")

    def _handle_message(self, message: dict) -> None:
        chat_id = str(message.get("chat", {}).get("id", ""))
        text = (message.get("text") or "").strip()
        voice = message.get("voice") or {}
        if not chat_id or not (text or voice):
            return
        if not self._is_host(chat_id):
            # Onboarding is a PM starting a private DM with the bot. A message
            # from a group (e.g. a risk-alerts channel the bot was added to
            # for something else entirely) must never trigger the "what's
            # your nick" onboarding flow into that group.
            if text and message.get("chat", {}).get("type") == "private":
                self._onboard(chat_id, text, message.get("from") or {})
            return
        replied = message.get("reply_to_message") or {}
        if not replied:
            if voice:
                self._tell_host(
                    chat_id, "Щоб правити голосом, надішли голосове відповіддю на чернетку."
                )
            return
        # Before the draft lookup: a handled instruction has already replaced the
        # message it replied to, and a retry would be told that is not a draft.
        if self._already_taken(message):
            return
        replied_id = str(replied.get("message_id"))
        record = self.automation.sheets.get_meeting_by_message_id(replied_id)
        if not record:
            # Silence here reads as "the edit was lost". Say what to reply to.
            self.telegram.send_message(
                chat_id,
                "Це не чернетка фоллоуапу. Щоб правити, відповідай на саму "
                "чернетку (довгу — на ту її частину, яку правиш).",
            )
            return
        if record.get("summary_status") == "sent":
            self.telegram.send_message(chat_id, "Цей фоллоуап уже надіслано, правити нема чого.")
            return
        try:
            kind = (
                INSTRUCTION
                if voice
                else self.automation.classify_reply(record, text, replied_id)
            )
            if kind == INSTRUCTION:
                self._instruct(chat_id, record["meeting_id"], replied, text, voice)
                return
            if kind == UNCLEAR:
                self._tell_host(
                    chat_id,
                    "Не зрозумів, це новий текст чи вказівка. Нічого не змінив. Щоб "
                    "замінити частину цим текстом, надішли його ще раз із першим рядком "
                    "«Заміна». Щоб дати вказівку, напиши коротко: «прибери задачу 5.2».",
                )
                return
            edited = self.automation.apply_summary_edit(record["meeting_id"], text, replied_id)
        except ValueError as exc:
            # A refusal the host can act on, e.g. text from another meeting.
            self.telegram.send_message(chat_id, str(exc))
            return
        except Exception:
            LOGGER.exception("Could not apply summary edit for %s", record.get("meeting_id"))
            self.telegram.send_message(chat_id, "Не вдалося зберегти правку, глянь логи.")
            return
        # The re-issued draft looks identical to the old one and the old one just
        # vanishes, so without a word there is no way to tell it worked.
        stamp = datetime.now(ZoneInfo(self.settings.app_timezone)).strftime("%H:%M")
        # In a long draft a reply replaces one part only: say which, so pasting
        # the whole follow-up into one part never goes unnoticed.
        parts = (edited or {}).get("parts", 1)
        what = f"правку частини {edited['part']} з {parts}" if parts > 1 else "правку"
        self.telegram.send_message(chat_id, f"{stamp} {what} збережено")

    def _already_taken(self, message: dict) -> bool:
        """Claim this reply; a redelivery running beside us gets "taken"."""
        if not message.get("message_id"):
            return False
        key = _reply_key(message)
        with self._seen_lock:
            if key in self._seen_replies:
                return True
            self._seen_replies.append(key)
        return False

    def _instruct(
        self, chat_id: str, meeting_id: str, replied: dict, text: str, voice: dict
    ) -> None:
        """Have the model carry out the wish, then say what it changed."""
        if voice and not self.automation.voice_edits_supported():
            self._tell_host(
                chat_id, "З цією моделлю голосові правки не працюють. Напиши вказівку текстом."
            )
            return
        if (voice.get("file_size") or 0) > MAX_VOICE_BYTES:
            self._tell_host(chat_id, "Голосове завелике. Надиктуй коротше.")
            return
        try:
            self.telegram.send_typing(chat_id)
        except Exception:
            LOGGER.warning("Could not show the typing status")
        try:
            audio = self.telegram.download_file(voice["file_id"]) if voice else None
            result = self.automation.edit_summary_by_instruction(
                meeting_id,
                text,
                audio,
                voice.get("mime_type") or "audio/ogg",
                str(replied.get("message_id")),
                replied.get("text") or "",
            )
        except EditRefused as exc:
            self._tell_host(chat_id, str(exc))
            return
        except Exception as exc:
            LOGGER.exception("Could not edit summary %s by instruction", meeting_id)
            self._tell_host(chat_id, f"Правку не застосовано: {describe_failure(exc)}")
            return
        lines = []
        # What the bot heard: a misheard name or number shows up right here.
        if result.get("heard"):
            lines.append(f"Почув: «{result['heard']}»")
        if result.get("status") == "applied":
            stamp = datetime.now(ZoneInfo(self.settings.app_timezone)).strftime("%H:%M")
            lines.append(f"{stamp} правки застосовано:")
            lines += [f"— {change}" for change in result.get("changes", [])]
            if result.get("recipients"):
                lines.append(f"Тепер фоллоуап отримають: {', '.join(result['recipients'])}")
        elif result.get("status") == "unchanged":
            lines.append("Текст не змінився: у чернетці вже так.")
        else:
            question = result.get("question") or "Не зрозумів, що змінити."
            lines.append(f"Правку не застосовано. {question}")
            lines.append("Відповідай на чернетку ще раз.")
        self._tell_host(chat_id, "\n".join(lines))

    def _tell_host(self, chat_id: str, text: str) -> None:
        """Answer in the topic where the draft lives."""
        self.telegram.send_message(chat_id, text, self.settings.host_telegram_thread_id)

    def _onboard(self, chat_id: str, text: str, sender: dict) -> None:
        """A participant connects: ask for their handle, then bind their chat.

        Stateless on purpose: the first message ("/start", "hi") matches no
        handle and gets the instructions; the next one is tried as a handle.
        """
        sheets = self.automation.sheets
        try:
            if sheets.manager_for_chat(chat_id):
                self.telegram.send_message(
                    chat_id, "Ти вже підключений, фоллоуапи приходитимуть сюди."
                )
                return
            handle = text.lstrip("@").strip()
            status, name = (
                ("unknown", "")
                if handle.startswith("/")
                else sheets.bind_manager_chat(handle, chat_id)
            )
        except Exception:
            LOGGER.exception("Onboarding failed for chat %s", chat_id)
            self.telegram.send_message(chat_id, "Щось пішло не так, спробуй ще раз пізніше.")
            return
        if status == "bound":
            self.telegram.send_message(
                chat_id, f"Готово, {name}. Фоллоуапи й нагадування приходитимуть сюди."
            )
            who = sender.get("username")
            who = (
                f"@{who}"
                if who
                else " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")]))
            )
            self.telegram.send_message(
                self.settings.host_telegram_chat_id, f"Підключився: {name} ← {who or chat_id}"
            )
        elif status == "already_bound":
            self.telegram.send_message(chat_id, "Ти вже підключений, фоллоуапи приходитимуть сюди.")
        elif status == "taken":
            self.telegram.send_message(
                chat_id,
                f"Нік {name} уже прив'язаний до іншого чату. Напиши Дмитру, він розбереться.",
            )
        else:
            self.telegram.send_message(
                chat_id,
                "Привіт. Щоб отримувати фоллоуапи, напиши свій нік як в ПУПі.",
            )

    def _bot_handle(self) -> str:
        if not self._username:
            try:
                self._username = self.telegram.get_username()
            except Exception:
                LOGGER.warning("Could not resolve bot username via getMe")
        return f"@{self._username}" if self._username else ""

    def _is_host(self, chat_id: str) -> bool:
        return bool(chat_id) and chat_id == self.settings.host_telegram_chat_id


def _reply_key(message: dict) -> tuple:
    """The same for a redelivered message, new for an edited one."""
    voice = message.get("voice") or {}
    return (
        message.get("message_id"),
        message.get("edit_date", 0),
        voice.get("file_unique_id") or (message.get("text") or "").strip(),
    )
