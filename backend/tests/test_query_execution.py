import asyncio
import sqlite3
from dataclasses import replace

import pytest

from app.core.config import Settings
from app.database.models import QueryJob, QueryJobStep
from app.services.database_service import (
    QueryTimeout,
    get_enterprise_engine,
    run_readonly_query,
)
from app.services.llm_service import LLMResponse
from app.services.result_store import FileResultStore, ResultNotFound
from app.tasks.context_retrieval import retrieve_context
from app.tasks.query_execution import execute_query
from app.tasks.security_validation import validate_security
from app.tasks.sql_generation import generate_sql
from app.tasks.syntax_validation import validate_syntax
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    RetryableTaskError,
    WorkflowStateError,
)
from app.workflows.executor import StepDefinition
from app.workflows.runner import WorkflowDefinition, run_workflow
from app.workflows.text_to_sql import TEXT_TO_SQL_WORKFLOW, build_context, job_updates

INFINITE_CTE = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
    "SELECT COUNT(*) FROM c"
)


@pytest.fixture
def engine(enterprise_db):
    return get_enterprise_engine(enterprise_db)


@pytest.fixture
def settings(enterprise_db, tmp_path, monkeypatch):
    """Settings the task sees; tests can tweak them via `use`."""
    current = Settings(
        enterprise_db_path=enterprise_db,
        allowed_tables=None,
        result_store_dir=tmp_path / "results",
    )

    def use(**overrides):
        nonlocal current
        current = replace(current, **overrides)

    monkeypatch.setattr("app.tasks.query_execution.get_settings", lambda: current)
    use.get = lambda: current
    return use


def make_context(sql, row_limit=None, limit_enforced=False):
    return TextToSQLContext(
        job_id="job-1",
        question="q",
        validated_sql=sql,
        row_limit=row_limit,
        limit_enforced=limit_enforced,
    )


# --------------------------------------------------
# run_readonly_query
# --------------------------------------------------

def test_query_returns_columns_and_rows(engine):
    result = run_readonly_query(
        engine,
        "SELECT department, COUNT(*) AS n FROM employees GROUP BY department ORDER BY n DESC",
        timeout_seconds=5,
        max_rows=100,
    )

    assert result.columns == ("department", "n")
    assert len(result.rows) == 7
    assert result.rows[0] == ("Engineering", 103)
    assert result.truncated is False
    assert result.execution_ms >= 0


def test_rows_beyond_max_are_dropped_and_flagged(engine):
    result = run_readonly_query(
        engine, "SELECT * FROM employees", timeout_seconds=5, max_rows=10
    )

    assert len(result.rows) == 10
    assert result.truncated is True


@pytest.mark.parametrize("sql", [
    INFINITE_CTE,
    "SELECT COUNT(*) FROM employees a, employees b, employees c, employees d",
])
def test_runaway_queries_are_interrupted_by_sqlite(engine, sql):
    with pytest.raises(QueryTimeout):
        run_readonly_query(engine, sql, timeout_seconds=0.3, max_rows=10)


def test_connection_is_usable_after_timeout(engine):
    with pytest.raises(QueryTimeout):
        run_readonly_query(engine, INFINITE_CTE, timeout_seconds=0.2, max_rows=10)

    # The pooled connection must not keep the expired progress handler
    for _ in range(3):
        result = run_readonly_query(
            engine, "SELECT COUNT(*) FROM employees", timeout_seconds=5, max_rows=10
        )
        assert result.rows == [(300,)]


def test_writes_are_refused_by_the_connection(engine):
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        run_readonly_query(
            engine, "DELETE FROM employees", timeout_seconds=5, max_rows=10
        )


# --------------------------------------------------
# Result store
# --------------------------------------------------

def test_result_store_round_trip(tmp_path):
    store = FileResultStore(tmp_path)
    store.save("job-1", ("id", "name", "blob", "score"), [(1, "Zoë", b"\x00\x01", 1.5)])

    stored = store.load("job-1")

    assert stored.columns == ("id", "name", "blob", "score")
    assert stored.rows == [[1, "Zoë", {"$base64": "AAE="}, 1.5]]
    assert not list(tmp_path.glob("*.tmp"))


def test_result_store_overwrites_and_deletes(tmp_path):
    store = FileResultStore(tmp_path)
    store.save("job-1", ("a",), [(1,)])
    store.save("job-1", ("a",), [(2,)])

    assert store.load("job-1").rows == [[2]]

    store.delete("job-1")
    with pytest.raises(ResultNotFound):
        store.load("job-1")


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "..", "", "x" * 101])
def test_result_store_rejects_unsafe_ids(tmp_path, bad_id):
    with pytest.raises(ValueError):
        FileResultStore(tmp_path).save(bad_id, ("a",), [])


# --------------------------------------------------
# Task: success
# --------------------------------------------------

def test_execute_query_stores_rows_and_sets_reference(settings):
    context = make_context(
        "SELECT first_name, salary FROM employees ORDER BY salary DESC LIMIT 3",
        row_limit=3,
    )

    summary = execute_query(context)

    ref = context.query_result
    assert ref.result_id == "job-1"
    assert ref.row_count == 3
    assert ref.columns == ("first_name", "salary")
    assert ref.truncated is False
    assert summary == {
        "row_count": 3,
        "columns": ["first_name", "salary"],
        "execution_ms": ref.execution_ms,
        "truncated": False,
    }

    stored = FileResultStore(settings.get().result_store_dir).load("job-1")
    assert len(stored.rows) == 3
    assert stored.rows[0][1] >= stored.rows[1][1]  # ordered by salary


def test_hitting_a_policy_imposed_limit_is_reported_as_truncated(settings):
    context = make_context(
        "SELECT * FROM employees LIMIT 100", row_limit=100, limit_enforced=True
    )
    execute_query(context)
    assert context.query_result.truncated is True


def test_user_requested_limit_is_not_truncation(settings):
    context = make_context(
        "SELECT * FROM employees LIMIT 100", row_limit=100, limit_enforced=False
    )
    execute_query(context)
    assert context.query_result.truncated is False


def test_requires_validated_sql(settings):
    context = TextToSQLContext(job_id="j", question="q", generated_sql="SELECT 1")

    with pytest.raises(WorkflowStateError, match="validated_sql"):
        execute_query(context)


# --------------------------------------------------
# Task: error classification
# --------------------------------------------------

@pytest.mark.parametrize(("sql", "feedback"), [
    ("SELECT emial FROM employees", "no such column: emial"),
    ("SELECT * FROM staff", "no such table: staff"),
    ("SELECT nope(salary) FROM employees", "no such function: nope"),
    ("SELECT department FROM employees WHERE COUNT(*) > 1", "misuse of aggregate"),
])
def test_query_mistakes_are_correctable(settings, sql, feedback):
    with pytest.raises(CorrectableTaskError) as err:
        execute_query(make_context(sql))

    assert err.value.feedback.startswith("The database rejected the query: ")
    assert feedback in err.value.feedback


def test_timeout_is_fatal(settings):
    settings(query_timeout_seconds=0.2)

    with pytest.raises(FatalTaskError, match="longer than 0.2 seconds"):
        execute_query(make_context(INFINITE_CTE))


def test_write_attempt_is_fatal_and_logged(settings, caplog):
    with pytest.raises(FatalTaskError, match="attempted to modify data"):
        execute_query(make_context("DELETE FROM employees"))

    assert "Write attempt blocked by read-only connection" in caplog.text


def test_missing_database_is_fatal(settings, tmp_path):
    settings(enterprise_db_path=tmp_path / "missing.db")

    with pytest.raises(FatalTaskError, match="not available"):
        execute_query(make_context("SELECT 1"))


def test_locked_database_is_retryable(settings, monkeypatch):
    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("app.tasks.query_execution.run_readonly_query", locked)

    with pytest.raises(RetryableTaskError):
        execute_query(make_context("SELECT 1"))


# --------------------------------------------------
# End to end: runtime error -> feedback -> corrected SQL -> results
# --------------------------------------------------

def test_execution_error_drives_regeneration(enterprise_db, session_factory, monkeypatch):
    # Passes syntax validation (sqlglot doesn't know COUNT(*) can't be in
    # WHERE), but SQLite rejects it at execution time.
    replies = [
        '{"sql": "SELECT department FROM employees WHERE COUNT(*) > 50 '
        'GROUP BY department", "explanation": "x"}',
        '{"sql": "SELECT department FROM employees GROUP BY department '
        'HAVING COUNT(*) > 50", "explanation": "x"}',
    ]
    prompts = []

    class FakeLLM:
        def complete(self, messages, **kwargs):
            prompts.append(messages[1]["content"])
            return LLMResponse(content=replies.pop(0), model="fake")

    monkeypatch.setattr("app.tasks.sql_generation.get_llm_service", FakeLLM)

    real = {
        "context_retrieval": retrieve_context,
        "sql_generation": generate_sql,
        "syntax_validation": validate_syntax,
        "security_validation": validate_security,
        "query_execution": execute_query,
    }
    captured = {}
    workflow = WorkflowDefinition(
        name="test",
        build_context=build_context,
        job_updates=job_updates,
        correction=TEXT_TO_SQL_WORKFLOW.correction,
        steps=tuple(
            StepDefinition(
                name=name,
                task=real.get(name, lambda ctx: captured.update(ref=ctx.query_result)),
            )
            for name in TEXT_TO_SQL_WORKFLOW.step_names
        ),
    )

    with session_factory() as db:
        job = QueryJob(question="Departments with >50 people", status="QUEUED",
                       idempotency_key="k")
        db.add(job)
        db.flush()
        for order, name in enumerate(TEXT_TO_SQL_WORKFLOW.step_names, start=1):
            db.add(QueryJobStep(job_id=job.id, step_name=name, step_order=order))
        db.commit()
        job_id = job.id

    status = asyncio.run(run_workflow(workflow, job_id, session_factory=session_factory))

    assert status == "COMPLETED"
    assert len(prompts) == 2
    assert "misuse of aggregate" in prompts[1]

    ref = captured["ref"]
    assert ref.result_id == job_id
    assert ref.columns == ("department",)
    assert ref.row_count == 2  # Engineering (103), Sales (61)
