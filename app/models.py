from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Manager:
    manager_id: str
    manager_name: str
    aliases: tuple[str, ...]
    telegram_chat_id: str = ""
    telegram_thread_id: str = ""
    calendar_id: str = ""
    transcript_sender: str = ""
    timezone: str = "Europe/Kyiv"
    active: bool = True


@dataclass(frozen=True)
class CalendarMeeting:
    meeting_id: str
    title: str
    start_at: datetime
    end_at: datetime
    calendar_id: str
    html_link: str = ""
    description: str = ""
    # Somebody the 1:1 needs said no: it is not going to happen.
    declined: bool = False


@dataclass(frozen=True)
class Transcript:
    message_id: str
    subject: str
    received_at: datetime
    text: str
    sender: str = ""
    attachment_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReminderCommitment:
    """Something a person promised to have ready by the upcoming meeting."""

    who: str
    what: str
    timing: str = ""
    since: str = ""


@dataclass(frozen=True)
class ReminderCarryOver:
    """Something raised earlier that still has no resolution."""

    what: str
    who: str = ""
    timing: str = ""
    since: str = ""


@dataclass(frozen=True)
class ReminderOpenTopic:
    """Raised in a meeting, left without a decision and without an owner.

    Nothing else tracks these: they have no task and no responsible person, so
    they vanish unless the reminder surfaces them.
    """

    topic: str
    question: str = ""
    since: str = ""


@dataclass(frozen=True)
class MeetingReminder:
    commitments: tuple[ReminderCommitment, ...] = field(default_factory=tuple)
    carried_over: tuple[ReminderCarryOver, ...] = field(default_factory=tuple)
    open_topics: tuple[ReminderOpenTopic, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class HostTask:
    """A commitment the host made, pulled out of a confirmed follow-up."""

    task: str
    deadline: str = ""  # ISO date, empty when the follow-up names none


@dataclass(frozen=True)
class SummaryTask:
    action: str
    responsible: str = ""
    expected_result: str = ""
    # What was actually said about timing. Shown in the follow-up so a human can
    # check the computed date, or spot that there was never a real deadline.
    deadline_note: str = ""


@dataclass(frozen=True)
class SummaryTheme:
    title: str
    context: str = ""
    tasks: tuple[SummaryTask, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ClosedItem:
    """An item from an earlier agenda or follow-up that this meeting closed.

    Kept apart from the themes on purpose: a one-line verdict ("чат-бот
    запустили") is not a theme, and woven into one it got lost — while the
    reminder drops an item only once a later follow-up says it is closed.
    """

    item: str
    verdict: str = ""  # "зроблено", or "знято" plus the reason given


@dataclass(frozen=True)
class MeetingSummary:
    themes: tuple[SummaryTheme, ...] = field(default_factory=tuple)
    closed: tuple[ClosedItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class LineEdit:
    """Replace lines start..end of a draft with new_text; empty text deletes them."""

    start: int
    end: int
    first_line: str  # quoted back by the model, so a miscount is caught
    last_line: str
    new_text: str = ""


@dataclass(frozen=True)
class EditPlan:
    """What the model made of the host's instruction."""

    edits: tuple[LineEdit, ...] = field(default_factory=tuple)
    changes: tuple[str, ...] = field(default_factory=tuple)  # one line each, for the host
    question: str = ""  # set when the instruction could not be applied
    heard: str = ""  # a voice note, written out
