"""Editing a draft by instruction: nothing the host did not ask about may change."""

from types import SimpleNamespace

import pytest
from test_draft_parts import LONG, PART_ONE, PART_TWO, RecordingTelegram, draft, make_service

from app.draft_edits import (
    INSTRUCTION,
    NEW_TEXT,
    UNCLEAR,
    EditRefused,
    apply_line_edits,
    number_lines,
    renumber,
    reply_kind,
    strip_replace_word,
)
from app.llm_analyzer import FORBIDDEN_CHARS, RawEditPlan, normalize_edit_plan
from app.meeting_summary import recipients_after_edit
from app.models import EditPlan, LineEdit, Manager

DRAFT = """04.12.26
Iton & Vegas / weekly

1. ЗВІТНІСТЬ
Контекст: переносимо звіти.

1.1. Надіслати звіт до 07.12
Відповідальний: Олена. Звіт у чаті.

1.2. Оновити таблицю до 08.12
Відповідальний: Олена. Таблиця свіжа."""


def edit(start: int, end: int, new_text: str = "") -> LineEdit:
    return LineEdit(start, end, "\n".join(DRAFT.split("\n")[start - 1 : end]), new_text)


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
    whole_first_theme = LineEdit(4, 12, "\n".join(lines[3:12]), "")

    result = apply_line_edits(two, [whole_first_theme])

    assert "\n1. ДРУГА ТЕМА: SEO І KPI\n" in result
    assert "\n1.1. Зробити до 5.12\n" in result


def test_an_old_hole_in_the_numbering_is_closed_too() -> None:
    holed = DRAFT.replace("1.2. Оновити", "1.5. Оновити")

    result = apply_line_edits(holed, [edit(5, 5, "Контекст: інакше.")])

    assert "1.2. Оновити таблицю" in result


def test_a_miscounted_line_changes_nothing() -> None:
    wrong = LineEdit(8, 8, "1.1. Надіслати звіт до 07.12", "x")

    with pytest.raises(EditRefused):
        apply_line_edits(DRAFT, [wrong])


@pytest.mark.parametrize(
    "bad",
    [
        LineEdit(1, 1, "04.12.26", "05.12.26"),  # the header is off limits
        LineEdit(99, 99, "", "x"),
        LineEdit(5, 4, "", "x"),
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
    numbered = LineEdit(5, 5, quoted, "К")

    assert "\nК\n" in apply_line_edits(DRAFT, [numbered])


def test_markdown_from_the_model_is_dropped_but_existing_symbols_stay() -> None:
    draft_with_link = DRAFT.replace("Звіт у чаті.", "Звіт за адресою a_b.")
    old = "Відповідальний: Олена. Звіт за адресою a_b."
    change = LineEdit(8, 8, old, "Відповідальний: **Олена**. Звіт за адресою a_b.")

    result = apply_line_edits(draft_with_link, [change], FORBIDDEN_CHARS)

    assert "Відповідальний: Олена. Звіт за адресою a_b." in result


def test_numbering_shows_every_line() -> None:
    assert number_lines("a\n\nb") == "1| a\n2| \n3| b"


def test_model_answer_keeps_line_breaks_in_new_text() -> None:
    raw = RawEditPlan(
        edits=[
            dict(start=5, end=5, old_text="", new_text="перший\nдругий\n")
        ],
        changes=["**додав**", ""],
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
        "2. ДРУГА ТЕМА\nприбери її повністю",
        "1.1. перенеси на 14.12\n1.2. прибери\n2.1. віддай Олені",
        # A task quoted in front of the wish.
        "1.1. Надіслати звіт до 07.12\nВідповідальний: Олена. Звіт у чаті.\nперенеси на 14.12",
    ],
)
def test_a_wish_is_never_taken_for_the_new_text(reply: str) -> None:
    # An instruction, or at worst a question back: never an overwrite.
    for part in (PART_ONE, PART_TWO, DRAFT):
        assert reply_kind(reply, part, DRAFT) != NEW_TEXT


def test_the_whole_draft_with_its_header_is_new_text_however_short() -> None:
    cut = "04.12.26\nIton & Vegas / weekly\n\n1. ЗВІТНІСТЬ"

    assert reply_kind(DRAFT.replace("переносимо", "перенесли"), DRAFT, DRAFT) == NEW_TEXT
    assert reply_kind(cut, DRAFT * 3, DRAFT) == NEW_TEXT


def test_the_word_makes_any_reply_the_new_text_of_the_part() -> None:
    assert reply_kind("Заміна:\n2. ДРУГА ТЕМА", PART_TWO, LONG) == NEW_TEXT
    assert strip_replace_word("Заміна\n2. ДРУГА ТЕМА") == "2. ДРУГА ТЕМА"
    assert strip_replace_word("2. ДРУГА ТЕМА") == "2. ДРУГА ТЕМА"


def test_a_pasted_part_without_the_word_is_asked_about() -> None:
    assert reply_kind(PART_TWO.replace("друга", "виправлена"), PART_TWO, LONG) == UNCLEAR


def test_the_replied_part_decides() -> None:
    svc, _ = make_service(draft(), RecordingTelegram())
    record = draft()
    corrected = PART_TWO.replace("друга", "виправлена")

    assert svc.classify_reply(record, "Заміна\n" + corrected, "12") == NEW_TEXT
    assert svc.classify_reply(record, "прибери другу тему", "12") == INSTRUCTION


# --- what the review found ---


def test_a_quote_that_fits_two_places_is_refused() -> None:
    twice = DRAFT.replace("Таблиця свіжа.", "Звіт у чаті.")
    line = "Відповідальний: Олена. Звіт у чаті."

    with pytest.raises(EditRefused):
        apply_line_edits(twice, [LineEdit(11, 11, line, "Відповідальний: Ян.")])
    # Widened to start on the numbered task line, the place is certain.
    task = "1.2. Оновити таблицю до 08.12"
    wide = LineEdit(10, 11, f"{task}\n{line}", f"{task}\nВідповідальний: Ян.")
    assert apply_line_edits(twice, [wide]).endswith("Відповідальний: Ян.")


def test_an_edit_without_new_text_is_not_a_deletion() -> None:
    with pytest.raises(ValueError):
        RawEditPlan(edits=[{"start": 5, "end": 5, "old_text": "a"}])


def test_numbered_meeting_name_does_not_switch_renumbering_off() -> None:
    titled = DRAFT.replace("Iton & Vegas / weekly", "1. VEGAS")
    lines = titled.split("\n")

    result = apply_line_edits(titled, [LineEdit(7, 9, "\n".join(lines[6:9]), "")])

    assert "1.1. Оновити таблицю" in result
    assert result.split("\n")[1] == "1. VEGAS"


def test_content_can_be_added_to_a_draft_of_two_lines() -> None:
    header = "04.12.26\nIton & Vegas / weekly"
    name = "Iton & Vegas / weekly"
    add = LineEdit(2, 2, name, name + "\n\n1. ТЕМА")

    assert apply_line_edits(header, [add]) == header + "\n\n1. ТЕМА"


def test_brackets_in_the_title_permit_no_new_brackets() -> None:
    titled = DRAFT.replace("Iton & Vegas / weekly", "[Iton] weekly")
    old = "Контекст: переносимо звіти."

    result = apply_line_edits(
        titled, [LineEdit(5, 5, old, "Контекст: [звіти].")], FORBIDDEN_CHARS
    )

    assert "Контекст: звіти." in result
    assert "[Iton] weekly" in result


# --- the service ---


def plan_for(text: str, old: str, new: str) -> EditPlan:
    number = text.split("\n").index(old) + 1
    return EditPlan(edits=(LineEdit(number, number, old, new),), changes=("змінив тему",))


def with_llm(svc, plan: EditPlan):
    calls: list[tuple] = []

    def edit_followup(numbered, instruction="", audio=None, mime_type="", earlier=None):
        calls.append((numbered, instruction, audio, mime_type, earlier))
        return plan

    svc.llm = SimpleNamespace(edit_followup=edit_followup)
    svc.settings.reminder_followup_count = 4
    svc.sheets.get_followups_by_manager = lambda before="": {"": ["31.05.26 попередній"]}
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


def test_a_question_next_to_edits_changes_nothing() -> None:
    svc, patched = make_service(draft(), RecordingTelegram())
    plan = plan_for(LONG, "2. ДРУГА ТЕМА", "2. НОВА НАЗВА")
    with_llm(svc, EditPlan(edits=plan.edits, question="А другу задачу на коли?"))

    result = svc.edit_summary_by_instruction("m-1", "зміни")

    assert result["status"] == "unclear"
    assert not patched


def test_the_model_sees_the_earlier_follow_ups() -> None:
    svc, _ = make_service(draft(), RecordingTelegram())
    calls = with_llm(svc, plan_for(LONG, "2. ДРУГА ТЕМА", "2. НОВА НАЗВА"))

    svc.edit_summary_by_instruction("m-1", "перейменуй")

    assert calls[0][4] == ["31.05.26 попередній"]


def test_a_version_the_host_has_not_seen_is_not_edited() -> None:
    telegram = RecordingTelegram()
    svc, patched = make_service(draft(synced=False), telegram)
    calls = with_llm(svc, EditPlan())

    with pytest.raises(EditRefused):
        svc.edit_summary_by_instruction("m-1", "прибери 1.1")

    assert not calls
    # The chat is brought up to date, so the host can read and repeat.
    assert any(call[0] == "edit" for call in telegram.calls)


def test_confirm_and_saving_an_edit_cannot_interleave() -> None:
    svc, _ = make_service(draft(), RecordingTelegram())
    held: list[bool] = []
    svc._send_summary = lambda *args: held.append(svc._draft_lock.locked()) or {}
    svc._replace_part = lambda *args: held.append(svc._draft_lock.locked()) or {}

    svc.send_meeting_summary("m-1")
    svc.apply_summary_edit("m-1", "текст")

    assert held == [True, True]


# --- what the second review found ---


def person(manager_id: str, name: str) -> Manager:
    return Manager(manager_id, name, (), telegram_chat_id=manager_id + "-chat")


PEOPLE = [person("owner", "Ян Власник"), person("old", "Олена"), person("new", "Марко")]


def test_recipients_follow_the_task_to_its_new_owner() -> None:
    before = "Відповідальний: Олена. Звіт."
    after = "Відповідальний: Марко. Олена в курсі."

    result = recipients_after_edit(["owner", "old", "byhand"], "owner", PEOPLE, before, after)

    assert result == ["owner", "byhand", "new"]


def test_the_owner_of_the_meeting_never_drops_out() -> None:
    result = recipients_after_edit(["owner"], "owner", PEOPLE, "Відповідальний: Ян Власник.", "")

    assert result == ["owner"]


def test_a_button_of_a_replaced_draft_sends_nothing() -> None:
    svc, patched = make_service(draft(ids="21;22"), RecordingTelegram())

    result = svc.send_meeting_summary("m-1", "12")

    assert result["status"] == "superseded"
    assert not patched


def test_an_instruction_about_a_replaced_draft_is_refused() -> None:
    svc, patched = make_service(draft(ids="21;22"), RecordingTelegram())
    calls = with_llm(svc, EditPlan())

    with pytest.raises(EditRefused):
        svc.edit_summary_by_instruction("m-1", "прибери 1.2", replied_message_id="12")

    assert not calls and not patched


def test_a_sync_already_done_is_not_repeated() -> None:
    telegram = RecordingTelegram()
    fresh = draft()
    svc, patched = make_service(fresh, telegram)
    svc.sheets.list_meetings_with_drafts = lambda: [draft(synced=False)]

    assert svc.sync_summary_edits()["updated"] == 0
    assert not telegram.calls and not patched


def test_promises_from_another_meeting_reach_the_model() -> None:
    owner = person("iton", "Iton")
    svc, _ = make_service(draft(manager_id="iton"), RecordingTelegram())
    with_llm(svc, EditPlan())
    svc.sheets.get_managers = lambda: [owner, person("astra", "Astra")]
    svc.sheets.get_followups_by_manager = lambda before="": {
        "iton": ["свій"], "astra": ["спитаю Iton про звіт"]
    }

    assert svc._open_before(draft(manager_id="iton")) == ["свій", "спитаю Iton про звіт"]


def test_title_brackets_permit_none_in_lines_added_under_it() -> None:
    header = "04.12.26\n[Iton] weekly"
    add = LineEdit(2, 2, "[Iton] weekly", "[Iton] weekly\n\n1. [ТЕМА]")

    assert apply_line_edits(header, [add], FORBIDDEN_CHARS) == header + "\n\n1. ТЕМА"


# --- numbering stays whole after a deletion, whatever the way ---


HOLED = (
    "04.12.26\nIton & Vegas / weekly\n\n1. iHerb: ЗВІТНІСТЬ\nКонтекст: є.\n\n"
    "1.2. Другий\nВідповідальний: Олена.\n\n3. iOS-ДОДАТОК\n\n3.4 Без крапки\n"
    "Відповідальний: Олена."
)


def test_brand_names_in_a_title_do_not_stop_the_numbering() -> None:
    result = renumber(HOLED).split("\n")

    assert result[3] == "1. iHerb: ЗВІТНІСТЬ"
    assert result[6] == "1.1. Другий"
    assert result[9] == "2. iOS-ДОДАТОК"
    assert result[11] == "2.1. Без крапки"


def test_dates_and_lists_inside_a_theme_are_not_renumbered() -> None:
    text = DRAFT + "\n14.12 дедлайн по звіту\n5. спершу написати клієнту"

    assert renumber(text) == text


def test_deletion_in_the_sheet_is_renumbered_and_written_back() -> None:
    telegram = RecordingTelegram()
    svc, patched = make_service(draft(HOLED, ids="11", synced=False), telegram)

    svc.sync_summary_edits()

    # The cell first, right after the read; the sync mark once the chat shows it.
    assert patched[0] == {"summary_text": renumber(HOLED)}
    assert "summary_synced_hash" in patched[1]
    assert telegram.calls[0][2] == renumber(HOLED)


def test_a_sent_follow_up_keeps_its_numbers() -> None:
    record = draft(HOLED, ids="11", synced=False)
    record["summary_status"] = "sent"
    svc, patched = make_service(record, RecordingTelegram())

    svc.sync_summary_edits()

    assert "summary_text" not in patched[-1]


def test_deletion_by_new_text_is_renumbered() -> None:
    svc, patched = make_service(draft(DRAFT, ids="11"), RecordingTelegram())
    without_first = DRAFT.replace(
        "1.1. Надіслати звіт до 07.12\nВідповідальний: Олена. Звіт у чаті.\n\n", ""
    )

    svc.apply_summary_edit("m-1", without_first, "11")

    assert "1.1. Оновити таблицю" in patched[-1]["summary_text"]


# --- what the third review found ---


def test_a_range_stretched_over_a_twin_line_deletes_nothing() -> None:
    twins = DRAFT.replace("Таблиця свіжа.", "Звіт у чаті.")
    first = "\n".join(twins.split("\n")[6:8])

    # Task 1.1 quoted, but the end points at the identical owner line of 1.2.
    with pytest.raises(EditRefused):
        apply_line_edits(twins, [LineEdit(7, 11, first, "")])


def test_lines_slipped_between_date_and_name_are_refused() -> None:
    with pytest.raises(EditRefused):
        apply_line_edits(DRAFT, [LineEdit(1, 1, "04.12.26", "04.12.26\nвступ")])


def test_a_theme_without_context_keeps_its_tasks() -> None:
    text = DRAFT + "\n\n2. iHerb\n\n2.1. Зробити\nВідповідальний: Олена."

    assert renumber(text) == text


def test_a_date_that_looks_like_a_task_number_stays() -> None:
    text = DRAFT + "\n14.12. Новий етап стартує"

    assert renumber(text) == text


def test_an_initial_does_not_cut_the_name() -> None:
    people = [person("owner", "Ян Власник"), person("mark", "Марко О. Коваленко")]
    before = "Відповідальний: Марко О. Коваленко. Звіт."

    assert recipients_after_edit(["owner", "mark"], "owner", people, before, "") == ["owner"]


def test_one_chat_is_not_added_twice() -> None:
    twin = Manager("twin", "Марко", (), telegram_chat_id="owner-chat")
    people = [person("owner", "Ян Власник"), twin]

    result = recipients_after_edit(["owner"], "owner", people, "", "Відповідальний: Марко.")

    assert result == ["owner"]


def test_numbering_changed_since_the_reply_refuses_the_instruction() -> None:
    record = draft(DRAFT, ids="11")
    svc, patched = make_service(record, RecordingTelegram())
    calls = with_llm(svc, EditPlan())
    seen = DRAFT.replace("1.2. Оновити", "1.3. Оновити")

    with pytest.raises(EditRefused):
        svc.edit_summary_by_instruction(
            "m-1", "прибери 1.3", replied_message_id="11", replied_text=seen
        )

    assert not calls and not patched


def test_a_refused_save_leaves_the_old_draft_on_screen() -> None:
    telegram = RecordingTelegram()
    svc, _ = make_service(draft(), telegram)
    with_llm(svc, plan_for(LONG, "2. ДРУГА ТЕМА", "2. НОВА НАЗВА"))

    def refuse(meeting_id, changes):
        raise RuntimeError("sheets quota")

    svc.sheets.patch_meeting = refuse

    with pytest.raises(RuntimeError):
        svc.edit_summary_by_instruction("m-1", "перейменуй")

    assert not [call for call in telegram.calls if call[0] == "delete"]


# --- what the fourth review found ---


def test_a_name_in_the_expected_result_gets_nothing() -> None:
    people = [person("owner", "Ян Власник"), person("olena", "Олена"), person("mark", "Марко")]
    line = "Відповідальний: Олена А.. Очікуваний результат — Марко має звіт"

    assert recipients_after_edit(["owner"], "owner", people, "", line) == ["owner", "olena"]


def test_a_shared_chat_stays_while_one_of_its_people_has_a_task() -> None:
    first = Manager("a", "Олена", (), telegram_chat_id="shared")
    second = Manager("b", "Марко", (), telegram_chat_id="shared")
    people = [person("owner", "Ян Власник"), first, second]
    before = "Відповідальний: Олена.\nВідповідальний: Марко."

    result = recipients_after_edit(
        ["owner", "a"], "owner", people, before, "Відповідальний: Марко."
    )

    assert result == ["owner", "b"]


def test_a_first_part_pasted_into_a_long_draft_erases_nothing() -> None:
    svc, patched = make_service(draft(), RecordingTelegram())

    with pytest.raises(ValueError, match="Заміна"):
        svc.apply_summary_edit("m-1", PART_ONE.replace("перша", "нова"), "11")

    assert not patched


@pytest.mark.parametrize(
    ("status", "replied"),
    [("draft", "9"), ("sent", "26")],
    ids=["replaced draft", "already sent"],
)
def test_a_late_replacement_changes_nothing(status: str, replied: str) -> None:
    record = draft(DRAFT, ids="26", summary_status=status)
    svc, patched = make_service(record, RecordingTelegram())

    with pytest.raises(ValueError):
        svc.apply_summary_edit("m-1", DRAFT.replace("переносимо", "перенесли"), replied)

    assert not patched


def test_a_blank_line_does_not_tell_twin_lines_apart() -> None:
    twins = DRAFT.replace("Таблиця свіжа.", "Звіт у чаті.")
    line = "Відповідальний: Олена. Звіт у чаті."

    with pytest.raises(EditRefused):
        apply_line_edits(twins, [LineEdit(8, 9, line, "Відповідальний: Ян.")])


def test_a_theme_survives_the_loss_of_its_first_task() -> None:
    text = DRAFT + "\n\n2. iHerb\n\n2.2. Зробити\nВідповідальний: Олена."

    assert renumber(text).endswith("2. iHerb\n\n2.1. Зробити\nВідповідальний: Олена.")


def test_a_date_with_the_theme_number_stays_a_date() -> None:
    text = DRAFT + "\n1.12. Початок робіт"

    assert renumber(text) == text


def test_an_unsynced_sheet_edit_reaches_the_chat_before_numbers_are_compared() -> None:
    telegram = RecordingTelegram()
    svc, _ = make_service(draft(DRAFT, ids="11", synced=False), telegram)
    calls = with_llm(svc, EditPlan())

    with pytest.raises(EditRefused, match="новіший"):
        svc.edit_summary_by_instruction(
            "m-1",
            "прибери 1.1",
            replied_message_id="11",
            replied_text=DRAFT.replace("1.2. Оновити", "1.3. Оновити"),
        )

    assert not calls
    assert any(call[0] == "edit" for call in telegram.calls)
