import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from zoneinfo import ZoneInfo

from .calendar_client import GoogleCalendarClient
from .config import Settings
from .draft_edits import (
    NEW_TEXT,
    UNCLEAR,
    EditRefused,
    apply_line_edits,
    number_lines,
    opens_with_header,
    renumber,
    reply_kind,
    strip_replace_word,
)
from .followup import (
    build_calendar_agenda,
    build_participant_reminder,
    build_reminder,
    extract_calendar_agenda,
    merge_calendar_notes,
)
from .gmail_client import GmailTranscriptClient
from .llm_analyzer import FORBIDDEN_CHARS, LLMAnalyzer, describe_failure
from .meeting_matcher import match_manager, mentions_manager, normalize_text
from .meeting_summary import (
    build_meeting_summary,
    recipients_after_edit,
    split_for_telegram,
    summary_recipients,
)
from .models import CalendarMeeting, Manager, MeetingReminder
from .sheets_store import GoogleSheetsStore, join_message_ids, split_message_ids
from .telegram_client import TelegramClient

LOGGER = logging.getLogger(__name__)

# First line of a follow-up: its date, "28.09.26" (Rule 2).
FOLLOWUP_DATE_LINE = re.compile(r"^\d{2}\.\d{2}\.\d{2}\s*$")

# Alert to the host when a cycle could not produce something: what is missing,
# and how long the bot keeps retrying it on its own.
FAILURE_ALERTS = {
    "summary": (
        "Чернетку фоллоуапу не складено",
        "Бот повторює спробу сам ще {hours} год після зустрічі.",
    ),
    "reminder": ("Нагадування не надіслано", "Бот повторює спробу сам до початку зустрічі."),
}


class VegasAutomationService:
    # Voice notes sent one after another apply one after another, each to the
    # result of the one before. Not `self.lock`: a whole cycle holds that.
    _edit_lock = Lock()
    # Whoever saves or sends a draft holds this, so a follow-up can never be
    # marked sent with a text other than the one delivered. Not held while the
    # model thinks: Confirm must not wait for it.
    _draft_lock = Lock()

    def __init__(
        self,
        settings: Settings,
        calendar: GoogleCalendarClient,
        gmail: GmailTranscriptClient,
        sheets: GoogleSheetsStore,
        llm: LLMAnalyzer,
        telegram: TelegramClient,
    ):
        self.settings = settings
        self.calendar = calendar
        self.gmail = gmail
        self.sheets = sheets
        self.llm = llm
        self.telegram = telegram
        self.lock = Lock()

    def run_cycle(self) -> dict:
        if not self.within_working_hours():
            return {"skipped": "outside working hours"}
        with self.lock:
            transcript_result = self.process_transcripts()
            followup_result = self.send_followups()
            sync_result = self.sync_summary_edits()
        return {
            "transcripts": transcript_result,
            "followups": followup_result,
            "summary_sync": sync_result,
        }

    def within_working_hours(self, now: datetime | None = None) -> bool:
        """Weekdays only, and only while 1:1s can happen.

        The window opens `calendar_lookahead_minutes` before the working day so
        the cycle is already running when the day's first meetings begin.
        Reminders themselves go out a full day ahead (see reminder_horizon).
        """
        now = now or datetime.now(ZoneInfo(self.settings.app_timezone))
        if now.weekday() >= 5:  # Saturday, Sunday
            return False
        opens = now.replace(
            hour=self.settings.work_hours_start, minute=0, second=0, microsecond=0
        ) - timedelta(minutes=self.settings.calendar_lookahead_minutes)
        closes = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
            hours=self.settings.work_hours_end
        )
        return opens <= now < closes

    def process_transcripts(self) -> dict:
        now = datetime.now(timezone.utc)
        events = self.calendar.list_events(
            now - timedelta(hours=self.settings.calendar_lookback_hours), now
        )
        managers = self.sheets.get_managers()
        summary = {"seen": 0, "processed": 0, "waiting_for_transcript": 0, "failed": 0}
        for meeting in events:
            manager = match_manager(meeting, managers, self.settings.calendar_keyword_list)
            if not manager:
                continue
            summary["seen"] += 1
            if self._process_one_transcript(meeting, manager):
                summary["processed"] += 1
            else:
                summary["waiting_for_transcript"] += 1
        return summary

    def reminder_horizon(self, now: datetime) -> datetime:
        """How far ahead to reach for meetings to remind about.

        A full day ahead (reminder_lookahead_hours), but the cycle never runs on
        weekends, so a horizon that lands on Sat/Sun would leave Monday meetings
        with no reminder until Monday itself. Pushing it past the weekend means
        Friday's runs reach into Monday — the Monday 1:1 gets its day-ahead
        reminder on the last working day before it.
        """
        horizon = now + timedelta(hours=self.settings.reminder_lookahead_hours)
        local = ZoneInfo(self.settings.app_timezone)
        while horizon.astimezone(local).weekday() >= 5:  # Saturday, Sunday
            horizon += timedelta(days=1)
        return horizon

    def send_followups(self) -> dict:
        now = datetime.now(timezone.utc)
        events = self.calendar.list_events(now, self.reminder_horizon(now))
        managers = self.sheets.get_managers()
        summary = {"seen": 0, "sent": 0, "skipped": 0, "failed": 0}
        for meeting in events:
            manager = match_manager(meeting, managers, self.settings.calendar_keyword_list)
            if not manager:
                continue
            summary["seen"] += 1
            if meeting.declined and self.settings.skip_declined_meetings:
                # Not going to happen: no reminder to either side, no agenda.
                # Nothing is lost: the items wait for the next date. The
                # transcript is still awaited, in case it happened anyway.
                LOGGER.info("Meeting %s was declined, no reminder", meeting.meeting_id)
                summary["skipped"] += 1
                continue
            try:
                if self._send_one_followup(meeting, manager, managers):
                    summary["sent"] += 1
                else:
                    summary["skipped"] += 1
            except Exception as exc:
                summary["failed"] += 1
                LOGGER.exception("Could not send follow-up for meeting %s", meeting.meeting_id)
                self._alert_failure(meeting, manager, "reminder", exc)
        return summary

    def _process_one_transcript(self, meeting: CalendarMeeting, manager: Manager) -> bool:
        current = self.sheets.get_meeting(meeting.meeting_id) or {}
        # "completed" alone is not enough: drafting can fail after the transcript
        # is stored (an LLM quota error, say), and that must stay retryable
        # instead of leaving the meeting permanently without a follow-up.
        if current.get("analysis_status") == "completed" and current.get("summary_text"):
            return True
        base_record = _meeting_record(meeting, manager)
        # Seed the row's identity (stable fields); patch_meeting creates it if
        # missing and leaves any concurrently-written state untouched.
        self.sheets.patch_meeting(meeting.meeting_id, base_record)
        try:
            transcript = self.gmail.find_transcript(meeting, manager)
            if not transcript:
                return False
            transcript_text = transcript.text[: self.settings.llm_max_transcript_chars]
            self.sheets.patch_meeting(
                meeting.meeting_id,
                {
                    "transcript_message_id": transcript.message_id,
                    "transcript_received_at": transcript.received_at.isoformat(),
                    "analysis_status": "completed",
                    "analysis_error": "",
                    "processed_at": _now_iso(),
                },
            )
            self._prepare_meeting_summary(meeting, manager, transcript_text)
            return True
        except Exception as exc:
            self.sheets.patch_meeting(
                meeting.meeting_id,
                {"analysis_status": "failed", "analysis_error": str(exc)[:1000]},
            )
            LOGGER.exception("Could not process transcript for meeting %s", meeting.meeting_id)
            return False

    def _prepare_meeting_summary(
        self,
        meeting: CalendarMeeting,
        manager: Manager,
        transcript_text: str,
    ) -> None:
        """Draft the follow-up and park it for review. Sending stays manual."""
        # Read status fresh: a draft may have been made since the transcript was
        # stored, and re-drafting would drop the host's edits.
        current = self.sheets.get_meeting(meeting.meeting_id) or {}
        if current.get("summary_status") in {"draft", "sent"}:
            return
        try:
            previous_followups = self.sheets.get_recent_followups(
                manager.manager_id,
                self.settings.reminder_followup_count,
                before=meeting.start_at.isoformat(),
            )
            # The agenda this very meeting was prepared with: the checklist the
            # host walks through, so each verdict on it lands in the follow-up.
            agenda = extract_calendar_agenda(meeting.description)
            if not agenda and current.get("calendar_notes_synced_hash"):
                # We wrote an agenda, but it no longer reads back: the notes were
                # likely edited in the Calendar UI (which can turn them into
                # HTML). Only the previous follow-ups serve as the checklist then.
                LOGGER.warning(
                    "Agenda block not found in the notes of %s; checking previous follow-ups only",
                    meeting.meeting_id,
                )
            summary = self.llm.summarize(
                manager, meeting, transcript_text, previous_followups, agenda
            )
            text = build_meeting_summary(meeting, summary)
            recipients = summary_recipients(manager, self.sheets.get_managers(), summary)
            changes = {
                "summary_status": "draft",
                "summary_text": text,
                "summary_recipients": ",".join(item.manager_id for item in recipients),
            }
            changes.update(self._show_draft(meeting.meeting_id, text))
            self.sheets.patch_meeting(meeting.meeting_id, changes)
            if self.settings.summary_auto_send:
                self.send_meeting_summary(meeting.meeting_id)
        except Exception as exc:
            LOGGER.exception("Could not draft meeting summary for %s", meeting.meeting_id)
            self._alert_failure(meeting, manager, "summary", exc)

    def _alert_failure(
        self, meeting: CalendarMeeting, manager: Manager, kind: str, exc: Exception
    ) -> None:
        """Tell the host that a draft or a reminder did not come out, once per meeting.

        The cycle retries every few minutes and logs every failure, but nobody
        reads the logs: on 27–28.10 Gemini refused for over a day, and the host
        learned it only from a missing follow-up. `failure_alerts` keeps the
        retries from repeating the same alert.
        """
        if not self.settings.host_telegram_chat_id:
            return
        try:
            current = self.sheets.get_meeting(meeting.meeting_id) or {}
            alerted = [item for item in current.get("failure_alerts", "").split(";") if item]
            if kind in alerted:
                return
            day = meeting.start_at.astimezone(ZoneInfo(self.settings.app_timezone))
            what, retry = FAILURE_ALERTS[kind]
            text = (
                f"{what}: {meeting.title}, {day:%d.%m}\n"
                f"Причина: {describe_failure(exc)}\n"
                f"{retry.format(hours=self.settings.calendar_lookback_hours)} "
                "Про цю зустріч більше не пишу."
            )
            self.telegram.send_message(
                self.settings.host_telegram_chat_id, text, self.settings.host_telegram_thread_id
            )
            # The identity fields too: a reminder fails before the row exists.
            self.sheets.patch_meeting(
                meeting.meeting_id,
                {**_meeting_record(meeting, manager), "failure_alerts": ";".join(alerted + [kind])},
            )
        except Exception:
            LOGGER.exception("Could not alert the host about %s", meeting.meeting_id)

    def _show_draft(self, meeting_id: str, text: str) -> dict[str, str]:
        """Put the draft in front of the host, with both ways to edit it."""
        chat_id = self.settings.host_telegram_chat_id
        if not chat_id:
            return {}
        message_ids = self.telegram.send_parts(
            chat_id,
            text,
            self.settings.host_telegram_thread_id,
            reply_markup=_draft_keyboard(meeting_id),
        )
        url = self.sheets.followup_cell_url(meeting_id)
        if url:
            how = "голосом або коротким текстом" if self.voice_edits_supported() else "коротко"
            replace = (
                "увесь фоллоуап із датою й назвою або з першим рядком «Заміна»."
                if len(message_ids) == 1
                else "частину з першим рядком «Заміна»."
            )
            self.telegram.send_message(
                chat_id,
                f"Чернетка вище. Правити — відповіддю на неї: {how} "
                f"скажи, що змінити. Можна надіслати й новий текст: {replace} "
                f"Або прав у таблиці:\n{url}",
                self.settings.host_telegram_thread_id,
            )
        return {
            "summary_message_id": join_message_ids(message_ids),
            "summary_synced_hash": _text_hash(text),
        }

    def sync_summary_edits(self) -> dict:
        """Push follow-up edits made in the sheet onto the Telegram messages.

        Each part is rewritten in place. When the new text needs a different
        number of messages, in-place is impossible, so the draft is re-issued.
        """
        chat_id = self.settings.host_telegram_chat_id
        summary = {"checked": 0, "updated": 0, "failed": 0}
        if not chat_id:
            return summary
        for record in self.sheets.list_meetings_with_drafts():
            message_ids = split_message_ids(record.get("summary_message_id", ""))
            text = record.get("summary_text", "").strip()
            if not message_ids or not text:
                continue
            summary["checked"] += 1
            if record.get("summary_synced_hash") == _text_hash(text):
                continue
            try:
                with self._draft_lock:
                    if self._sync_draft(record):
                        summary["updated"] += 1
            except Exception:
                summary["failed"] += 1
                LOGGER.exception("Could not sync summary edit for %s", record.get("meeting_id"))
        return summary

    def _sync_draft(self, stale: dict) -> bool:
        """Bring one draft's messages up to its sheet text. Call under the lock."""
        # A fresh row: another sync or an edit may have just done this one, and
        # re-issuing twice would leave two drafts with a button each.
        record = self.sheets.get_meeting(stale["meeting_id"]) or stale
        message_ids = split_message_ids(record.get("summary_message_id", ""))
        text = record.get("summary_text", "").strip()
        if not message_ids or not text or record.get("summary_synced_hash") == _text_hash(text):
            return False
        chat_id = self.settings.host_telegram_chat_id
        # A point deleted by hand in the cell leaves a hole in the numbering.
        # A sent follow-up stays as it was sent. Written back at once, right
        # after the read: after the Telegram calls it could undo a newer edit.
        if record.get("summary_status") != "sent" and renumber(text) != text:
            text = renumber(text)
            self.sheets.patch_meeting(record["meeting_id"], {"summary_text": text})
        parts = split_for_telegram(text)
        if len(parts) == len(message_ids):
            keyboard = _draft_keyboard(
                record["meeting_id"], sent=record.get("summary_status") == "sent"
            )
            for index, (message_id, part) in enumerate(zip(message_ids, parts, strict=True)):
                # "Not modified" comes back as False, not an error: an unchanged
                # part is already in sync.
                self.telegram.edit_message(
                    chat_id,
                    message_id,
                    part,
                    reply_markup=keyboard if index == len(parts) - 1 else None,
                )
            self.sheets.patch_meeting(
                record["meeting_id"], {"summary_synced_hash": _text_hash(text)}
            )
        else:
            self._reissue_draft(record, text)
        return True

    def voice_edits_supported(self) -> bool:
        return self.settings.llm_provider.casefold() == "gemini"

    def classify_reply(self, record: dict, text: str, replied_message_id: str) -> str:
        """Tell a corrected part of the draft from an instruction about the draft."""
        current = record.get("summary_text", "").strip()
        parts = split_for_telegram(current) if current else [""]
        message_ids = split_message_ids(record.get("summary_message_id", ""))
        replied = int(replied_message_id) if str(replied_message_id).isdigit() else None
        if len(message_ids) == len(parts) and replied in message_ids:
            parts = [parts[message_ids.index(replied)]]
        kinds = [reply_kind(text, part, current) for part in parts]
        # With the replied part unknown, the most cautious reading of any wins.
        for kind in (NEW_TEXT, UNCLEAR):
            if kind in kinds:
                return kind
        return kinds[0]

    def edit_summary_by_instruction(
        self,
        meeting_id: str,
        instruction: str = "",
        audio: bytes | None = None,
        mime_type: str = "audio/ogg",
        replied_message_id: str = "",
        replied_text: str = "",
    ) -> dict:
        """Carry out a typed or spoken wish on a draft and re-issue it.

        The instruction concerns the whole follow-up, whichever part was replied
        to. Returns "applied" with the list of changes, or "unclear" /
        "unchanged" when the draft was left alone.
        """
        with self._edit_lock:
            record = self.sheets.get_meeting(meeting_id)
            if not record:
                raise ValueError(f"Unknown meeting {meeting_id}")
            if record.get("summary_status") == "sent":
                raise EditRefused("Цей фоллоуап уже надіслано, правити нема чого.")
            # Waiting for the lock, the draft may have been replaced: "delete
            # 1.2" meant the 1.2 of the version that was replied to.
            if _is_superseded(record, replied_message_id):
                raise EditRefused(
                    "Чернетка вже змінилась. Повтори вказівку відповіддю на нову внизу чату."
                )
            text = record.get("summary_text", "").strip()
            if not text:
                raise EditRefused("У цієї чернетки немає тексту.")
            # Before comparing numbers: an unsynced sheet edit has to reach the
            # chat, or the host is sent to a draft that is not there.
            self._require_chat_in_sync(record, text)
            # An edit made in the sheet rewrites messages in place, so the id
            # alone does not tell: compare the numbering the host replied to.
            if _shows_other_numbers(record, replied_message_id, replied_text):
                raise EditRefused(
                    "Нумерація в чернетці вже інша. Перечитай її й повтори вказівку."
                )
            plan = self.llm.edit_followup(
                number_lines(text), instruction, audio, mime_type, self._open_before(record)
            )
            outcome = {"heard": plan.heard, "changes": list(plan.changes)}
            # A question means the wish was not fully understood: half an edit
            # with the other half forgotten is worse than none.
            if plan.question or not plan.edits:
                return {**outcome, "status": "unclear", "question": plan.question}
            new_text = apply_line_edits(text, list(plan.edits), FORBIDDEN_CHARS)
            if new_text == text:
                return {**outcome, "status": "unchanged"}
            # The model took seconds: the draft may have been confirmed or
            # edited in the sheet meanwhile, and that must win.
            with self._draft_lock:
                fresh = self.sheets.get_meeting(meeting_id) or {}
                if (
                    fresh.get("summary_status") == "sent"
                    or fresh.get("summary_text", "").strip() != text
                ):
                    raise EditRefused(
                        "Поки я правив, чернетку змінили або надіслали. Правку не збережено."
                    )
                recipients = self._recipients_change(fresh, text, new_text)
                self._save_draft(fresh, new_text, recipients)
            if recipients:
                outcome["recipients"] = recipients["summary_recipients"].split(",")
            return {**outcome, "status": "applied"}

    def _recipients_change(self, record: dict, old_text: str, new_text: str) -> dict[str, str]:
        """The new recipient cell when an edit moved tasks between people."""
        if _responsible_lines(old_text) == _responsible_lines(new_text):
            return {}
        current = [item for item in record.get("summary_recipients", "").split(",") if item]
        updated = recipients_after_edit(
            current, record.get("manager_id", ""), self.sheets.get_managers(), old_text, new_text
        )
        return {} if updated == current else {"summary_recipients": ",".join(updated)}

    def _open_before(self, record: dict) -> list[str]:
        """The texts the agenda of this meeting was built from.

        Its own earlier follow-ups, plus promises made about this person on
        other 1:1s (see _gather_cross_references).
        """
        manager_id = record.get("manager_id", "")
        # One read for everyone: asking per manager runs into the Sheets quota
        # when several instructions follow each other.
        history = self.sheets.get_followups_by_manager(before=record.get("start_at", ""))
        texts = history.get(manager_id, [])[: self.settings.reminder_followup_count]
        managers = self.sheets.get_managers()
        owner = next((item for item in managers if item.manager_id == manager_id), None)
        for other in managers:
            if owner and other.manager_id != manager_id:
                recent = history.get(other.manager_id, [])[:1]
                texts += [text for text in recent if mentions_manager(text, owner)]
        return texts

    def _require_chat_in_sync(self, record: dict, text: str) -> None:
        """Refuse an instruction about a version the host has not seen yet.

        "Delete 1.1" means the 1.1 on screen. After an edit in the sheet the chat
        may still show the old numbering, so bring it up to date first.
        """
        if not self.settings.host_telegram_chat_id:
            return
        if record.get("summary_synced_hash") == _text_hash(text):
            return
        self.sync_summary_edits()
        raise EditRefused(
            "Текст у таблиці новіший за чернетку в чаті. Я запустив оновлення чернетки. "
            "Перечитай її й повтори вказівку."
        )

    def apply_summary_edit(
        self, meeting_id: str, text: str, replied_message_id: str = ""
    ) -> dict[str, int]:
        """Store a follow-up corrected by reply and re-issue the draft at the bottom.

        A reply replaces the part of the draft it answers. A short draft is one
        part, so the reply is the whole new follow-up. A long one came as
        several messages and cannot be sent back whole: Telegram would split
        the reply too, and only its first piece would arrive as a reply. So the
        host corrects it part by part. Returns which part was replaced, for the
        confirmation line.
        """
        with self._draft_lock:
            return self._replace_part(meeting_id, text, replied_message_id)

    def _replace_part(
        self, meeting_id: str, text: str, replied_message_id: str
    ) -> dict[str, int]:
        record = self.sheets.get_meeting(meeting_id)
        if not record:
            raise ValueError(f"Unknown meeting {meeting_id}")
        # Both may have happened while this reply waited for the lock.
        if record.get("summary_status") == "sent":
            raise ValueError("Цей фоллоуап уже надіслано, правити нема чого.")
        if _is_superseded(record, replied_message_id):
            raise ValueError(
                "Чернетка вже змінилась. Повтори правку відповіддю на нову внизу чату."
            )
        current = record.get("summary_text", "").strip()
        parts = split_for_telegram(current) if current else [""]
        # A copy of the first part opens with the date and name just like the
        # whole follow-up does. Guessing "whole" would erase the other parts.
        if len(parts) > 1 and opens_with_header(text, current):
            raise ValueError(
                f"Чернетка складається з {len(parts)} повідомлень, і я не знаю, це весь "
                "фоллоуап чи лише перша частина. Нічого не змінив. Щоб замінити "
                "частину, на яку відповів, напиши першим рядком «Заміна»."
            )
        text = strip_replace_word(text)
        if not text:
            raise ValueError("Empty follow-up text")
        index = self._replied_part(record, parts, replied_message_id)
        if index == 0:
            # Only the first part carries the header this guard compares.
            _reject_foreign_followup(record, text)
        elif FOLLOWUP_DATE_LINE.match(text.splitlines()[0]):
            # A whole follow-up pasted into a later part, this meeting's or
            # another's, would sit in the middle of the draft and go to the PM.
            raise ValueError(
                f"Це схоже на весь фоллоуап, а відповідь на частину {index + 1} замінює "
                "лише цю частину. Відповідай на кожну частину її власним текстом."
            )
        parts[index] = text
        new_text = renumber("\n\n".join(parts))
        self._save_draft(record, new_text, self._recipients_change(record, current, new_text))
        return {"part": index + 1, "parts": len(parts)}

    def _replied_part(self, record: dict, parts: list[str], replied_message_id: str) -> int:
        """Which part of the draft a reply answers (0-based)."""
        if len(parts) == 1:
            return 0
        current = record.get("summary_text", "").strip()
        # Splicing by position is only safe while the chat shows exactly the
        # parts of the current text, and while those parts join back into it.
        in_sync = record.get("summary_synced_hash") == _text_hash(current)
        if not in_sync or "\n\n".join(parts) != current:
            raise ValueError(
                "Чернетку щойно змінили в таблиці, і в чаті ще стара версія. Зачекай "
                "кілька хвилин, поки бот її оновить, і відповідай на нову."
            )
        message_ids = split_message_ids(record.get("summary_message_id", ""))
        replied = int(replied_message_id) if str(replied_message_id).isdigit() else None
        if len(message_ids) == len(parts) and replied in message_ids:
            return message_ids.index(replied)
        if len(message_ids) == 1 and replied == message_ids[0]:
            # Sent before the bot kept every part: the one id it has is the last.
            return len(parts) - 1
        raise ValueError(
            "Не зрозумів, яку частину чернетки ти правиш. Відповідай на саму частину "
            "чернетки її виправленим текстом."
        )

    def _save_draft(self, record: dict, text: str, more: dict[str, str]) -> None:
        """Store a corrected text and put it in front of the host."""
        changes = {"summary_text": text, "summary_synced_hash": _text_hash(text), **more}
        if self.settings.host_telegram_chat_id:
            self._reissue_draft(record, text, changes)
        else:
            self.sheets.patch_meeting(record["meeting_id"], changes)

    def _reissue_draft(self, record: dict, text: str, changes: dict | None = None) -> None:
        """Post the draft anew at the bottom of the chat and remove the old parts.

        The newest version then always sits next to the input box, with its
        button, so the next reply lands on it. Parts older than Telegram's 48h
        delete window stay; only the button comes off the last of them.
        """
        chat_id = self.settings.host_telegram_chat_id
        new_ids = self.telegram.send_parts(
            chat_id,
            text,
            self.settings.host_telegram_thread_id,
            reply_markup=_draft_keyboard(
                record["meeting_id"], sent=record.get("summary_status") == "sent"
            ),
        )
        old_ids = split_message_ids(record.get("summary_message_id", ""))
        # Saved before the old parts go: if the sheet refuses, the draft on
        # record is still on screen and its button still works.
        self.sheets.patch_meeting(
            record["meeting_id"],
            {
                **(changes or {}),
                "summary_message_id": join_message_ids(new_ids),
                "summary_synced_hash": _text_hash(text),
            },
        )
        for old_id in old_ids:
            try:
                self.telegram.delete_message(chat_id, old_id)
            except Exception:
                LOGGER.warning("Could not delete old draft message %s", old_id)
                if old_id == old_ids[-1]:
                    try:
                        self.telegram.edit_reply_markup(chat_id, old_id, {"inline_keyboard": []})
                    except Exception:
                        LOGGER.exception("Could not neutralise old draft %s", old_id)

    def send_meeting_summary(self, meeting_id: str, shown_message_id: str = "") -> dict:
        """Dispatch a drafted follow-up after a human has validated it.

        `shown_message_id` is the message whose button was pressed: the host
        validated that version and no other.
        """
        with self._draft_lock:
            return self._send_summary(meeting_id, shown_message_id)

    def _send_summary(self, meeting_id: str, shown_message_id: str = "") -> dict:
        record = self.sheets.get_meeting(meeting_id)
        if not record:
            raise ValueError(f"Unknown meeting {meeting_id}")
        if record.get("summary_status") == "sent":
            # Already delivered. Still worth a pass over the calendar: the first
            # confirm may have run before the calendar scope was granted.
            calendar = self.schedule_host_tasks(record, record.get("summary_text", ""))
            return {
                "meeting_id": meeting_id,
                "meeting_date": _short_date(record.get("start_at", "")),
                "status": "already_sent",
                "delivered": [],
                "calendar": calendar,
            }
        if _is_superseded(record, shown_message_id):
            return {"meeting_id": meeting_id, "status": "superseded", "delivered": []}
        text = record.get("summary_text", "").strip()
        if not text:
            raise ValueError(f"Meeting {meeting_id} has no drafted summary")

        wanted = [item for item in record.get("summary_recipients", "").split(",") if item]
        by_id = {manager.manager_id: manager for manager in self.sheets.get_managers()}
        delivered, failed = [], []
        for manager_id in wanted:
            manager = by_id.get(manager_id)
            if not manager or not manager.telegram_chat_id:
                failed.append(manager_id)
                continue
            try:
                self.telegram.send_followup(manager, text)
                delivered.append(manager_id)
            except Exception:
                failed.append(manager_id)
                LOGGER.exception("Could not deliver summary %s to %s", meeting_id, manager_id)

        if delivered:
            self.sheets.patch_meeting(
                meeting_id,
                {
                    "summary_status": "sent",
                    "summary_recipients": ",".join(delivered),
                    "summary_sent_at": _now_iso(),
                },
            )
            self._retire_confirm_button(record)
        # Confirm means "validated": the host's own tasks go to the calendar even
        # when nobody could be reached, e.g. while the directory has no chat IDs.
        calendar = self.schedule_host_tasks(record, text)
        return {
            "meeting_id": meeting_id,
            "meeting_date": _short_date(record.get("start_at", "")),
            "status": "sent" if delivered else "failed",
            "delivered": delivered,
            "failed": failed,
            "calendar": calendar,
        }

    def schedule_host_tasks(self, record: dict, text: str) -> dict:
        """After a follow-up is confirmed, turn the host's own tasks into Google Tasks.

        Runs once per meeting: a second confirm must not duplicate events.
        """
        meeting_id = record["meeting_id"]
        if record.get("host_tasks_scheduled_at"):
            return {"status": "already_scheduled", "created": 0}
        if not self.settings.host_name_list:
            return {"status": "skipped", "reason": "HOST_NAME not set", "created": 0}
        # A task that names another manager belongs on THEIR agenda instead
        # (_gather_cross_references), not as a generic Google Task here too.
        other_managers = [
            other.manager_name
            for other in self.sheets.get_managers()
            if other.manager_id != record.get("manager_id")
        ]
        try:
            tasks = self.llm.extract_host_tasks(
                text,
                self.settings.host_name_list,
                _short_date(record.get("start_at", "")),
                other_managers,
            )
        except Exception as exc:
            LOGGER.exception("Could not extract host tasks for %s", meeting_id)
            return {
                "status": "failed",
                "reason": "extraction",
                "error": describe_failure(exc),
                "created": 0,
            }

        meeting_day = _iso_day(record.get("start_at", ""))
        title_prefix = f"1:1 {record.get('manager_id', '')}".strip()
        created, without_deadline, failed = 0, 0, 0
        for task in tasks:
            if task.deadline:
                day = date.fromisoformat(task.deadline)
            elif meeting_day:
                # No date agreed: park it on the eve of the next weekly so it is not lost.
                day = meeting_day + timedelta(days=6)
                without_deadline += 1
            else:
                continue
            note = f"Домовленість з фоллоуапу зустрічі {_short_date(record.get('start_at', ''))}."
            if not task.deadline:
                note += " Строк не називався, поставлено на наступний тиждень."
            try:
                self.calendar.create_task(f"{title_prefix}: {task.task}", day, note)
                created += 1
            except Exception:
                failed += 1
                LOGGER.exception("Could not create task for %s", meeting_id)
        # Mark only when something was filed. A draft with no host tasks yet may
        # gain some after an edit, and the next confirm must pick them up.
        if created:
            self.sheets.patch_meeting(record["meeting_id"], {"host_tasks_scheduled_at": _now_iso()})
        return {
            "status": "scheduled" if created else ("nothing" if not tasks else "failed"),
            "created": created,
            "without_deadline": without_deadline,
            "failed": failed,
        }

    def _retire_confirm_button(self, record: dict) -> None:
        """Drop the confirm button from the host's copy once the follow-up is out.

        Only the buttons change. Rewriting the text here once put the head of a
        long follow-up into its last part, the one that carries the button.
        """
        message_ids = split_message_ids(record.get("summary_message_id", ""))
        if not message_ids or not self.settings.host_telegram_chat_id:
            return
        try:
            self.telegram.edit_reply_markup(
                self.settings.host_telegram_chat_id,
                message_ids[-1],
                _draft_keyboard(record["meeting_id"], sent=True),
            )
        except Exception:
            LOGGER.exception("Could not update draft buttons for %s", record.get("meeting_id"))

    def _send_one_followup(
        self, meeting: CalendarMeeting, manager: Manager, all_managers: list[Manager]
    ) -> bool:
        current = self.sheets.get_meeting(meeting.meeting_id) or {}
        if current.get("followup_sent_at"):
            return False
        if not self.settings.host_telegram_chat_id:
            LOGGER.warning(
                "HOST_TELEGRAM_CHAT_ID is not set, skipping reminder for meeting %s",
                meeting.meeting_id,
            )
            return False
        followups = self.sheets.get_recent_followups(
            manager.manager_id,
            self.settings.reminder_followup_count,
            before=meeting.start_at.isoformat(),
        )
        if not followups and not self.settings.telegram_send_empty_followup:
            return False
        cross_references = self._gather_cross_references(manager, meeting, all_managers)
        reminder = self.llm.prepare_reminder(manager, meeting, followups, cross_references)
        # Reminders go out a day (or, for Monday, over the weekend) ahead, so the
        # "Сьогодні / Завтра / у понеділок" wording is computed against local now.
        now_local = datetime.now(ZoneInfo(self.settings.app_timezone))
        text = build_reminder(
            manager, meeting, reminder, self.settings.host_name_list, now=now_local
        )
        self._sync_calendar_agenda(meeting, reminder)
        # The full briefing goes to whoever runs the 1:1.
        self.telegram.send_message(
            self.settings.host_telegram_chat_id,
            text,
            self.settings.host_telegram_thread_id,
        )
        # The other side gets only their own share, so they arrive prepared too.
        if manager.telegram_chat_id:
            theirs = build_participant_reminder(
                manager, meeting, reminder, self.settings.host_name_list, now=now_local
            )
            if theirs:
                try:
                    self.telegram.send_followup(manager, theirs)
                except Exception:
                    LOGGER.exception(
                        "Could not send participant reminder for %s", meeting.meeting_id
                    )
        self.sheets.patch_meeting(meeting.meeting_id, {"followup_sent_at": _now_iso()})
        return True

    def _gather_cross_references(
        self, manager: Manager, meeting: CalendarMeeting, all_managers: list[Manager]
    ) -> list[tuple[str, str]]:
        """Recent follow-ups from OTHER 1:1s that happen to name this manager.

        A promise made during Iton's meeting ("I'll ask Astra about X") only
        ever gets written down in Iton's own follow-up — Astra's own reminder
        would never see it otherwise, since each manager's reminder is built
        solely from their own follow-up history (Rule 0). Pre-filtered by a
        plain name match (`mentions_manager`) so the LLM only has to look at
        blocks that are actually worth checking, not the whole sheet.
        """
        cross_references = []
        for other in all_managers:
            if other.manager_id == manager.manager_id:
                continue
            recent = self.sheets.get_recent_followups(
                other.manager_id, 1, before=meeting.start_at.isoformat()
            )
            for text in recent:
                if mentions_manager(text, manager):
                    cross_references.append((other.manager_name, text))
        return cross_references

    def _sync_calendar_agenda(self, meeting: CalendarMeeting, reminder: MeetingReminder) -> None:
        """Write "what to raise" into the event's own notes, next to the Meet link.

        Needs the calendar.events (write) scope; calendar.readonly cannot patch
        an event. Missing scope/API access fails the same way the Tasks
        integration does elsewhere in this file — logged and skipped, not fatal.
        """
        agenda = build_calendar_agenda(meeting, reminder)
        notes_hash = _text_hash(agenda) if agenda else ""
        current = self.sheets.get_meeting(meeting.meeting_id) or {}
        if current.get("calendar_notes_synced_hash", "") == notes_hash:
            return
        try:
            merged = merge_calendar_notes(meeting.description, agenda)
            self.calendar.update_notes(meeting.calendar_id, meeting.meeting_id, merged)
            self.sheets.patch_meeting(
                meeting.meeting_id, {"calendar_notes_synced_hash": notes_hash}
            )
        except Exception:
            LOGGER.exception("Could not update calendar notes for %s", meeting.meeting_id)


def build_automation(settings: Settings) -> VegasAutomationService:
    from .google_auth import get_google_credentials

    credentials = get_google_credentials(settings)
    sheets = GoogleSheetsStore(credentials, settings)
    sheets.ensure_schema()
    return VegasAutomationService(
        settings=settings,
        calendar=GoogleCalendarClient(credentials, settings),
        gmail=GmailTranscriptClient(credentials, settings),
        sheets=sheets,
        llm=LLMAnalyzer(settings),
        telegram=TelegramClient(settings),
    )


def _reject_foreign_followup(record: dict, text: str) -> None:
    """Refuse text whose header names a different meeting.

    Editing re-issues the draft at the bottom of the chat, so the order of
    drafts keeps changing and replying to the wrong one is easy. Accepting it
    silently would send one manager the contents of another's 1:1.
    """
    expected = (record.get("title") or "").strip()
    lines = text.splitlines()
    header = lines[1].strip() if len(lines) > 1 else ""
    if not expected or not header:
        return
    if normalize_text(header) != normalize_text(expected):
        raise ValueError(
            f"Цей текст із зустрічі «{header}», а чернетка — «{expected}». "
            f"Правку не збережено: відповідай на чернетку тієї самої зустрічі."
        )


def _meeting_record(meeting: CalendarMeeting, manager: Manager) -> dict[str, str]:
    return {
        "meeting_id": meeting.meeting_id,
        "calendar_event_id": meeting.meeting_id,
        "manager_id": manager.manager_id,
        "title": meeting.title,
        "start_at": meeting.start_at.isoformat(),
        "end_at": meeting.end_at.isoformat(),
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_day(iso: str) -> date | None:
    try:
        return datetime.fromisoformat(iso).date()
    except ValueError:
        return None


def _short_date(iso: str) -> str:
    """'2026-07-27T15:58:00+03:00' -> '27.07', or '' when unknown."""
    try:
        return datetime.fromisoformat(iso).strftime("%d.%m")
    except ValueError:
        return ""


def _responsible_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith("Відповідальний:")]


def _is_superseded(record: dict, message_id: str) -> bool:
    """Does this message belong to a draft that has since been re-issued?"""
    current = split_message_ids(record.get("summary_message_id", ""))
    return bool(current) and str(message_id).isdigit() and int(message_id) not in current


def _shows_other_numbers(record: dict, message_id: str, shown: str) -> bool:
    """Is the part the host replied to numbered otherwise than it is now?"""
    current = record.get("summary_text", "").strip()
    ids = split_message_ids(record.get("summary_message_id", ""))
    parts = split_for_telegram(current) if current else []
    if not shown or len(ids) != len(parts) or not str(message_id).isdigit():
        return False
    if int(message_id) not in ids:
        return False
    return _numbered_lines(shown) != _numbered_lines(parts[ids.index(int(message_id))])


def _numbered_lines(text: str) -> list[str]:
    return [" ".join(line.split()) for line in text.split("\n") if re.match(r"\s*\d+\.", line)]


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:16]


def _draft_keyboard(meeting_id: str, sent: bool = False) -> dict:
    """One button under the draft. Editing is a reply, so it needs none.

    Once the follow-up has gone out there is nothing left to do.
    """
    if sent:
        return {"inline_keyboard": []}
    return {
        "inline_keyboard": [[{"text": "Підтвердити", "callback_data": f"confirm:{meeting_id}"}]]
    }
