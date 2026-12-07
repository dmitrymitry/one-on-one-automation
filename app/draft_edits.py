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
# A new version of a part is several lines and at least this much of its size.
FULL_TEXT_SHARE = 0.5
TEXT_LINES = 3

LAYOUT_LINE = re.compile(r"^(?:Контекст:|Відповідальний:)", re.MULTILINE)
LINE_NUMBER_PREFIX = re.compile(r"^\s*\d+\|\s?")
EXTRA_BLANK_LINES = re.compile(r"\n{4,}")
# "3. НАЗВА ТЕМИ" is a theme, "3.1. Зробити ..." is a task of it.
THEME_NUMBER = re.compile(r"^\d+\. ")
TASK_NUMBER = re.compile(r"^\d+\.\d+\. ")
# Typed by hand without the last dot. Alone it could be a date ("14.12 ...").
BARE_TASK_NUMBER = re.compile(r"^\d+\.\d+ ")


class EditRefused(ValueError):
    """The edit was not applied. The message is written for the host."""


INEXACT = "Не зміг точно застосувати правку. Спробуй сказати інакше."
HEADER_LOCKED = "Дату й назву зустрічі вказівкою не міняю. Правку не застосовано."


def reply_kind(reply: str, part: str) -> str:
    """A corrected part of the draft, an instruction about it, or neither for sure.

    Taking a wish for the new text overwrites up to 4096 characters of the
    follow-up with it. So a replacement needs clear evidence: several lines, the
    layout of the part, and a size to match. A task number alone is not
    evidence, because instructions name tasks by number.
    """
    lines = [line for line in reply.split("\n") if line.strip()]
    part_lines = [line for line in part.split("\n") if line.strip()]
    # The last part of a long draft can be a task of two lines.
    enough = max(2, min(TEXT_LINES, len(part_lines)))
    laid_out = len(lines) >= enough and (
        _normalized(lines[0]) == _normalized(part_lines[0] if part_lines else "")
        or bool(LAYOUT_LINE.search(reply))
    )
    if not laid_out:
        return INSTRUCTION
    return NEW_TEXT if len(reply) >= len(part) * FULL_TEXT_SHARE else UNCLEAR


def number_lines(text: str) -> str:
    return "\n".join(f"{number}| {line}" for number, line in enumerate(text.split("\n"), 1))


def apply_line_edits(draft: str, edits: list[LineEdit], forbidden: str = "") -> str:
    """Apply every edit, or none.

    Each edit quotes the first and last line it replaces. A model that miscounts
    is caught by the quote instead of destroying a neighbouring task. A quote
    that fits several places proves nothing, so it is refused too.
    """
    lines = draft.split("\n")
    replacements: list[tuple[LineEdit, list[str]]] = []
    previous_end = 0
    for edit in sorted(edits, key=lambda edit: edit.start):
        if edit.start <= previous_end or edit.end < edit.start or edit.end > len(lines):
            raise EditRefused(INEXACT)
        replaced = lines[edit.start - 1 : edit.end]
        quoted = (_unnumbered(edit.first_line), _unnumbered(edit.last_line))
        if (
            _normalized(quoted[0]) != _normalized(replaced[0])
            or _normalized(quoted[1]) != _normalized(replaced[-1])
            or _places(lines, replaced) > 1
        ):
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
    return renumber(EXTRA_BLANK_LINES.sub("\n\n\n", "\n".join(lines)).strip())


def renumber(text: str) -> str:
    """Themes 1., 2., ... and their tasks 1.1., 1.2., ... in order of appearance."""
    theme = task = 0
    lines = text.split("\n")
    # The header is not numbering: a meeting can be called "1. VEGAS".
    for index in range(HEADER_LINES, len(lines)):
        line = lines[index]
        below = lines[index + 1] if index + 1 < len(lines) else ""
        if THEME_NUMBER.match(line) and _is_theme(line, below):
            theme, task = theme + 1, 0
            lines[index] = THEME_NUMBER.sub(f"{theme}. ", line)
            continue
        number = TASK_NUMBER
        if not number.match(line) and below.startswith("Відповідальний:"):
            number = BARE_TASK_NUMBER
        if theme and number.match(line):
            task += 1
            lines[index] = number.sub(f"{theme}.{task}. ", line)
    return "\n".join(lines)


def _is_theme(line: str, below: str) -> bool:
    """A theme title, not an item of some list inside a theme.

    Titles are in capitals but for brand names (iHerb, iOS), and a context line
    follows them.
    """
    capitals = sum(char.isupper() for char in line)
    return below.startswith("Контекст:") or capitals > sum(char.islower() for char in line)


def _places(lines: list[str], replaced: list[str]) -> int:
    """How many ranges of this length open and close with the same two lines."""
    first, last, span = _normalized(replaced[0]), _normalized(replaced[-1]), len(replaced)
    return sum(
        _normalized(lines[start]) == first and _normalized(lines[start + span - 1]) == last
        for start in range(len(lines) - span + 1)
    )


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
    return " ".join(line.split())


def _unnumbered(line: str) -> str:
    return LINE_NUMBER_PREFIX.sub("", line)
