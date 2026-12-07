from .meeting_summary import CLOSED_HEADER
from .models import CalendarMeeting, Manager

LANGUAGE_RULE = """
Write every text value in the JSON response in UKRAINIAN, regardless of the
transcript language. This applies to action, responsible, evidence,
evidence_excerpt, verification, next_check_question, context, title and topic
fields. Only evidence_excerpt may keep the original wording when quoting
verbatim. Never answer in English or Russian.
""".strip()

GROUNDING_RULE = """
Every statement must be traceable to something a participant actually said.
You are recording a conversation, not explaining it.

- Roles, statuses and relationships ("нова менеджерка", "керівник напряму",
  "новий клієнт") only if the transcript says so. If people are referred to
  vaguely, stay vague: "ті, з ким працюємо" is honest, an invented job title
  is not.
- Causes and motives ("через те, що...", "оскільки...") only when a participant
  states the cause. Do not supply the reason yourself, however obvious it seems.
- Names, companies, tools, numbers, amounts: only those spoken. Never normalise
  a half-heard name into a plausible one.
- Never smooth a gap. If the transcript is unclear about who does what or why,
  write less rather than filling it in. A short honest context beats a fluent
  invented one.
- Prefer the participants' own words over a polished paraphrase, especially for
  anything a person could later be held to.
- expected_result is what the participants said they would get, not what you
  judge a good outcome would be.

The reader validates this text and sends it to the other participant. A fluent
sentence they never said is worse than a gap they can fill in themselves.
""".strip()

DEADLINE_RULES = """
Deadlines: never invent one, but do resolve the ones that were spoken.

A deadline may be set ONLY if the transcript contains an actual time expression
attached to that task. If the people agreed on the task but said nothing about
timing, the deadline stays EMPTY. An empty deadline is a correct answer; a
plausible-looking date that nobody said is a defect, because a human will trust
it. When in doubt, leave it empty.

When timing IS spoken, resolve it against the meeting start date above and
return an ISO date (YYYY-MM-DD):
- "через тиждень" / "за тиждень" -> anchor + 7 days.
- "через пару днів" / "через кілька днів" -> anchor + 3 days.
- "через два тижні" -> anchor + 14 days. "через місяць" -> anchor + 1 month.
- "завтра" -> anchor + 1 day. "післязавтра" -> anchor + 2 days.
- "до п'ятниці" / any weekday -> the next occurrence of that weekday after the
  anchor (if the meeting itself is on that weekday, use the following week).
- "до кінця тижня" -> the Friday of the meeting's week.
- "до кінця місяця" -> the last day of the meeting's month.
- An explicit date without a year ("до 28.07") -> that date in the meeting's
  year, unless it would fall before the anchor, then the next year.

These do NOT justify a date, because they fix no moment: "як буде час",
"після релізу", "коли звільнюсь", "до наступної зустрічі", "найближчим часом",
"на цьому тижні" said as doubt rather than a commitment ("не знаю, чи встигну
на цьому тижні"). Leave deadline empty and put the phrase in deadline_note.

Always copy the wording the transcript actually used into deadline_note, so a
human can verify what was agreed against what you computed.
""".strip()

CLOSURE_RULES = f"""
Go through the checklist item by item and look for a verdict on each one
anywhere in the transcript. The host usually walks the agenda out loud, often
one short sentence per item, sometimes as a quick recap at the very end of the
call. Every verdict you find goes into the "closed" list:
- done, resolved or answered ("зробили", "запустили", "я вже додав",
  "розібралися", "надіслала") -> verdict "зроблено";
- dropped as no longer relevant ("неактуально", "знімаємо", "не повертаємось",
  "не переносимо") -> verdict "знято", plus the reason in a few words when one
  was given ("знято, клієнт в архіві"). A status alone ("пішов в архів",
  "чекаємо відповіді") is not a verdict: the item stays open.
A one-line verdict counts exactly as much as a long discussion. For an item on
the checklist, a request not to carry it over or not to put it into the
follow-up ("не включай у фолоап", "не треба переносити") is itself a verdict
to drop it: list it as "знято". Leaving such an item out would do the opposite
of what was asked, because anything not closed here stays open. A topic that
is NOT on the checklist and that someone asks to keep out of the follow-up
stays out entirely: no theme, no closed entry.

When the answer to an item is a new task (someone takes it on, a next step is
agreed), write that task in its theme as usual. Close the old item only when
it is itself done or dropped; closing it never closes the new task.

Word each closed item the way the checklist words it, so a later step can
match it. List only verdicts the transcript actually contains: an item that
was merely discussed, is still in progress, or never came up stays out of this
list. Never infer that something is done from silence. Do not create a theme
just to report a closure; the closed list is where closures go. Items already
listed under "{CLOSED_HEADER}" in an earlier follow-up are closed:
never list them again. The "Підсумок зустрічі" list of an earlier follow-up is
only a table of contents: take no item from it.
""".strip()


def build_summary_prompt(
    manager: Manager,
    meeting: CalendarMeeting,
    transcript: str,
    previous_followups: list[str] | None = None,
    agenda: str = "",
) -> str:
    """Draft the follow-up; `agenda` is the list prepared for THIS meeting.

    The agenda (from the event's own notes) and the earlier follow-ups form
    the checklist of items still open going in. Each verdict on them is
    recorded in its own list instead of being woven into a theme: woven in,
    one-line verdicts were lost about half the time, and an item stays on the
    next agenda until a follow-up explicitly closes it.
    """
    checklist = []
    if agenda.strip():
        checklist.append(
            f"--- Agenda prepared for THIS meeting (from its calendar event) ---\n{agenda.strip()}"
        )
    checklist.extend(
        f"--- Follow-up from {index} meeting(s) ago ---\n{text}"
        for index, text in enumerate(previous_followups or [], 1)
    )
    checklist_text = "\n\n".join(checklist)
    checklist_section = (
        f"""
Below is the checklist of items that were still open going into this meeting:
the agenda prepared for it, when there is one, and the follow-ups from the
meetings before. A later step treats an item as closed only when a follow-up
says so explicitly, since silence is never read as completion. So every
verdict the transcript gives on these items has to be recorded here.

{CLOSURE_RULES}

{checklist_text}
"""
        if checklist
        else ""
    )
    return f"""You are an operations assistant writing a post-meeting follow-up.

Manager: {manager.manager_name}
Meeting title: {meeting.title}
Meeting start: {meeting.start_at.isoformat()}

{LANGUAGE_RULE}

{GROUNDING_RULE}

{DEADLINE_RULES}
{checklist_section}

Name people by their full name exactly as the transcript introduces them:
first name and last name (for example "Ірина Коваленко"). Use the full name on
first mention inside a theme. Never invent a Telegram nickname or handle, and
never write a bare @ tag.

Return JSON only with this exact shape:
{{
  "themes": [
    {{
      "title": "THEME NAME IN UPPERCASE, 3-5 words",
      "context": "1-3 sentences: facts, decisions, what affects next steps",
      "tasks": [
        {{
          "action": "verb + what to do, plus до DD.MM ONLY if timing was spoken",
          "responsible": "full name, first and last",
          "expected_result": "concrete expected outcome",
          "deadline_note": "the timing wording from the transcript, or empty"
        }}
      ]
    }}
  ],
  "closed": [
    {{
      "item": "a checklist item this meeting closed, worded as the checklist words it",
      "verdict": "зроблено, or знято plus the reason given, in a few words"
    }}
  ]
}}

Rules:
- closed holds the verdicts on checklist items, as described above. It stays
  empty when there is no checklist or the transcript closes nothing on it.
- Every theme discussed becomes an entry in themes, in the order it came up.
- A theme that is only a status update has an empty tasks list. Do not invent tasks.
- Add a task whenever the participants agree that someone will do something,
  even without a date and even when it is said softly ("давай спробую",
  "домовились, зафіксували", "заплануємо", "тоді лишаємо X і Y"). "Ми" about
  the manager's own client or project means the manager does it, unless the
  host says he will. When the meeting picks clients or projects for a task,
  put every pick in that one task, the reserve too ("X і Y, запасний Z").
  Vague timing ("після його відпустки", "на наступному тижні") goes into
  deadline_note. A suggestion that nobody took on stays in the context: it is
  not a task.
- A date inside action text appears ONLY when the transcript gave timing for that
  task; write it as DD.MM. Never append a date to make the task look complete.
- deadline_note carries the timing words as spoken ("завтра", "найближчим часом",
  "не знаю, чи встигну на цьому тижні"), so a human can check the date you
  computed, or see that no real deadline existed. Empty when timing never
  came up at all.
- Never use these characters anywhere in your output: * # _ ~ ` [ ] @
- Keep everything grounded in the transcript. Do not speculate, do not explain,
  do not add a detail because it makes the sentence read better.

Transcript:
---
{transcript}
---
"""


def build_reminder_prompt(
    manager: Manager,
    meeting: CalendarMeeting,
    followups: list[str],
    cross_references: list[tuple[str, str]] | None = None,
    open_topics_limit: int = 5,
) -> str:
    """Brief the person running the 1:1, using the earlier follow-ups as input.

    `cross_references` are recent follow-ups from OTHER 1:1s that happen to
    name this manager — e.g. the host told Iton "I'll ask Astra about X", and
    that promise only ever gets written down in Iton's own follow-up. Passed
    in pre-filtered (see meeting_matcher.mentions_manager) so this stays a
    handful of relevant blocks, not every follow-up in the sheet.
    """
    blocks = []
    for index, followup in enumerate(followups, 1):
        label = "most recent" if index == 1 else f"{index} meetings ago"
        blocks.append(f"--- Follow-up {index} ({label}) ---\n{followup}")
    followups_text = "\n\n".join(blocks) or "(no earlier follow-ups found)"

    cross_ref_blocks = [
        f"--- From the {other_manager_name} 1:1, where {manager.manager_name}'s "
        f"name comes up ---\n{text}"
        for other_manager_name, text in cross_references or []
    ]
    cross_ref_text = ("\n\n" + "\n\n".join(cross_ref_blocks)) if cross_ref_blocks else ""

    return f"""You are briefing the person who runs a recurring 1:1, shortly before it starts.

Manager they are meeting: {manager.manager_name}
Upcoming meeting: {meeting.title}
Upcoming meeting start: {meeting.start_at.isoformat()}

{LANGUAGE_RULE}

You are given the follow-ups written after the previous meetings, newest first.
Each one already lists the themes, the tasks agreed and who owns them. Work only
from these: every item you report must appear in them.

Follow-ups written before 12.10 open with a short list under the heading
"Підсумок зустрічі". IGNORE that list completely. It is only a table of
contents, and the host prunes the numbered theme blocks below it without
always pruning the list, so a line there may name a theme that was
deliberately removed. Take every item solely
from the numbered theme blocks ("1. THEME", "1.1. task") and their tasks. If a
topic appears in that opening list but has no numbered block, it does not exist
for you: never turn it into a question, a commitment or a carried-over item.

A follow-up may end with a block headed "{CLOSED_HEADER}". Each line
there names an item from an earlier meeting and its verdict: "зроблено" (done)
or "знято" (dropped). That item is CLOSED as of that follow-up: never report
it, or anything that is plainly the same item in other words, as it was raised
in that follow-up or in any older one. A closure never reaches forward: a task
written in the numbered themes of the same follow-up, or in any newer
follow-up, is a new commitment and stays open even when it concerns the same
subject (a closed "запитати у Ксю про рахунок" does not close a new "нагадати
Ксю про рахунок"). The block is a record of closures, not a theme: take no
item from it.

Return JSON only with this exact shape:
{{
  "commitments": [
    {{
      "who": "full name of the person who promised",
      "what": "what they promised to have ready",
      "timing": "the deadline agreed, as the follow-up states it, or empty",
      "since": "the meeting it was agreed at, e.g. 'зустріч 27.07'"
    }}
  ],
  "carried_over": [
    {{
      "what": "the unresolved item",
      "who": "full name of the person who owns it",
      "timing": "the deadline that was agreed and has passed, or empty",
      "since": "where it came from and whether it resurfaced, e.g. "
               "'зустріч 20.07' or 'зустріч 20.07, більше не згадувалась'"
    }}
  ],
  "open_topics": [
    {{
      "topic": "what was raised and left undecided",
      "question": "what the host should ask to close it",
      "since": "the meeting it was raised at, e.g. 'зустріч 27.07'"
    }}
  ]
}}

How to fill each section:
- commitments: tasks from the MOST RECENT follow-up that should be ready by the
  upcoming meeting. Include the person who owns each one.
- commitments also includes cross-referenced promises, if any blocks below are
  labeled "From the ... 1:1, where {manager.manager_name}'s name comes up": add
  an item ONLY when the HOST (not the other manager) explicitly promised,
  during that OTHER meeting, to raise or do something specifically involving
  this person by name. A passing mention of the name is not a commitment —
  skip it. Set "who" to the host's own name and "since" to name that other
  meeting, e.g. "зустріч з Iton, 21.09".
- carried_over: anything from an EARLIER follow-up that still has no resolution.
  Two cases both belong here, and both matter:
  1. Raised again in a later follow-up without being closed — it keeps coming
     back. Put such a task here rather than in commitments.
  2. Raised once and never mentioned again in any later follow-up — it was
     quietly dropped. A follow-up records what was agreed, not what was done,
     so silence is not completion. Say in `since` which meeting it came from
     and that it has not come up since.
  Leave this list empty only when there is a single follow-up to work from.
- open_topics: questions LEFT OPEN at a meeting, with nobody owning them: what
  the host should raise so it does not get lost. List a topic when a follow-up
  shows one of these:
  - a decision not taken yet or explicitly put off ("чи беремо в роботу",
    "повернемось після…", "поки не вирішили", "треба погодити");
  - a question someone asked that got no answer;
  - an issue still unresolved that came up in more than one follow-up, so it
    keeps coming back: list these first and say so in `since`.
  A theme that only reports a status, a result, a mood or work in progress,
  with nothing left to decide ("клієнт задоволений", "кампанії запущено",
  "оплата очікується в кінці місяця"), is NOT an open topic, even with no task
  under it: the host will hear the news at the next meeting anyway.
  Take topics from the most recent follow-up (Follow-up 1), however long ago it
  was written. From an older follow-up take only an issue that keeps coming
  back; a topic raised once in an older follow-up and never again has faded:
  leave it out. (Tasks are different: they have an owner, and carried_over
  keeps them.)
  Never restate a commitment or a carried-over item here: the host already reads
  those lists and will ask about them. At most {open_topics_limit}, most
  important first. Return an empty list only when nothing was left open.

Always fill who, timing and since when the follow-up states them: the host reads
this to know who owes what, by when, and which meeting it came from. Leave a
field empty only when the follow-up genuinely does not say.

Do not invent progress: a follow-up records what was agreed, not what was
delivered, so treat every task as still open unless a later follow-up says
otherwise, in a theme or in its "{CLOSED_HEADER}" block. Never use
these characters: * # _ ~ ` [ ] @

{followups_text}{cross_ref_text}
"""


def build_host_tasks_prompt(
    followup: str,
    host_names: list[str],
    meeting_date: str,
    other_managers: list[str] | None = None,
) -> str:
    """Pull out only what the host personally committed to, with resolvable dates."""
    names = ", ".join(host_names) or "(unknown)"
    others = ", ".join(other_managers or [])
    exclusion_rule = (
        f"""
- Skip a task when it is really a promise to raise or do something specifically
  WITH one of these other people, by name: {others}. That belongs to their own
  1:1 (they get it there instead) — do not also file it here as a generic task.
"""
        if others
        else ""
    )
    return f"""You are reading a confirmed 1:1 follow-up and listing the tasks that belong to
the person who runs the meeting, so they can be put on their calendar.

The host is known by these names: {names}
The meeting took place on: {meeting_date}

{LANGUAGE_RULE}

Return JSON only with this exact shape:
{{
  "tasks": [
    {{
      "task": "what the host has to do, as a short imperative line",
      "deadline": "YYYY-MM-DD or empty"
    }}
  ]
}}

Rules:
- Include a task ONLY when the follow-up names the host as responsible for it
  (the "Відповідальний:" line, or the task text itself). Tasks owned by anyone
  else are not the host's and must be left out.
- Deadlines in the follow-up are written as "до DD.MM". Resolve them to a full
  ISO date using the meeting year; a date earlier than the meeting means the
  following year. Leave deadline empty when the follow-up gives none — never
  invent a plausible one, and never reuse the meeting date as a stand-in.
- Keep the task text close to the follow-up wording. Do not invent tasks.
- Ignore the block headed "{CLOSED_HEADER}" entirely: it lists items
  already done or dropped, never a task to schedule.
- Never use these characters: * # _ ~ ` [ ] @
{exclusion_rule}
Follow-up:
---
{followup}
---
"""


def build_edit_prompt(
    numbered_draft: str,
    instruction: str = "",
    previous_followups: list[str] | None = None,
) -> str:
    """Ask for line operations that carry out the host's wish on a drafted follow-up.

    The earlier follow-ups are there for one reason: an item that lives in them
    returns to the agenda unless this follow-up says it is closed, so merely
    deleting it from the draft would not remove it.
    """
    earlier = "\n\n".join(
        f"--- Earlier follow-up {index} ---\n{text}"
        for index, text in enumerate(previous_followups or [], 1)
    )
    earlier_section = (
        f"""
Follow-ups of earlier meetings, for reference only. Some may come from a
meeting with somebody else, where the host promised something about this
participant. Never edit them and never copy a task from them unless the host
asks for it:
<earlier>
{earlier}
</earlier>
"""
        if earlier
        else ""
    )
    source = (
        f"The host's instruction:\n<instruction>\n{instruction}\n</instruction>"
        if instruction
        else "The host's instruction is the attached voice note. It may mix Ukrainian and Russian."
    )
    return f"""
You are editing a 1:1 meeting follow-up that is already written. The host, who
ran the meeting, asks for changes before it is sent to the other participant.

{source}

Do not rewrite the follow-up. Return only line operations on the numbered draft.
Each edit replaces lines start..end (inclusive) with new_text:
- to delete lines, new_text is "";
- to add lines after line N, replace line N with its own text plus the new lines;
- first_line and last_line copy lines start and end exactly as they stand,
  without the "N| " prefix; an empty line is "";
- every edit has all five fields, new_text included;
- a line that occurs more than once in the draft does not identify a place:
  widen the range so that it starts or ends on a line that occurs once (the
  numbered task line, for instance) and repeat the unchanged lines in new_text.
Edits must not overlap. Never change lines 1 and 2: the date and the meeting name.

Rules:
- Change only what the host asked for. Leave every other line as it is.
- Add no fact, name, number or date that is not in the instruction or the draft.
- Keep the format. A theme is a line "N. TITLE IN CAPITALS" and "Контекст:";
  a task is a line "N.M. action" followed by a line starting with
  "Відповідальний:". Numbers are recalculated after your edits: do not edit a
  line only to renumber it, and give a new theme or task any suitable number.
  Keep the blank lines between blocks as the draft has them.
- Deadlines are written "до ДД.ММ". Resolve relative wording ("у п'ятницю",
  "через тиждень") against the meeting date on line 1.
- If the host says an item is already done or dropped, delete its task and add
  the line "— <item> — зроблено" or "— <item> — знято" to the block headed
  "{CLOSED_HEADER}" at the end of the draft; create that block if there is none.
  If the host only asks to delete or remove something, delete it. But when it
  repeats an item still open in the earlier follow-ups below, also add its
  "— <item> — знято" line there, or the item comes back on the next agenda.
- The host may point at a task by its number or by its meaning. If you cannot
  tell which one is meant, or the message is not a request to change the draft,
  return no edits and ask one short question in "question". A question and
  edits never go together: with a question, nothing is changed.
- All text is in Ukrainian. Never use these characters: * # _ ~ ` [ ] @

Return JSON only with this exact shape:
{{
  "heard": "for a voice note: the instruction as you heard it; otherwise empty",
  "edits": [
    {{"start": 1, "end": 1, "first_line": "", "last_line": "", "new_text": ""}}
  ],
  "changes": ["one short line per change made, for the host"],
  "question": "empty when the edits carry out the instruction"
}}
{earlier_section}
Draft:
<draft>
{numbered_draft}
</draft>
"""
