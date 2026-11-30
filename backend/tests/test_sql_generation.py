import asyncio
from types import SimpleNamespace

import httpx
import openai
import pytest
from sqlalchemy import select

from app.database.models import QueryJob, QueryJobStep
from app.services.llm_service import (
    LLMRequestError,
    LLMResponse,
    LLMService,
    LLMTransientError,
)
from app.tasks.sql_generation import (
    PARSE_FEEDBACK,
    UnanswerableQuestion,
    UnparseableResponse,
    build_messages,
    generate_sql,
    parse_response,
)
from app.workflows.context import (
    ColumnInfo,
    SchemaContext,
    TableInfo,
    TextToSQLContext,
)
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    RetryableTaskError,
    WorkflowStateError,
)
from app.workflows.executor import StepDefinition
from app.workflows.runner import WorkflowDefinition, run_workflow
from app.workflows.text_to_sql import (
    TEXT_TO_SQL_WORKFLOW,
    build_context,
    job_updates,
)

SCHEMA = SchemaContext(
    dialect="sqlite",
    tables=(
        TableInfo(
            name="employees",
            row_count=300,
            columns=(
                ColumnInfo("employee_id", "INTEGER", nullable=False, primary_key=True),
                ColumnInfo("department", "TEXT", nullable=False,
                           sample_values=("Engineering", "Sales")),
            ),
        ),
    ),
)


def make_context(**kwargs):
    return TextToSQLContext(
        job_id="job-1",
        question="How many engineers are there?",
        schema=SCHEMA,
        **kwargs,
    )


class FakeLLM:
    """Stands in for LLMService; replies (or raises) from a script."""

    model = "fake-model"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return LLMResponse(content=reply, model=self.model,
                           prompt_tokens=100, completion_tokens=20)


@pytest.fixture
def use_llm(monkeypatch):
    def install(*replies):
        fake = FakeLLM(*replies)
        monkeypatch.setattr("app.tasks.sql_generation.get_llm_service", lambda: fake)
        return fake
    return install


GOOD_REPLY = (
    '{"sql": "SELECT COUNT(*) AS engineers FROM employees '
    "WHERE department = 'Engineering';\", "
    '"explanation": "Counts employees in Engineering."}'
)


# --------------------------------------------------
# Prompt
# --------------------------------------------------

def test_prompt_contains_schema_question_and_rules():
    system, user = build_messages(make_context())

    assert system["role"] == "system"
    assert "expert sqlite data analyst" in system["content"]
    assert "CREATE TABLE employees (" in system["content"]
    assert "-- values: 'Engineering', 'Sales'" in system["content"]
    assert "BOOLEAN columns store 1 for true" in system["content"]
    assert '"sql"' in system["content"]

    assert user == {"role": "user", "content": "Question: How many engineers are there?"}


def test_prompt_includes_correction_feedback():
    context = make_context(correction_feedback=[
        "Previous SQL:\nSELECT * FROM staff\nProblem: no such table: staff",
        "Problem: " + PARSE_FEEDBACK,
    ])

    _, user = build_messages(context)

    assert "Your previous attempts were rejected" in user["content"]
    assert "Attempt 1:\nPrevious SQL:\nSELECT * FROM staff" in user["content"]
    assert "Attempt 2:\nProblem: Your previous response could not be parsed" in user["content"]


# --------------------------------------------------
# Response parsing
# --------------------------------------------------

@pytest.mark.parametrize("content", [
    '{"sql": "SELECT 1;", "explanation": "One."}',
    '```json\n{"sql": "SELECT 1", "explanation": "One."}\n```',
    '<think>The user wants one.</think>\n{"sql": "SELECT 1", "explanation": "One."}',
    'Sure! Here is the query:\n{"sql": "SELECT 1", "explanation": "One."}\nHope it helps.',
])
def test_parse_response_tolerates_wrapping(content):
    assert parse_response(content) == ("SELECT 1", "One.")


def test_parse_response_falls_back_to_sql_block():
    assert parse_response("```sql\nSELECT 1;\n```") == ("SELECT 1", "")


def test_parse_response_detects_unanswerable_question():
    with pytest.raises(UnanswerableQuestion, match="weather"):
        parse_response('{"sql": null, "explanation": "There is no weather data."}')


@pytest.mark.parametrize("content", [
    "I cannot help with that.",
    '{"sql": "", "explanation": ""}',
    '{"sql": 42, "explanation": "x"}',
    '["SELECT 1"]',
])
def test_parse_response_rejects_unusable_replies(content):
    with pytest.raises(UnparseableResponse):
        parse_response(content)


# --------------------------------------------------
# Task
# --------------------------------------------------

def test_generate_sql_populates_context(use_llm):
    llm = use_llm(GOOD_REPLY)
    context = make_context()

    summary = generate_sql(context)

    assert context.generated_sql == (
        "SELECT COUNT(*) AS engineers FROM employees WHERE department = 'Engineering'"
    )
    assert context.sql_explanation == "Counts employees in Engineering."
    assert summary["sql"] == context.generated_sql
    assert summary["model"] == "fake-model"
    assert summary["tokens"] == 120
    assert len(llm.calls) == 1


def test_generate_sql_requires_schema(use_llm):
    use_llm(GOOD_REPLY)
    context = TextToSQLContext(job_id="j", question="q?")

    with pytest.raises(WorkflowStateError, match="schema"):
        generate_sql(context)


@pytest.mark.parametrize(("llm_error", "task_error"), [
    (LLMTransientError("rate limited"), RetryableTaskError),
    (LLMRequestError("invalid api key"), FatalTaskError),
])
def test_llm_errors_are_classified(use_llm, llm_error, task_error):
    use_llm(llm_error)

    with pytest.raises(task_error):
        generate_sql(make_context())


def test_unanswerable_question_is_fatal(use_llm):
    use_llm('{"sql": null, "explanation": "No weather data."}')

    with pytest.raises(FatalTaskError, match="No weather data"):
        generate_sql(make_context())


def test_unparseable_reply_is_correctable(use_llm):
    use_llm("Sorry, I can't.")

    with pytest.raises(CorrectableTaskError) as err:
        generate_sql(make_context())

    assert err.value.feedback == PARSE_FEEDBACK
    assert "Sorry" in err.value.details["response"]


# --------------------------------------------------
# Through the runner: bad reply -> correction loop -> success
# --------------------------------------------------

def test_unparseable_reply_triggers_regeneration(use_llm, session_factory):
    llm = use_llm("not json at all", GOOD_REPLY)

    def set_schema(ctx):
        ctx.schema = SCHEMA

    real = {"context_retrieval": set_schema, "sql_generation": generate_sql}
    workflow = WorkflowDefinition(
        name="test",
        build_context=build_context,
        job_updates=job_updates,
        correction=TEXT_TO_SQL_WORKFLOW.correction,
        steps=tuple(
            StepDefinition(name=name, task=real.get(name, lambda ctx: None))
            for name in TEXT_TO_SQL_WORKFLOW.step_names
        ),
    )

    with session_factory() as db:
        job = QueryJob(question="How many engineers?", status="QUEUED", idempotency_key="k")
        db.add(job)
        db.flush()
        for order, name in enumerate(TEXT_TO_SQL_WORKFLOW.step_names, start=1):
            db.add(QueryJobStep(job_id=job.id, step_name=name, step_order=order))
        db.commit()
        job_id = job.id

    status = asyncio.run(run_workflow(workflow, job_id, session_factory=session_factory))

    assert status == "COMPLETED"
    assert len(llm.calls) == 2
    second_prompt = llm.calls[1][1]["content"]
    assert "Problem: " + PARSE_FEEDBACK in second_prompt

    with session_factory() as db:
        job = db.get(QueryJob, job_id)
        assert "department = 'Engineering'" in job.generated_sql
        step = db.scalar(select(QueryJobStep).where(
            QueryJobStep.job_id == job_id, QueryJobStep.step_name == "sql_generation"
        ))
        assert step.attempt == 2


# --------------------------------------------------
# LLM service error mapping (no network)
# --------------------------------------------------

REQUEST = httpx.Request("POST", "https://llm.test/v1/chat/completions")


def status_error(cls, code):
    return cls("boom", response=httpx.Response(code, request=REQUEST), body=None)


def service_raising(exc):
    def create(**kwargs):
        raise exc
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return LLMService(client, "m")


def service_returning(content):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        model="m-2024",
        usage=SimpleNamespace(prompt_tokens=5, completion_tokens=7),
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kwargs: response
    )))
    return LLMService(client, "m")


@pytest.mark.parametrize("exc", [
    openai.APITimeoutError(request=REQUEST),
    openai.APIConnectionError(request=REQUEST),
    status_error(openai.RateLimitError, 429),
    status_error(openai.InternalServerError, 503),
])
def test_service_maps_transient_errors(exc):
    with pytest.raises(LLMTransientError):
        service_raising(exc).complete([])


@pytest.mark.parametrize("exc", [
    status_error(openai.AuthenticationError, 401),
    status_error(openai.PermissionDeniedError, 403),
    status_error(openai.NotFoundError, 404),
    status_error(openai.BadRequestError, 400),
])
def test_service_maps_permanent_errors(exc):
    with pytest.raises(LLMRequestError):
        service_raising(exc).complete([])


def test_service_returns_content_and_usage():
    response = service_returning("hello").complete([{"role": "user", "content": "hi"}])

    assert response.content == "hello"
    assert response.model == "m-2024"
    assert response.total_tokens == 12


def test_service_treats_empty_reply_as_transient():
    with pytest.raises(LLMTransientError, match="empty"):
        service_returning("  ").complete([])
