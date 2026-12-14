"""Editing a drafted follow-up by instruction: pure text operations, no I/O.

The model never rewrites the draft. It names line ranges and their new text, and
the code applies exactly those. A line the host did not ask about cannot change,
which matters because the draft goes to the other participant afterwards.
"""

import re

from .models import LineEdit

# Date and meeting name. The bot tells drafts apart by them.
HEADER_LINES = 2
# What a reply to a draft is. UNCLEAR changes nothing and asks the host.
NEW_TEXT, INSTRUCTION, UNCLEAR = "new_text", "instruction", "unclear"
# A first line that says "what follows is the new text of the part".
REPLACE_WORD = "заміна"
# Without that word, text this much of the part's size is asked about.
FULL_TEXT_SHARE = 0.5

LAYOUT_LINE = re.compile(r"^(?:Контекст:|Відповідальний:)", re.MULTILINE)
LINE_NUMBER_PREFIX = re.compile(r"^\s*\d+\|\s?")
EXTRA_BLANK_LINES = re.compile(r"\n{4,}")
# "3. НАЗВА ТЕМИ" is a theme, "3.1. Зробити ..." is a task of it.
THEME_NUMBER = re.compile(r"^(\d+)\. ")
TASK_NUMBER = re.compile(r"^(\d+)\.\d+\. ")
# Typed by hand without the last dot. Alone it could be a date ("14.12 ...").
BARE_TASK_NUMBER = re.compile(r"^(\d+)\.\d+ ")
# "1.12. " reads as the first of December as much as the twelfth task.
DATE_LIKE = re.compile(r"^\d{1,2}\.(?:0[1-9]|1[0-2])\. ")
LOOKALIKES = str.maketrans({"’": "'", "ʼ": "'", "‘": "'", "“": '"', "”": '"'})


class EditRefused(ValueError):
    """The edit was not applied. The message is written for the host."""


INEXACT = "Не зміг точно застосувати правку. Спробуй сказати інакше."
HEADER_LOCKED = "Дату й назву зустрічі вказівкою не міняю. Правку не застосовано."


def reply_kind(reply: str, part: str, draft: str) -> str:
    """A corrected part of the draft, an instruction about it, or neither for sure.

    Taking a wish for the new text overwrites up to 4096 characters of the
    follow-up with it, and a host may well quote tasks while asking for a
    change. So only two things replace: the explicit word, or a text that opens
    with the date and the meeting name, which nobody types in front of a wish.
    """
    lines = [line for line in reply.split("\n") if line.strip()]
    if lines and _is_replace_word(lines[0]):
        return NEW_TEXT
    if opens_with_header(reply, draft):
        return NEW_TEXT
    part_lines = [line for line in part.split("\n") if line.strip()]
    pasted = len(lines) > 1 and (
        _normalized(lines[0]) == _normalized(part_lines[0] if part_lines else "")
        or bool(LAYOUT_LINE.search(reply))
    )
    return UNCLEAR if pasted and len(reply) >= len(part) * FULL_TEXT_SHARE else INSTRUCTION


def opens_with_header(reply: str, draft: str) -> bool:
    """Does the reply start with the draft's date and meeting name, and go on?"""
    lines = [line for line in reply.split("\n") if line.strip()]
    header = [_normalized(line) for line in draft.split("\n")[:HEADER_LINES]]
    return len(lines) > HEADER_LINES and [_normalized(x) for x in lines[:HEADER_LINES]] == header


def strip_replace_word(reply: str) -> str:
    """The new text itself, without the word that announced it."""
    lines = reply.strip().split("\n")
    return "\n".join(lines[1:] if _is_replace_word(lines[0]) else lines).strip()


def _is_replace_word(line: str) -> bool:
    return line.strip().rstrip(":.").casefold() == REPLACE_WORD


def number_lines(text: str) -> str:
    return "\n".join(f"{number}| {line}" for number, line in enumerate(text.split("\n"), 1))


def apply_line_edits(draft: str, edits: list[LineEdit], forbidden: str = "") -> str:
    """Apply every edit, or none.

    Each edit quotes everything it replaces. A model that miscounts is caught by
    the quote instead of destroying a neighbouring task. A quote that fits
    several places proves nothing, so it is refused too.
    """
    lines = draft.split("\n")
    replacements: list[tuple[LineEdit, list[str]]] = []
    previous_end = 0
    for edit in sorted(edits, key=lambda edit: edit.start):
        if edit.start <= previous_end or edit.end < edit.start or edit.end > len(lines):
            raise EditRefused(INEXACT)
        replaced = lines[edit.start - 1 : edit.end]
        # Blank lines aside: they get lost in a quote and carry nothing.
        quoted = [_unnumbered(line) for line in edit.old_text.split("\n")]
        if _content(quoted) != _content(replaced) or _places(lines, replaced) > 1:
            raise EditRefused(INEXACT)
        new_lines = _cleaned(edit, replaced, forbidden)
        # An edit may start on the header only to add lines below it.
        header = lines[edit.start - 1 : min(edit.end, HEADER_LINES)]
        if new_lines[: len(header)] != header:
            raise EditRefused(HEADER_LOCKED)
        replacements.append((edit, new_lines))
        previous_end = edit.end
    # Bottom-up, so earlier line numbers stay valid.
    for edit, new_lines in reversed(replacements):
        lines[edit.start - 1 : edit.end] = new_lines
    # A deleted block must not leave a hole of blank lines behind. Numbering is
    # the code's job: a model that deletes a theme would rewrite a dozen numbers.
    result = EXTRA_BLANK_LINES.sub("\n\n\n", "\n".join(lines)).strip()
    # Lines slipped in after the date would push the meeting name down.
    if result.split("\n")[:HEADER_LINES] != draft.split("\n")[:HEADER_LINES]:
        raise EditRefused(HEADER_LOCKED)
    return renumber(result)


def renumber(text: str) -> str:
    """Themes 1., 2., ... and their tasks 1.1., 1.2., ... in order of appearance."""
    theme = task = 0
    # The number the current theme carries now, before renumbering.
    written = ""
    lines = text.split("\n")
    # The header is not numbering: a meeting can be called "1. VEGAS".
    for index in range(HEADER_LINES, len(lines)):
        line = lines[index]
        below = lines[index + 1] if index + 1 < len(lines) else ""
        title = THEME_NUMBER.match(line)
        if title and _is_theme(lines, index, title.group(1)):
            theme, task, written = theme + 1, 0, title.group(1)
            lines[index] = THEME_NUMBER.sub(f"{theme}. ", line)
            continue
        # A task is followed by its owner, or carries its theme's number without
        # reading like a date. "14.12. старт" or "1.12. старт" stays a date.
        owned = below.startswith("Відповідальний:")
        number = TASK_NUMBER.match(line) or (BARE_TASK_NUMBER.match(line) if owned else None)
        if theme and number and (
            owned or (number.group(1) == written and not DATE_LIKE.match(line))
        ):
            task += 1
            lines[index] = f"{theme}.{task}. {line[number.end() :]}"
    return "\n".join(lines)


def _is_theme(lines: list[str], index: int, number: str) -> bool:
    """A theme title, not an item of some list inside a theme.

    A context line follows a title; failing that, titles are in capitals but for
    brand names, or the next thing below is a task with the title's number (any
    task: the first one may have just been deleted).
    """
    line = lines[index]
    below = next((item for item in lines[index + 1 :] if item.strip()), "")
    capitals = sum(char.isupper() for char in line)
    return (
        below.startswith("Контекст:")
        or capitals > sum(char.islower() for char in line)
        or bool(re.match(rf"{number}\.\d", below))
    )


def _places(lines: list[str], replaced: list[str]) -> int:
    """How many places of the draft read like the replaced range.

    Blank lines aside, as in the quote check: a blank line next to a twin line
    must not pass for what tells the two apart.
    """
    wanted, have = _content(replaced), _content(lines)
    span = len(wanted)
    return sum(have[start : start + span] == wanted for start in range(len(have) - span + 1))


def _content(lines: list[str]) -> list[str]:
    return [_normalized(line) for line in lines if line.strip()]


def _cleaned(edit: LineEdit, replaced: list[str], forbidden: str) -> list[str]:
    """The new lines without stray markdown from the model.

    A line kept as it was stays intact, and so does a symbol the replaced lines
    already used (a nick, a link). The title's brackets permit nothing elsewhere.
    """
    if not edit.new_text.strip():
        return []
    body = replaced[max(0, HEADER_LINES - edit.start + 1) :]
    banned = str.maketrans("", "", "".join(sorted(set(forbidden) - set("".join(body)))))
    new_lines = [_unnumbered(line).rstrip() for line in edit.new_text.split("\n")]
    return [line if line in replaced else line.translate(banned) for line in new_lines]


def _normalized(line: str) -> str:
    # A model may retype an apostrophe or a quote mark while copying.
    return " ".join(line.split()).translate(LOOKALIKES)


def _unnumbered(line: str) -> str:
    return LINE_NUMBER_PREFIX.sub("", line)
