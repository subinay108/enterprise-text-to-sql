import asyncio

import pytest
from sqlalchemy import select

from app.database.models import QueryJob, QueryJobEvent, QueryJobStep
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    JobNotRunnableError,
    RetryableTaskError,
    StepFailedError,
    StepTimeoutError,
    WorkflowStateError,
)
from app.workflows.executor import (
    INTERNAL_ERROR_MESSAGE,
    RetryPolicy,
    StepDefinition,
    execute_step,
)

STEP = "sql_generation"
FAST_RETRY = RetryPolicy(max_attempts=3, backoff_base_seconds=0, jitter=False)


# --------------------------------------------------
# Fixtures
# --------------------------------------------------

@pytest.fixture
def job_id(session_factory):
    with session_factory() as db:
        job = QueryJob(
            question="How many customers?",
            status="RUNNING",
            idempotency_key="test-key",
        )
        db.add(job)
        db.flush()
        db.add(QueryJobStep(job_id=job.id, step_name=STEP, step_order=1))
        db.commit()
        return job.id


@pytest.fixture
def context(job_id):
    return TextToSQLContext(job_id=job_id, question="How many customers?")


def run(step, context, session_factory):
    return asyncio.run(
        execute_step(step, context, session_factory=session_factory)
    )


def load_step(session_factory, job_id):
    with session_factory() as db:
        return db.scalar(select(QueryJobStep).where(QueryJobStep.job_id == job_id))


def load_events(session_factory, job_id):
    with session_factory() as db:
        events = db.scalars(
            select(QueryJobEvent)
            .where(QueryJobEvent.job_id == job_id)
            .order_by(QueryJobEvent.id)
        ).all()
        return [e.payload for e in events]


# --------------------------------------------------
# Success paths
# --------------------------------------------------

def test_sync_task_enriches_context_and_completes(session_factory, job_id, context):
    def generate(ctx):
        ctx.generated_sql = "SELECT COUNT(*) FROM customers"
        return {"sql_length": len(ctx.generated_sql)}

    step = StepDefinition(name=STEP, task=generate, description="Generating SQL")
    summary = run(step, context, session_factory)

    assert context.generated_sql == "SELECT COUNT(*) FROM customers"
    assert summary == {"sql_length": 30}

    row = load_step(session_factory, job_id)
    assert row.status == "COMPLETED"
    assert row.attempt == 1
    assert row.started_at is not None and row.completed_at is not None

    events = load_events(session_factory, job_id)
    assert [e["status"] for e in events] == ["RUNNING", "COMPLETED"]
    assert events[0]["message"] == "Generating SQL"
    assert events[1]["summary"] == {"sql_length": 30}


def test_async_task_is_awaited(session_factory, job_id, context):
    async def generate(ctx):
        await asyncio.sleep(0)
        ctx.generated_sql = "SELECT 1"

    run(StepDefinition(name=STEP, task=generate), context, session_factory)

    assert context.generated_sql == "SELECT 1"
    assert load_step(session_factory, job_id).status == "COMPLETED"


def test_no_db_transaction_is_held_while_task_runs(session_factory, job_id, context):
    """A long LLM call must not block other writers to app.db."""

    def task(ctx):
        with session_factory() as db:
            db.add(QueryJobEvent(job_id=ctx.job_id, event_type="probe", payload={}))
            db.commit()  # would raise "database is locked" if executor held a lock

    run(StepDefinition(name=STEP, task=task), context, session_factory)
    assert load_step(session_factory, job_id).status == "COMPLETED"


# --------------------------------------------------
# Retries
# --------------------------------------------------

def test_retryable_error_is_retried_until_success(session_factory, job_id, context):
    calls = {"n": 0}

    def flaky(ctx):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RetryableTaskError("LLM rate limited")

    run(StepDefinition(name=STEP, task=flaky, retry=FAST_RETRY), context, session_factory)

    row = load_step(session_factory, job_id)
    assert row.status == "COMPLETED"
    assert row.attempt == 3
    assert row.error_message is None

    statuses = [e["status"] for e in load_events(session_factory, job_id)]
    assert statuses == [
        "RUNNING", "RETRYING", "RUNNING", "RETRYING", "RUNNING", "COMPLETED",
    ]


def test_retryable_error_fails_after_max_attempts(session_factory, job_id, context):
    def always_down(ctx):
        raise RetryableTaskError("LLM unavailable")

    step = StepDefinition(name=STEP, task=always_down, retry=FAST_RETRY)

    with pytest.raises(StepFailedError) as err:
        run(step, context, session_factory)

    assert err.value.attempts == 3
    assert isinstance(err.value.cause, RetryableTaskError)

    row = load_step(session_factory, job_id)
    assert row.status == "FAILED"
    assert row.attempt == 3
    assert row.error_message == "LLM unavailable"


@pytest.mark.parametrize(
    "exc",
    [
        FatalTaskError("DELETE statements are not allowed"),
        CorrectableTaskError("no such column: emial", feedback="Column 'emial' does not exist"),
    ],
)
def test_non_retryable_errors_fail_immediately(session_factory, job_id, context, exc):
    def task(ctx):
        raise exc

    step = StepDefinition(name=STEP, task=task, retry=FAST_RETRY)

    with pytest.raises(StepFailedError) as err:
        run(step, context, session_factory)

    assert err.value.attempts == 1
    assert err.value.cause is exc

    row = load_step(session_factory, job_id)
    assert row.status == "FAILED"
    assert row.attempt == 1


def test_correctable_error_carries_feedback(session_factory, context):
    def task(ctx):
        raise CorrectableTaskError("bad sql", feedback="Column 'emial' does not exist")

    with pytest.raises(StepFailedError) as err:
        run(StepDefinition(name=STEP, task=task), context, session_factory)

    assert err.value.cause.feedback == "Column 'emial' does not exist"


def test_attempt_counter_accumulates_across_executions(session_factory, job_id, context):
    """The runner will re-run sql_generation during correction loops."""
    step = StepDefinition(name=STEP, task=lambda ctx: None)

    run(step, context, session_factory)
    run(step, context, session_factory)

    assert load_step(session_factory, job_id).attempt == 2


# --------------------------------------------------
# Unexpected errors, timeouts, bad return values
# --------------------------------------------------

def test_unexpected_error_is_not_leaked_to_events(session_factory, job_id, context):
    def buggy(ctx):
        raise KeyError("secret_internal_detail")

    step = StepDefinition(name=STEP, task=buggy, retry=FAST_RETRY)

    with pytest.raises(StepFailedError) as err:
        run(step, context, session_factory)

    assert err.value.attempts == 1  # bugs are never retried

    row = load_step(session_factory, job_id)
    assert "secret_internal_detail" in row.error_message

    failed_event = load_events(session_factory, job_id)[-1]
    assert failed_event["error"] == INTERNAL_ERROR_MESSAGE


def test_timeout_fails_step(session_factory, job_id, context):
    async def slow(ctx):
        await asyncio.sleep(5)

    step = StepDefinition(name=STEP, task=slow, timeout_seconds=0.05)

    with pytest.raises(StepFailedError) as err:
        run(step, context, session_factory)

    assert isinstance(err.value.cause, StepTimeoutError)
    assert load_step(session_factory, job_id).status == "FAILED"


def test_timeout_is_retried_when_policy_allows(session_factory, job_id, context):
    calls = {"n": 0}

    async def slow_then_fast(ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(5)

    policy = RetryPolicy(max_attempts=2, backoff_base_seconds=0, retry_on_timeout=True)
    step = StepDefinition(name=STEP, task=slow_then_fast, timeout_seconds=0.05, retry=policy)

    run(step, context, session_factory)

    row = load_step(session_factory, job_id)
    assert row.status == "COMPLETED"
    assert row.attempt == 2


def test_task_must_return_dict_or_none(session_factory, context):
    step = StepDefinition(name=STEP, task=lambda ctx: "not a dict")

    with pytest.raises(StepFailedError) as err:
        run(step, context, session_factory)

    assert isinstance(err.value.cause, TypeError)


# --------------------------------------------------
# Job state guard
# --------------------------------------------------

def test_step_does_not_start_when_job_is_not_running(session_factory, job_id, context):
    with session_factory() as db:
        db.get(QueryJob, job_id).status = "CANCELLED"
        db.commit()

    called = {"n": 0}

    def task(ctx):
        called["n"] += 1

    with pytest.raises(JobNotRunnableError):
        run(StepDefinition(name=STEP, task=task), context, session_factory)

    assert called["n"] == 0
    row = load_step(session_factory, job_id)
    assert row.status == "PENDING"
    assert row.attempt == 0


# --------------------------------------------------
# Context
# --------------------------------------------------

def test_context_require_reports_missing_fields(context):
    context.generated_sql = "SELECT 1"
    context.require("question", "generated_sql")

    with pytest.raises(WorkflowStateError, match="schema, validated_sql"):
        context.require("schema", "validated_sql")


def test_retry_policy_backoff_is_capped():
    policy = RetryPolicy(backoff_base_seconds=1, backoff_max_seconds=5, jitter=False)
    assert [policy.delay_for(n) for n in range(1, 6)] == [1, 2, 4, 5, 5]
