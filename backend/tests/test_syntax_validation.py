import asyncio

import pytest

from app.database.models import QueryJob, QueryJobStep
from app.services.llm_service import LLMResponse
from app.tasks.context_retrieval import retrieve_context
from app.tasks.sql_generation import generate_sql
from app.tasks.syntax_validation import validate_syntax
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import CorrectableTaskError, WorkflowStateError
from app.workflows.executor import StepDefinition
from app.workflows.runner import WorkflowDefinition, run_workflow
from app.workflows.text_to_sql import TEXT_TO_SQL_WORKFLOW, build_context, job_updates


@pytest.fixture
def schema(enterprise_db):
    context = TextToSQLContext(job_id="x", question="q")
    retrieve_context(context)
    return context.schema


def validate(schema, sql):
    context = TextToSQLContext(
        job_id="job-1", question="q", schema=schema, generated_sql=sql
    )
    summary = validate_syntax(context)
    return context, summary


# --------------------------------------------------
# Valid queries
# --------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM employees WHERE department = 'Engineering' AND is_active = 1",
    # case-insensitive identifiers, trailing semicolon, ordinal GROUP BY
    "select Department, avg(SALARY) from EMPLOYEES group by 1;",
    # self-join through the manager_id foreign key
    "SELECT m.first_name, COUNT(e.employee_id) AS reports FROM employees e "
    "JOIN employees m ON e.manager_id = m.employee_id "
    "GROUP BY m.employee_id ORDER BY reports DESC LIMIT 1",
    "WITH d AS (SELECT department, COUNT(*) AS c FROM employees GROUP BY department) "
    "SELECT department FROM d WHERE c > 10",
    "SELECT first_name, RANK() OVER (PARTITION BY department ORDER BY salary DESC) AS r "
    "FROM employees",
    "SELECT strftime('%Y', hire_date) AS year, COUNT(*) FROM employees "
    "WHERE julianday('now') - julianday(hire_date) < 365 GROUP BY year",
    "SELECT first_name FROM employees o WHERE salary > "
    "(SELECT AVG(salary) FROM employees i WHERE i.department = o.department)",
    "SELECT city FROM employees UNION SELECT country FROM employees",
    "SELECT CAST(salary AS INTEGER), COALESCE(manager_id, 0), IIF(is_active, 'yes', 'no'), "
    "CASE WHEN salary > 100000 THEN 'high' ELSE 'low' END FROM employees",
    "SELECT * FROM employees e WHERE EXISTS "
    "(SELECT 1 FROM employees r WHERE r.manager_id = e.employee_id)",
    "SELECT salary * 2 AS doubled FROM employees ORDER BY doubled",
    "SELECT date('now', '-1 year')",
])
def test_valid_queries_pass(schema, sql):
    context, summary = validate(schema, sql)

    assert context.normalized_sql
    assert summary["statement_type"] in {"SELECT", "UNION"}
    assert summary["normalized_sql"] == context.normalized_sql


def test_summary_lists_referenced_tables_not_ctes(schema):
    _, summary = validate(
        schema,
        "WITH d AS (SELECT department FROM employees) SELECT * FROM d",
    )
    assert summary["tables"] == ["employees"]


def test_sql_is_normalized_to_the_target_dialect(schema):
    context, _ = validate(
        schema,
        "SELECT department, STRING_AGG(first_name, ', ') FROM employees GROUP BY department;",
    )
    assert context.normalized_sql == (
        "SELECT department, GROUP_CONCAT(first_name, ', ') FROM employees GROUP BY department"
    )


# --------------------------------------------------
# Invalid queries -> correctable, with feedback for the LLM
# --------------------------------------------------

@pytest.mark.parametrize(("sql", "feedback"), [
    ("SELECT FROM WHERE",
     "Syntax error at line 1, column 17: Expected table name but got 'WHERE'"),
    ("SELECT * FROM employees WHERE department = 'Sales",
     "unterminated string literals"),
    ("SELECT emial FROM employees",
     "Column 'emial' does not exist. Available columns: employees(employee_id, first_name"),
    ("SELECT e.salry FROM employees e",
     "Column 'salry' does not exist"),
    ("SELECT first_name FROM employees e JOIN employees m ON e.manager_id = m.employee_id",
     "Column 'first_name' is ambiguous"),
    ("SELECT z.first_name FROM employees e",
     "Table alias 'z' is used but never defined"),
    ("SELECT * FROM staff",
     "Unknown table 'staff'. Only these tables exist: employees"),
    ("SELECT DATE_TRUNC('month', hire_date) FROM employees",
     "Function(s) not available in SQLite: DATE_TRUNC. For dates use strftime"),
    ("SELECT MEDIAN(salary) FROM employees",
     "Function(s) not available in SQLite: MEDIAN. SQLite has no median"),
    ("SELECT foo_bar(salary) FROM employees",
     "Function(s) not available in SQLite: FOO_BAR"),
    ("   ", "The SQL is empty"),
])
def test_invalid_queries_are_correctable(schema, sql, feedback):
    with pytest.raises(CorrectableTaskError) as err:
        validate(schema, sql)

    assert feedback in err.value.feedback
    assert err.value.message == err.value.feedback
    assert "\x1b[" not in err.value.feedback  # no terminal colour codes


# --------------------------------------------------
# Policy is left to security_validation
# --------------------------------------------------

@pytest.mark.parametrize(("sql", "types"), [
    ("DELETE FROM employees", ["DELETE"]),
    ("SELECT 1; DROP TABLE employees", ["SELECT", "DROP"]),
    ("UPDATE employees SET salary = 0", ["UPDATE"]),
    # Restricted sources are access control, not typos
    ("SELECT name FROM sqlite_master", ["SELECT"]),
    ("SELECT * FROM pragma_table_info('employees')", ["SELECT"]),
    ("SELECT * FROM other_db.employees", ["SELECT"]),
])
def test_policy_questions_are_passed_through(schema, sql, types):
    context, summary = validate(schema, sql)

    assert summary == {"statement_types": types, "deferred_to": "security_validation"}
    assert context.normalized_sql == sql


def test_requires_generated_sql(schema):
    context = TextToSQLContext(job_id="j", question="q", schema=schema)

    with pytest.raises(WorkflowStateError, match="generated_sql"):
        validate_syntax(context)


# --------------------------------------------------
# End to end: bad column -> feedback -> corrected SQL
# --------------------------------------------------

def test_validation_feedback_drives_regeneration(enterprise_db, session_factory, monkeypatch):
    replies = [
        '{"sql": "SELECT emial FROM employees", "explanation": "Emails."}',
        '{"sql": "SELECT email FROM employees", "explanation": "Emails."}',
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
    }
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
        job = QueryJob(question="List all emails", status="QUEUED", idempotency_key="k")
        db.add(job)
        db.flush()
        for order, name in enumerate(TEXT_TO_SQL_WORKFLOW.step_names, start=1):
            db.add(QueryJobStep(job_id=job.id, step_name=name, step_order=order))
        db.commit()
        job_id = job.id

    status = asyncio.run(run_workflow(workflow, job_id, session_factory=session_factory))

    assert status == "COMPLETED"
    assert len(prompts) == 2
    assert "Previous SQL:\nSELECT emial FROM employees" in prompts[1]
    assert "Column 'emial' does not exist" in prompts[1]

    with session_factory() as db:
        assert db.get(QueryJob, job_id).generated_sql == "SELECT email FROM employees"
