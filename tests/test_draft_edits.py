"""Editing a draft by instruction: nothing the host did not ask about may change."""

from types import SimpleNamespace

import pytest
from test_draft_parts import LONG, PART_ONE, PART_TWO, RecordingTelegram, draft, make_service

from app.draft_edits import EditRefused, apply_line_edits, is_full_text, number_lines
from app.llm_analyzer import FORBIDDEN_CHARS, RawEditPlan, normalize_edit_plan
from app.models import EditPlan, LineEdit

DRAFT = """04.12.26
Iton & Vegas / weekly

1. ЗВІТНІСТЬ
Контекст: переносимо звіти.

1.1. Надіслати звіт до 07.12
Відповідальний: Олена. Звіт у чаті.

1.2. Оновити таблицю до 08.12
Відповідальний: Олена. Таблиця свіжа."""


def edit(start: int, end: int, new_text: str = "") -> LineEdit:
    lines = DRAFT.split("\n")
    return LineEdit(start, end, lines[start - 1], lines[end - 1], new_text)


# --- applying ---


def test_replaces_only_the_named_line() -> None:
    result = apply_line_edits(DRAFT, [edit(7, 7, "1.1. Надіслати звіт до 14.12")])

    assert result == DRAFT.replace("1.1. Надіслати звіт до 07.12", "1.1. Надіслати звіт до 14.12")


def test_deleting_a_task_renumbers_the_ones_after_it() -> None:
    result = apply_line_edits(DRAFT, [edit(7, 9)])

    assert "Надіслати звіт" not in result
    assert "1.1. Оновити таблицю до 08.12\nВідповідальний: Олена. Таблиця свіжа." in result


def test_deleting_a_theme_renumbers_the_themes_and_tasks_after_it() -> None:
    second = (
        "\n\n2. ДРУГА ТЕМА: SEO І KPI\nКонтекст: є."
        "\n\n2.1. Зробити до 5.12\nВідповідальний: Олена."
    )
    two = DRAFT + second
    lines = two.split("\n")
    whole_first_theme = LineEdit(4, 12, lines[3], lines[11], "")

    result = apply_line_edits(two, [whole_first_theme])

    assert "\n1. ДРУГА ТЕМА: SEO І KPI\n" in result
    assert "\n1.1. Зробити до 5.12\n" in result


def test_hand_made_numbering_is_left_alone() -> None:
    custom = DRAFT.replace("1.2. Оновити", "1.5. Оновити")

    result = apply_line_edits(custom, [edit(5, 5, "Контекст: інакше.")])

    assert "1.5. Оновити таблицю" in result


def test_a_miscounted_line_changes_nothing() -> None:
    wrong = LineEdit(8, 8, "1.1. Надіслати звіт до 07.12", "1.1. Надіслати звіт до 07.12", "x")

    with pytest.raises(EditRefused):
        apply_line_edits(DRAFT, [wrong])


@pytest.mark.parametrize(
    "bad",
    [
        LineEdit(1, 1, "04.12.26", "04.12.26", "05.12.26"),  # the header is off limits
        LineEdit(99, 99, "", "", "x"),
        LineEdit(5, 4, "Контекст: переносимо звіти.", "1. ЗВІТНІСТЬ", "x"),
    ],
)
def test_impossible_ranges_are_refused(bad: LineEdit) -> None:
    with pytest.raises(EditRefused):
        apply_line_edits(DRAFT, [bad])


def test_overlapping_edits_are_refused() -> None:
    with pytest.raises(EditRefused):
        apply_line_edits(DRAFT, [edit(7, 8), edit(8, 8, "x")])


def test_quote_may_keep_the_line_number_prefix() -> None:
    quoted = "5| Контекст: переносимо звіти."
    numbered = LineEdit(5, 5, quoted, quoted, "К")

    assert "\nК\n" in apply_line_edits(DRAFT, [numbered])


def test_markdown_from_the_model_is_dropped_but_existing_symbols_stay() -> None:
    draft_with_link = DRAFT.replace("Звіт у чаті.", "Звіт за адресою a_b.")
    change = LineEdit(
        8, 8, "Відповідальний: Олена. Звіт за адресою a_b.", "Відповідальний: Олена. Звіт за "
        "адресою a_b.", "Відповідальний: **Олена**. Звіт за адресою a_b."
    )

    result = apply_line_edits(draft_with_link, [change], FORBIDDEN_CHARS)

    assert "Відповідальний: Олена. Звіт за адресою a_b." in result


def test_numbering_shows_every_line() -> None:
    assert number_lines("a\n\nb") == "1| a\n2| \n3| b"


def test_model_answer_keeps_line_breaks_in_new_text() -> None:
    raw = RawEditPlan(
        edits=[{"start": 5, "end": 5, "new_text": "перший\nдругий\n"}], changes=["**додав**", ""]
    )

    plan = normalize_edit_plan(raw)

    assert plan.edits[0].new_text == "перший\nдругий"
    assert plan.changes == ("додав",)


# --- instruction or new text ---


@pytest.mark.parametrize(
    "reply",
    [
        "прибери пункт 5",
        "1.1. перенеси на п'ятницю",
        "Заміни відповідального в задачі 2.1 на Олену, і прибери всю другу тему, вона зайва.",
    ],
)
def test_a_wish_is_never_taken_for_the_new_text(reply: str) -> None:
    assert not is_full_text(reply, PART_ONE)
    assert not is_full_text(reply, PART_TWO)


def test_a_corrected_part_is_recognised() -> None:
    assert is_full_text(PART_TWO.replace("друга", "виправлена"), PART_TWO)
    # Cut down to almost nothing, but it still opens with the part's own line.
    assert is_full_text("2. ДРУГА ТЕМА\nКонтекст: коротко.", PART_TWO)
    # Retitled, but long and laid out like a follow-up.
    assert is_full_text(PART_TWO.replace("2. ДРУГА ТЕМА", "2. ІНША ТЕМА"), PART_TWO)


def test_the_replied_part_decides() -> None:
    svc, _ = make_service(draft(), RecordingTelegram())
    record = draft()

    assert svc.reply_is_full_text(record, "2. ДРУГА ТЕМА\nКонтекст: коротко.", "12")
    assert not svc.reply_is_full_text(record, "2. ДРУГА ТЕМА\nКонтекст: коротко.", "11")


# --- the service ---


def plan_for(text: str, old: str, new: str) -> EditPlan:
    number = text.split("\n").index(old) + 1
    return EditPlan(edits=(LineEdit(number, number, old, old, new),), changes=("змінив тему",))


def with_llm(svc, plan: EditPlan):
    calls: list[tuple] = []

    def edit_followup(numbered, instruction="", audio=None, mime_type=""):
        calls.append((numbered, instruction, audio, mime_type))
        return plan

    svc.llm = SimpleNamespace(edit_followup=edit_followup)
    return calls


def test_instruction_saves_the_text_and_reissues_the_draft() -> None:
    telegram = RecordingTelegram()
    svc, patched = make_service(draft(), telegram)
    calls = with_llm(svc, plan_for(LONG, "2. ДРУГА ТЕМА", "2. НОВА НАЗВА"))

    result = svc.edit_summary_by_instruction("m-1", "перейменуй другу тему")

    assert result["status"] == "applied"
    assert result["changes"] == ["змінив тему"]
    assert calls[0][1] == "перейменуй другу тему"
    assert patched[-1]["summary_text"] == LONG.replace("2. ДРУГА ТЕМА", "2. НОВА НАЗВА")
    assert patched[-1]["summary_message_id"] == "501;502"
    assert [call[1] for call in telegram.calls if call[0] == "delete"] == [11, 12]


def test_unclear_instruction_leaves_the_draft_alone() -> None:
    telegram = RecordingTelegram()
    svc, patched = make_service(draft(), telegram)
    with_llm(svc, EditPlan(question="Яку тему?"))

    result = svc.edit_summary_by_instruction("m-1", "поправ")

    assert result["status"] == "unclear" and result["question"] == "Яку тему?"
    assert patched == [] and telegram.calls == []


def test_sent_followup_is_never_edited() -> None:
    svc, patched = make_service(draft(summary_status="sent"), RecordingTelegram())
    with_llm(svc, EditPlan())

    with pytest.raises(EditRefused):
        svc.edit_summary_by_instruction("m-1", "прибери тему")
    assert patched == []


def test_confirm_during_the_model_call_wins() -> None:
    record = draft()
    telegram = RecordingTelegram()
    svc, patched = make_service(record, telegram)
    snapshots = [dict(record), {**record, "summary_status": "sent"}]
    svc.sheets.get_meeting = lambda meeting_id: snapshots.pop(0)
    with_llm(svc, plan_for(LONG, "2. ДРУГА ТЕМА", "2. НОВА НАЗВА"))

    with pytest.raises(EditRefused):
        svc.edit_summary_by_instruction("m-1", "перейменуй")
    assert patched == [] and telegram.calls == []
