"""Editing a drafted follow-up by instruction: pure text operations, no I/O.

The model never rewrites the draft. It names line ranges and their new text, and
the code applies exactly those. A line the host did not ask about cannot change,
which matters because the draft goes to the other participant afterwards.
"""

import re

from .models import LineEdit

# Date and meeting name. The bot tells drafts apart by them.
HEADER_LINES = 2
# A reply this much of the part's size, laid out like a follow-up, is a new
# version of the part rather than a wish about it.
FULL_TEXT_SHARE = 0.5

FORMAT_LINE = re.compile(r"^(?:\d+(?:\.\d+)*\.\s|Контекст:|Відповідальний:)", re.MULTILINE)
LINE_NUMBER_PREFIX = re.compile(r"^\s*\d+\|\s?")
EXTRA_BLANK_LINES = re.compile(r"\n{4,}")
# "3. НАЗВА ТЕМИ": a number and no lowercase letter. "3.1. Зробити ..." is a task.
THEME_LINE = re.compile(r"^\d+\. (?=[^a-zа-яіїєґ]*$)")
TASK_LINE = re.compile(r"^\d+\.\d+\. ")


class EditRefused(ValueError):
    """The edit was not applied. The message is written for the host."""


def is_full_text(reply: str, part: str) -> bool:
    """Is this reply a corrected part of the draft, not an instruction about it?

    A wrong "yes" overwrites up to 4096 characters of the follow-up with one
    sentence. A wrong "no" only makes the bot ask what was meant. So the answer
    is yes only on clear evidence.
    """
    if _normalized(_first_line(reply)) == _normalized(_first_line(part)):
        return True
    return bool(FORMAT_LINE.search(reply)) and len(reply) >= len(part) * FULL_TEXT_SHARE


def number_lines(text: str) -> str:
    return "\n".join(f"{number}| {line}" for number, line in enumerate(text.split("\n"), 1))


def apply_line_edits(draft: str, edits: list[LineEdit], forbidden: str = "") -> str:
    """Apply every edit, or none.

    Each edit quotes the first and last line it replaces. A model that miscounts
    is caught by the quote instead of destroying a neighbouring task.
    """
    lines = draft.split("\n")
    ordered = sorted(edits, key=lambda edit: edit.start)
    previous_end = HEADER_LINES
    for edit in ordered:
        if edit.start <= HEADER_LINES:
            raise EditRefused("Дату й назву зустрічі вказівкою не міняю. Правку не застосовано.")
        if edit.start <= previous_end or edit.end < edit.start or edit.end > len(lines):
            raise EditRefused("Не зміг точно застосувати правку. Спробуй сказати інакше.")
        quoted = (edit.first_line, edit.last_line)
        actual = (lines[edit.start - 1], lines[edit.end - 1])
        if any(
            _normalized(_unnumbered(want)) != _normalized(have)
            for want, have in zip(quoted, actual, strict=True)
        ):
            raise EditRefused("Не зміг точно застосувати правку. Спробуй сказати інакше.")
        previous_end = edit.end
    # Markdown characters the draft does not already use: a link or a nick that
    # is in the text stays intact, stray formatting from the model does not.
    banned = str.maketrans("", "", "".join(sorted(set(forbidden) - set(draft))))
    # Bottom-up, so earlier line numbers stay valid.
    for edit in reversed(ordered):
        new_lines = (
            [_unnumbered(line).translate(banned).rstrip() for line in edit.new_text.split("\n")]
            if edit.new_text.strip()
            else []
        )
        lines[edit.start - 1 : edit.end] = new_lines
    # A deleted block must not leave a hole of blank lines behind.
    result = EXTRA_BLANK_LINES.sub("\n\n\n", "\n".join(lines)).strip()
    # Numbering is the code's job: a model that deletes a theme would have to
    # rewrite a dozen numbers. A draft numbered by hand stays as the host left it.
    return renumber(result) if renumber(draft) == draft else result


def renumber(text: str) -> str:
    """Themes 1., 2., ... and their tasks 1.1., 1.2., ... in order of appearance."""
    theme = task = 0
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if THEME_LINE.match(line):
            theme, task = theme + 1, 0
            lines[index] = THEME_LINE.sub(f"{theme}. ", line)
        elif theme and TASK_LINE.match(line):
            task += 1
            lines[index] = TASK_LINE.sub(f"{theme}.{task}. ", line)
    return "\n".join(lines)


def _first_line(text: str) -> str:
    return next((line for line in text.split("\n") if line.strip()), "")


def _normalized(line: str) -> str:
    return " ".join(line.split())


def _unnumbered(line: str) -> str:
    return LINE_NUMBER_PREFIX.sub("", line)
