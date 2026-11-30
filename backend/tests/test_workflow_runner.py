import asyncio

import pytest
from sqlalchemy import select

from app.database.models import QueryJob, QueryJobEvent, QueryJobStep
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    RetryableTaskError,
)
from app.workflows.executor import INTERNAL_ERROR_MESSAGE, RetryPolicy, StepDefinition
from app.workflows.runner import CorrectionPolicy, WorkflowDefinition, run_workflow
from app.workflows.text_to_sql import (
    TEXT_TO_SQL_WORKFLOW,
    build_context,
    job_updates,
    prepare_sql_correction,
)

NO_WAIT = RetryPolicy(max_attempts=2, backoff_base_seconds=0, jitter=False)


# --------------------------------------------------
# A fake Text-to-SQL workflow whose tasks follow a script
# --------------------------------------------------

class Script:
    """Per-step queue of outcomes. Each call pops the next outcome:
    an Exception is raised, a callable is run, None means success."""

    def __init__(self, **outcomes):
        self.outcomes = {name: list(items) for name, items in outcomes.items()}
        self.calls: list[str] = []

    def task(self, name, effect=None):
        def run(ctx: TextToSQLContext):
            self.calls.append(name)
            queue = self.outcomes.get(name, [])
            outcome = queue.pop(0) if queue else None

            if isinstance(outcome, BaseException):
                raise outcome
            if callable(outcome):
                outcome(ctx)
            if effect:
                effect(ctx)

        return run


def set_sql(ctx):
    ctx.generated_sql = f"SELECT {len(ctx.correction_feedback)}"


def approve(ctx):
    ctx.validated_sql = ctx.generated_sql


def make_workflow(script: Script, max_corrections=2) -> WorkflowDefinition:
    def step(name, effect=None):
        return StepDefinition(name=name, task=script.task(name, effect), retry=NO_WAIT)

    return WorkflowDefinition(
        name="fake_text_to_sql",
        build_context=build_context,
        job_updates=job_updates,
        correction=CorrectionPolicy(
            restart_from="sql_generation",
            max_corrections=max_corrections,
            prepare=prepare_sql_correction,
        ),
        steps=(
            step("context_retrieval"),
            step("sql_generation", set_sql),
            step("syntax_validation"),
            step("security_validation", approve),
            step("query_execution"),
            step("result_processing"),
        ),
    )


STEP_NAMES = TEXT_TO_SQL_WORKFLOW.step_names


# --------------------------------------------------
# Helpers
# --------------------------------------------------

@pytest.fixture
def job_id(session_factory):
    with session_factory() as db:
        job = QueryJob(question="Top customers?", status="QUEUED", idempotency_key="k1")
        db.add(job)
        db.flush()
        for order, name in enumerate(STEP_NAMES, start=1):
            db.add(QueryJobStep(job_id=job.id, step_name=name, step_order=order))
        db.commit()
        return job.id


def run(workflow, job_id, session_factory):
    return asyncio.run(run_workflow(workflow, job_id, session_factory=session_factory))


def load_job(sf, job_id):
    with sf() as db:
        job = db.get(QueryJob, job_id)
        steps = {s.step_name: (s.status, s.attempt) for s in job.steps}
        return job, steps


def event_types(sf, job_id):
    with sf() as db:
        return [
            e.event_type
            for e in db.scalars(
                select(QueryJobEvent)
                .where(QueryJobEvent.job_id == job_id)
                .order_by(QueryJobEvent.id)
            )
        ]


def last_event(sf, job_id):
    with sf() as db:
        return db.scalars(
            select(QueryJobEvent)
            .where(QueryJobEvent.job_id == job_id)
            .order_by(QueryJobEvent.id.desc())
        ).first().payload


# --------------------------------------------------
# Happy path & claiming
# --------------------------------------------------

def test_successful_workflow_completes_job(session_factory, job_id):
    script = Script()
    status = run(make_workflow(script), job_id, session_factory)

    assert status == "COMPLETED"
    assert script.calls == STEP_NAMES

    job, steps = load_job(session_factory, job_id)
    assert job.status == "COMPLETED"
    assert job.started_at and job.completed_at
    assert job.generated_sql == "SELECT 0"
    assert all(v == ("COMPLETED", 1) for v in steps.values())

    types = event_types(session_factory, job_id)
    assert types[0] == "job_started"
    assert types[-1] == "completed"
    assert types.count("progress") == 2 * len(STEP_NAMES)


def test_job_is_only_claimed_once(session_factory, job_id):
    script = Script()
    workflow = make_workflow(script)

    assert run(workflow, job_id, session_factory) == "COMPLETED"
    assert run(workflow, job_id, session_factory) is None
    assert script.calls == STEP_NAMES  # second run executed nothing


def test_cancelled_job_is_not_run(session_factory, job_id):
    with session_factory() as db:
        db.get(QueryJob, job_id).status = "CANCELLED"
        db.commit()

    script = Script()
    assert run(make_workflow(script), job_id, session_factory) is None
    assert script.calls == []


# --------------------------------------------------
# Correction loop
# --------------------------------------------------

def test_correction_loop_regenerates_sql_without_refetching_schema(session_factory, job_id):
    script = Script(
        syntax_validation=[CorrectableTaskError("syntax error near FROM")],
        query_execution=[CorrectableTaskError("no such column: emial")],
    )
    status = run(make_workflow(script), job_id, session_factory)

    assert status == "COMPLETED"
    assert script.calls.count("context_retrieval") == 1
    assert script.calls.count("sql_generation") == 3

    job, steps = load_job(session_factory, job_id)
    assert job.status == "COMPLETED"
    assert job.generated_sql == "SELECT 2"  # third generation saw 2 feedback items
    assert steps["context_retrieval"] == ("COMPLETED", 1)
    assert steps["sql_generation"] == ("COMPLETED", 3)
    assert steps["syntax_validation"] == ("COMPLETED", 3)
    assert steps["query_execution"] == ("COMPLETED", 2)

    assert event_types(session_factory, job_id).count("correction") == 2


def test_correction_feedback_reaches_the_next_generation(session_factory, job_id):
    seen = []

    def capture(ctx):
        seen.append(list(ctx.correction_feedback))

    script = Script(
        sql_generation=[capture, capture],
        syntax_validation=[CorrectableTaskError("bad", feedback="missing FROM")],
    )
    run(make_workflow(script), job_id, session_factory)

    assert seen[0] == []
    assert len(seen[1]) == 1
    assert "Previous SQL:\nSELECT 0" in seen[1][0]
    assert "missing FROM" in seen[1][0]


def test_correction_loop_gives_up_after_max_corrections(session_factory, job_id):
    script = Script(
        syntax_validation=[CorrectableTaskError(f"bad sql {i}") for i in range(3)],
    )
    status = run(make_workflow(script), job_id, session_factory)

    assert status == "FAILED"
    assert script.calls.count("sql_generation") == 3

    job, steps = load_job(session_factory, job_id)
    assert job.status == "FAILED"
    assert "bad sql 2" in job.error_message
    assert "gave up after 2 correction" in job.error_message
    assert job.generated_sql == "SELECT 2"  # last attempt kept for debugging
    assert steps["syntax_validation"][0] == "FAILED"
    assert steps["security_validation"][0] == "SKIPPED"
    assert steps["result_processing"][0] == "SKIPPED"

    final = last_event(session_factory, job_id)
    assert final["status"] == "FAILED"
    assert final["step"] == "syntax_validation"


def test_correctable_error_before_restart_point_fails_job(session_factory, job_id):
    script = Script(context_retrieval=[CorrectableTaskError("weird schema")])

    assert run(make_workflow(script), job_id, session_factory) == "FAILED"
    assert "sql_generation" not in script.calls


# --------------------------------------------------
# Failures that stop the workflow
# --------------------------------------------------

def test_security_violation_stops_immediately(session_factory, job_id):
    script = Script(security_validation=[FatalTaskError("DELETE is not allowed")])

    assert run(make_workflow(script), job_id, session_factory) == "FAILED"
    assert script.calls.count("sql_generation") == 1  # no regeneration

    job, steps = load_job(session_factory, job_id)
    assert job.error_message == "DELETE is not allowed"
    assert steps["security_validation"] == ("FAILED", 1)
    assert steps["query_execution"] == ("SKIPPED", 0)
    assert last_event(session_factory, job_id)["error"] == "DELETE is not allowed"


def test_transient_errors_are_retried_inside_the_step(session_factory, job_id):
    script = Script(sql_generation=[RetryableTaskError("rate limited")])

    assert run(make_workflow(script), job_id, session_factory) == "COMPLETED"
    _, steps = load_job(session_factory, job_id)
    assert steps["sql_generation"] == ("COMPLETED", 2)
    assert event_types(session_factory, job_id).count("correction") == 0


def test_unexpected_task_error_fails_job_with_generic_message(session_factory, job_id):
    script = Script(query_execution=[ZeroDivisionError("internal detail")])

    assert run(make_workflow(script), job_id, session_factory) == "FAILED"

    job, _ = load_job(session_factory, job_id)
    assert "ZeroDivisionError" in job.error_message
    assert last_event(session_factory, job_id)["error"] == INTERNAL_ERROR_MESSAGE


def test_engine_crash_never_leaves_job_running(session_factory, job_id):
    # Remove a step row so the executor can't find it
    with session_factory() as db:
        db.delete(db.scalar(select(QueryJobStep).where(
            QueryJobStep.job_id == job_id,
            QueryJobStep.step_name == "query_execution",
        )))
        db.commit()

    assert run(make_workflow(Script()), job_id, session_factory) == "FAILED"

    job, steps = load_job(session_factory, job_id)
    assert job.status == "FAILED"
    assert steps["result_processing"][0] == "SKIPPED"


def test_cancellation_mid_run_is_respected(session_factory, job_id):
    def cancel(ctx):
        with session_factory() as db:
            db.get(QueryJob, ctx.job_id).status = "CANCELLED"
            db.commit()

    script = Script(syntax_validation=[cancel])

    assert run(make_workflow(script), job_id, session_factory) is None
    assert "security_validation" not in script.calls

    job, _ = load_job(session_factory, job_id)
    assert job.status == "CANCELLED"  # not overwritten with COMPLETED/FAILED


# --------------------------------------------------
# Definition sanity
# --------------------------------------------------

def test_text_to_sql_definition_matches_api_steps():
    from app.api.routes.jobs import WORKFLOW_STEPS

    assert WORKFLOW_STEPS == [
        "context_retrieval",
        "sql_generation",
        "syntax_validation",
        "security_validation",
        "query_execution",
        "result_processing",
    ]
    assert TEXT_TO_SQL_WORKFLOW.correction.max_corrections == 2


def test_definition_rejects_unknown_restart_step():
    with pytest.raises(ValueError, match="not part of workflow"):
        WorkflowDefinition(
            name="bad",
            build_context=build_context,
            steps=(StepDefinition(name="a", task=lambda c: None),),
            correction=CorrectionPolicy(
                restart_from="missing", max_corrections=1, prepare=lambda c, e: None
            ),
        )
