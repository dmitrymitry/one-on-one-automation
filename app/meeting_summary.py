import re
from collections.abc import Iterable

from .meeting_matcher import normalize_text
from .models import CalendarMeeting, Manager, MeetingSummary

TELEGRAM_LIMIT = 4096

# "до 28.07" inside a task line: the deadline is settled, no gloss needed.
DATE_IN_TEXT = re.compile(r"\d{1,2}\.\d{2}")

# The label that follows the name on a task's owner line.
EXPECTED_RESULT = re.compile("очікуваний результат", re.IGNORECASE)

# Heads the last block of a follow-up: items from earlier meetings that this
# one closed. The reminder and host-task prompts key on this exact wording.
CLOSED_HEADER = "Закрито з попередніх зустрічей"


def collect_responsible(summary: MeetingSummary) -> set[str]:
    """Every person named responsible for at least one task."""
    return {
        task.responsible.strip()
        for theme in summary.themes
        for task in theme.tasks
        if task.responsible.strip()
    }


def summary_recipients(
    owner: Manager,
    managers: Iterable[Manager],
    summary: MeetingSummary,
) -> list[Manager]:
    """Owner of the 1:1 plus every directory member responsible for a task.

    People are matched by name or alias; anyone without a chat ID is skipped,
    since the bot cannot reach them.
    """
    responsible = {normalize_text(name) for name in collect_responsible(summary)}
    recipients: list[Manager] = []
    seen: set[str] = set()
    for manager in [owner, *managers]:
        chat_id = manager.telegram_chat_id.strip()
        if not chat_id or chat_id in seen:
            continue
        names = {normalize_text(name) for name in (manager.manager_name, *manager.aliases)}
        names.discard("")
        if manager.manager_id != owner.manager_id and not _named_in(names, responsible):
            continue
        recipients.append(manager)
        seen.add(chat_id)
    return recipients


def recipients_after_edit(
    current: list[str],
    owner_id: str,
    managers: Iterable[Manager],
    old_text: str,
    new_text: str,
) -> list[str]:
    """Move the recipient list along with the owners of tasks in an edited text.

    Only the difference is applied: whoever lost their last task drops out,
    whoever got one joins. The 1:1 owner stays, and so does anyone the host
    added to the sheet by hand.
    """
    managers = list(managers)
    was = _responsible_ids(managers, old_text)
    now = _responsible_ids(managers, new_text)
    kept = [item for item in current if item == owner_id or item in now or item not in was]
    # One chat gets one copy, whatever number of directory rows point at it.
    chats = {item.manager_id: item.telegram_chat_id.strip() for item in managers}
    had = {chats.get(item) for item in current}
    taken = {chats.get(item) for item in kept}
    for item in now:
        # New to the tasks, or the row left to stand for a chat that just lost
        # the row it was listed under.
        joins = item not in was or chats[item] in had
        if joins and item not in kept and chats[item] not in taken:
            kept.append(item)
            taken.add(chats[item])
    return kept


def _responsible_ids(managers: list[Manager], text: str) -> list[str]:
    """Reachable directory members named on a "Відповідальний:" line."""
    # Cut the expected result off first: a person it merely mentions must not
    # receive the 1:1. Then the name ends at the first full stop, but not at an
    # initial's ("О.").
    responsible = set()
    for line in text.split("\n"):
        if line.startswith("Відповідальний:"):
            value = EXPECTED_RESULT.split(line.split(":", 1)[1])[0]
            responsible.add(normalize_text(re.split(r"(?<=\w\w)\.(?:\s|$)", value)[0]))
    found = []
    for manager in managers:
        names = {normalize_text(name) for name in (manager.manager_name, *manager.aliases)}
        names.discard("")
        if manager.telegram_chat_id.strip() and _named_in(names, responsible):
            found.append(manager.manager_id)
    return found


def _named_in(names: set[str], responsible: set[str]) -> bool:
    """True when any known name appears as a whole word in a responsible field."""
    for text in responsible:
        for name in names:
            if re.search(rf"(?:^|\s){re.escape(name)}(?:$|\s)", text):
                return True
    return False


def build_meeting_summary(meeting: CalendarMeeting, summary: MeetingSummary) -> str:
    # No «Підсумок зустрічі» list (dropped 12.10): it only repeated the theme
    # titles, and the reader went straight to the themes anyway.
    blocks = [f"{meeting.start_at:%d.%m.%y}\n{meeting.title}"]

    for index, theme in enumerate(summary.themes, 1):
        lines = [f"{index}. {theme.title}"]
        if theme.context:
            lines.append(f"Контекст: {theme.context}")
        for task_index, task in enumerate(theme.tasks, 1):
            responsible = task.responsible or "не призначений"
            lines.append("")
            # Only when the timing stayed ambiguous. A task that already carries
            # "до 28.07" needs no gloss; one without a date needs to show why.
            note = ""
            if task.deadline_note and not DATE_IN_TEXT.search(task.action):
                note = f" ({task.deadline_note})"
            lines.append(f"{index}.{task_index}. {task.action}{note}")
            detail = f"Відповідальний: {responsible}."
            if task.expected_result:
                detail += f" Очікуваний результат — {task.expected_result}"
            lines.append(detail)
        blocks.append("\n".join(lines))

    if not summary.themes and not summary.closed:
        blocks.append("Тем для фіксації не знайдено.")

    # Last, so the host checks it while validating and a missed verdict is
    # added with one line. Only an explicit closure ever takes an item off the
    # next agenda: silence keeps it open.
    if summary.closed:
        lines = [
            f"— {entry.item} — {entry.verdict}" if entry.verdict else f"— {entry.item}"
            for entry in summary.closed
        ]
        blocks.append(CLOSED_HEADER + "\n" + "\n".join(lines))

    return "\n\n".join(blocks)


def split_for_telegram(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split a long follow-up on block boundaries so Telegram accepts it."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(block) > limit:
            chunks.append(block[:limit])
            block = block[limit:]
        current = block
    if current:
        chunks.append(current)
    return chunks
