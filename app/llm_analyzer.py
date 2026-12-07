import json
import logging
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from .config import Settings
from .models import (
    CalendarMeeting,
    ClosedItem,
    EditPlan,
    HostTask,
    LineEdit,
    Manager,
    MeetingReminder,
    MeetingSummary,
    ReminderCarryOver,
    ReminderCommitment,
    ReminderOpenTopic,
    SummaryTask,
    SummaryTheme,
)
from .prompts import (
    build_edit_prompt,
    build_host_tasks_prompt,
    build_reminder_prompt,
    build_summary_prompt,
)

LOGGER = logging.getLogger(__name__)

ModelT = TypeVar("ModelT", bound=BaseModel)


class RawCommitment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    who: str = ""
    what: str
    timing: str = ""
    since: str = ""


class RawCarryOver(BaseModel):
    model_config = ConfigDict(extra="ignore")

    what: str
    who: str = ""
    timing: str = ""
    since: str = ""


class RawOpenTopic(BaseModel):
    model_config = ConfigDict(extra="ignore")

    topic: str
    question: str = ""
    since: str = ""


class RawReminder(BaseModel):
    model_config = ConfigDict(extra="ignore")

    commitments: list[RawCommitment] = Field(default_factory=list)
    carried_over: list[RawCarryOver] = Field(default_factory=list)
    open_topics: list[RawOpenTopic] = Field(default_factory=list)


class RawHostTask(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task: str
    deadline: str = ""


class RawHostTasks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tasks: list[RawHostTask] = Field(default_factory=list)


class RawSummaryTask(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str
    responsible: str = ""
    expected_result: str = ""
    deadline_note: str = ""


class RawSummaryTheme(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str
    context: str = ""
    tasks: list[RawSummaryTask] = Field(default_factory=list)


class RawClosedItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    item: str
    verdict: str = ""


class RawSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    themes: list[RawSummaryTheme] = Field(default_factory=list)
    closed: list[RawClosedItem] = Field(default_factory=list)


class RawLineEdit(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start: int
    end: int
    first_line: str
    last_line: str
    # Required: "" means delete, so a forgotten field must not pass for it.
    new_text: str


class RawEditPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    heard: str = ""
    edits: list[RawLineEdit] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list)
    question: str = ""


class LLMAnalyzer:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.provider = settings.llm_provider.casefold()
        self.client = self._build_client()

    def prepare_reminder(
        self,
        manager: Manager,
        meeting: CalendarMeeting,
        followups: list[str],
        cross_references: list[tuple[str, str]] | None = None,
    ) -> MeetingReminder:
        limit = self.settings.reminder_open_topics_limit
        prompt = build_reminder_prompt(manager, meeting, followups, cross_references, limit)
        raw = self._generate(prompt, RawReminder)
        return normalize_reminder(raw, limit)

    def extract_host_tasks(
        self,
        followup: str,
        host_names: list[str],
        meeting_date: str,
        other_managers: list[str] | None = None,
    ) -> list[HostTask]:
        prompt = build_host_tasks_prompt(followup, host_names, meeting_date, other_managers)
        raw = self._generate(prompt, RawHostTasks)
        return normalize_host_tasks(raw)

    def summarize(
        self,
        manager: Manager,
        meeting: CalendarMeeting,
        transcript: str,
        previous_followups: list[str] | None = None,
        agenda: str = "",
    ) -> MeetingSummary:
        prompt = build_summary_prompt(manager, meeting, transcript, previous_followups, agenda)
        raw = self._generate(prompt, RawSummary)
        return normalize_summary(raw)

    def edit_followup(
        self,
        numbered_draft: str,
        instruction: str = "",
        audio: bytes | None = None,
        mime_type: str = "audio/ogg",
        previous_followups: list[str] | None = None,
    ) -> EditPlan:
        """Turn the host's typed or spoken wish into line edits of a draft."""
        if audio is not None and self.provider != "gemini":
            raise ValueError("Voice edits need LLM_PROVIDER=gemini")
        prompt = build_edit_prompt(
            numbered_draft, "" if audio is not None else instruction, previous_followups
        )
        attachment = (audio, mime_type) if audio is not None else None
        raw = self._generate(prompt, RawEditPlan, attachment)
        return normalize_edit_plan(raw)

    def _build_client(self) -> Any:
        if self.provider == "gemini":
            if not self.settings.gemini_api_key_list:
                raise ValueError("GEMINI_API_KEY is required when LLM_PROVIDER=gemini")
            from google import genai

            return {key: genai.Client(api_key=key) for key in self.settings.gemini_api_key_list}
        if self.provider == "openai":
            if not self.settings.openai_api_key:
                raise ValueError("OPENAI_API_KEY is required when LLM_PROVIDER=openai")
            from openai import OpenAI

            kwargs = {"api_key": self.settings.openai_api_key}
            if self.settings.openai_base_url:
                kwargs["base_url"] = self.settings.openai_base_url
            return OpenAI(**kwargs)
        raise ValueError("LLM_PROVIDER must be gemini or openai")

    def _generate(
        self,
        prompt: str,
        schema: type[ModelT],
        attachment: tuple[bytes, str] | None = None,
    ) -> ModelT:
        if self.provider == "gemini":
            return self._generate_gemini(prompt, schema, attachment)
        return self._generate_openai(prompt, schema)

    # Transient or capacity errors: worth trying a weaker model instead of failing.
    FALLBACK_CODES = (402, 429, 500, 502, 503, 504)
    # Out of daily quota. Unlike an overload, another project's key fixes it.
    QUOTA_CODE = 429
    # The project's prepaid credits are gone: no model answers on this key, so
    # it is skipped for the rest of the chain. Another project's key fixes it.
    CREDITS_CODE = 402
    KEY_CODES = (QUOTA_CODE, CREDITS_CODE)

    def _generate_gemini(
        self,
        prompt: str,
        schema: type[ModelT],
        attachment: tuple[bytes, str] | None = None,
    ) -> ModelT:
        """Walk the model chain, strongest first, until one answers.

        The newest models are exactly the ones that return 503 under load, so a
        follow-up written by a weaker model beats no follow-up at all. A 400
        never falls through: that is our bug, and hiding it would be worse.
        """
        contents: Any = prompt
        if attachment:
            from google.genai import types

            data, mime_type = attachment
            contents = [types.Part.from_bytes(data=data, mime_type=mime_type), prompt]
        chain = self.settings.gemini_model_list
        keys = self.settings.gemini_api_key_list
        last_error: Exception | None = None
        attempt = 0
        out_of_credits: set[str] = set()
        for model in chain:
            for key in keys:
                if key in out_of_credits:
                    continue
                try:
                    response = self.client[key].models.generate_content(
                        model=model,
                        contents=contents,
                        config={
                            "response_mime_type": "application/json",
                            "response_json_schema": schema.model_json_schema(),
                        },
                    )
                    if attempt:
                        LOGGER.warning(
                            "Gemini answered on attempt %s: model %s, key %s",
                            attempt + 1,
                            model,
                            _key_label(key),
                        )
                    return parse_json_response(response.text, schema)
                except Exception as exc:
                    status = _status_code(exc)
                    if status not in self.FALLBACK_CODES:
                        raise
                    last_error = exc
                    attempt += 1
                    LOGGER.warning(
                        "Gemini %s/%s failed (%s), trying next",
                        model,
                        _key_label(key),
                        status,
                    )
                    if status == self.CREDITS_CODE:
                        out_of_credits.add(key)
                    # An overloaded model stays overloaded whoever asks: swapping
                    # keys only helps when the wall is per project (quota, credits).
                    if status not in self.KEY_CODES:
                        break
        raise RuntimeError(
            f"No Gemini model in {chain} answered on {len(keys)} key(s)"
        ) from last_error

    def _generate_openai(self, prompt: str, schema: type[ModelT]) -> ModelT:
        response = self.client.chat.completions.create(
            model=self.settings.openai_model,
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0,
        )
        content = response.choices[0].message.content or "{}"
        return parse_json_response(content, schema)


def parse_json_response(content: str, schema: type[ModelT]) -> ModelT:
    cleaned = content.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    try:
        return schema.model_validate(json.loads(cleaned))
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("LLM returned invalid JSON") from exc


def normalize_reminder(raw: RawReminder, open_topics_limit: int = 5) -> MeetingReminder:
    commitments = tuple(
        ReminderCommitment(
            who=sanitize_text(item.who, 120),
            what=what,
            timing=sanitize_text(item.timing, 120),
            since=sanitize_text(item.since, 120),
        )
        for item in raw.commitments
        if (what := sanitize_text(item.what, 400))
    )
    carried_over = tuple(
        ReminderCarryOver(
            what=what,
            who=sanitize_text(item.who, 120),
            timing=sanitize_text(item.timing, 120),
            since=sanitize_text(item.since, 120),
        )
        for item in raw.carried_over
        if (what := sanitize_text(item.what, 400))
    )
    open_topics: list[ReminderOpenTopic] = []
    seen: set[str] = set()
    for item in raw.open_topics:
        topic = sanitize_text(item.topic, 400)
        if not topic or topic.casefold() in seen:
            continue
        seen.add(topic.casefold())
        open_topics.append(
            ReminderOpenTopic(
                topic=topic,
                question=sanitize_text(item.question, 300),
                since=sanitize_text(item.since, 120),
            )
        )
    return MeetingReminder(
        commitments=commitments,
        carried_over=carried_over,
        open_topics=tuple(open_topics[:open_topics_limit]),
    )


def normalize_edit_plan(raw: RawEditPlan) -> EditPlan:
    # new_text keeps its line breaks: it is cleaned where it is applied.
    edits = tuple(
        LineEdit(
            start=item.start,
            end=item.end,
            first_line=item.first_line,
            last_line=item.last_line,
            new_text=item.new_text.replace("\r", "").rstrip("\n"),
        )
        for item in raw.edits
    )
    return EditPlan(
        edits=edits,
        changes=tuple(line for item in raw.changes if (line := sanitize_text(item, 200))),
        question=sanitize_text(raw.question, 300),
        heard=sanitize_text(raw.heard, 600),
    )


def normalize_host_tasks(raw: RawHostTasks) -> list[HostTask]:
    tasks: list[HostTask] = []
    seen: set[str] = set()
    for item in raw.tasks:
        task = sanitize_text(item.task, 300)
        if not task or task.casefold() in seen:
            continue
        seen.add(task.casefold())
        deadline = item.deadline.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline):
            deadline = ""
        tasks.append(HostTask(task=task, deadline=deadline))
    return tasks


def normalize_summary(raw: RawSummary) -> MeetingSummary:
    themes = tuple(theme for item in raw.themes if (theme := _normalize_theme(item)) is not None)
    return MeetingSummary(themes=themes, closed=_normalize_closed(raw.closed))


def _normalize_closed(items: list[RawClosedItem]) -> tuple[ClosedItem, ...]:
    closed: list[ClosedItem] = []
    seen: set[str] = set()
    for raw_item in items:
        item = sanitize_text(raw_item.item, 300)
        if not item or item.casefold() in seen:
            continue
        seen.add(item.casefold())
        closed.append(ClosedItem(item=item, verdict=sanitize_text(raw_item.verdict, 200)))
    return tuple(closed)


def _normalize_theme(item: RawSummaryTheme) -> SummaryTheme | None:
    title = sanitize_text(item.title, 120)
    if not title:
        return None
    tasks = tuple(
        task for raw_task in item.tasks if (task := _normalize_summary_task(raw_task)) is not None
    )
    return SummaryTheme(title=title.upper(), context=sanitize_text(item.context, 800), tasks=tasks)


def _normalize_summary_task(item: RawSummaryTask) -> SummaryTask | None:
    action = sanitize_text(item.action, 500)
    if not action:
        return None
    return SummaryTask(
        action=action,
        responsible=sanitize_text(item.responsible, 200),
        expected_result=sanitize_text(item.expected_result, 500),
        deadline_note=sanitize_text(item.deadline_note, 150),
    )


FORBIDDEN_CHARS = "*#_~`[]@"
_FORBIDDEN_TABLE = str.maketrans("", "", FORBIDDEN_CHARS)


def sanitize_text(value: str, limit: int = 1000) -> str:
    """Drop markdown characters and stray tags, keeping plain names intact."""
    return " ".join(value.translate(_FORBIDDEN_TABLE).split())[:limit]


BOT_TOKEN_IN_URL = re.compile(r"bot\d+:[\w-]+")

# What a Gemini status means for the host, in words they can act on.
FAILURE_REASONS = {
    400: "запит відхилено: недійсний ключ або помилка в запиті",
    402: "скінчились кредити на ключі",
    429: "вичерпано квоту на всіх ключах",
}


def describe_failure(exc: BaseException) -> str:
    """Why the bot produced nothing, in one line for the host, without a traceback.

    Only a google-genai error is named as Gemini: Sheets and Calendar errors
    carry HTTP statuses too, and "Gemini 403" for a Calendar refusal would
    send the host looking in the wrong place.
    """
    seen: BaseException | None = exc
    while seen is not None:
        if type(seen).__module__.startswith("google.genai"):
            status = _status_code(seen)
            reason = FAILURE_REASONS.get(status or 0, "")
            if not reason and status and status >= 500:
                reason = "модель перевантажена"
            return f"Gemini {status} — {reason}" if reason else f"Gemini {status}"
        seen = seen.__cause__ or seen.__context__
    # The line goes to a chat: a Telegram URL in an error must not carry the token.
    message = BOT_TOKEN_IN_URL.sub("bot***", str(exc))
    return f"{type(exc).__name__}: {message[:200]}"


def _key_label(key: str) -> str:
    """Name a key in logs without printing it."""
    return f"...{key[-4:]}" if len(key) > 4 else "key"


def _status_code(exc: Exception) -> int | None:
    """HTTP status behind an SDK error, whichever attribute it hides it in."""
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None
