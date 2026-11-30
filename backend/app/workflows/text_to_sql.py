"""
The Text-to-SQL workflow: step order, per-step policies and the SQL
correction loop. This is the only place that ties tasks to the engine.
"""

from typing import Any

from app.database.models import QueryJob
from app.tasks import (
    execute_query,
    generate_sql,
    process_results,
    retrieve_context,
    validate_security,
    validate_syntax,
)
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import CorrectableTaskError
from app.workflows.executor import RetryPolicy, StepDefinition
from app.workflows.runner import CorrectionPolicy, WorkflowDefinition

# Max SQL regenerations after a validation/execution error.
# 2 corrections = 3 total generation attempts.
MAX_SQL_CORRECTIONS = 2


def build_context(job: QueryJob) -> TextToSQLContext:
    return TextToSQLContext(job_id=job.id, question=job.question)


def prepare_sql_correction(
    context: TextToSQLContext,
    error: CorrectableTaskError,
) -> None:
    """Record why the last SQL was rejected and clear stale outputs."""
    if context.generated_sql:
        feedback = f"Previous SQL:\n{context.generated_sql}\nProblem: {error.feedback}"
    else:
        # sql_generation itself failed (e.g. unparseable response)
        feedback = f"Problem: {error.feedback}"

    context.correction_feedback.append(feedback)

    context.generated_sql = None
    context.sql_explanation = None
    context.normalized_sql = None
    context.validated_sql = None
    context.row_limit = None
    context.limit_enforced = False
    context.query_result = None


def job_updates(context: TextToSQLContext) -> dict[str, Any]:
    sql = context.validated_sql or context.generated_sql
    return {"generated_sql": sql} if sql else {}


TEXT_TO_SQL_WORKFLOW = WorkflowDefinition[TextToSQLContext](
    name="text_to_sql",
    build_context=build_context,
    job_updates=job_updates,
    correction=CorrectionPolicy(
        restart_from="sql_generation",
        max_corrections=MAX_SQL_CORRECTIONS,
        prepare=prepare_sql_correction,
        message="Regenerating SQL using error feedback",
    ),
    steps=(
        StepDefinition(
            name="context_retrieval",
            task=retrieve_context,
            description="Retrieving database schema",
            # DB connection hiccups
            retry=RetryPolicy(max_attempts=3, backoff_base_seconds=0.5),
            timeout_seconds=30,
        ),
        StepDefinition(
            name="sql_generation",
            task=generate_sql,
            description="Generating SQL using LLM",
            # LLM rate limits / 5xx
            retry=RetryPolicy(max_attempts=3, backoff_base_seconds=2),
            timeout_seconds=60,
        ),
        StepDefinition(
            name="syntax_validation",
            task=validate_syntax,
            description="Validating SQL syntax",
            timeout_seconds=10,
        ),
        StepDefinition(
            name="security_validation",
            task=validate_security,
            description="Checking SQL against security policies",
            timeout_seconds=10,
        ),
        StepDefinition(
            name="query_execution",
            task=execute_query,
            description="Executing query",
            # Retry connection failures, but not timeouts: a slow query
            # will most likely be slow again.
            retry=RetryPolicy(max_attempts=2, backoff_base_seconds=1),
            timeout_seconds=30,
        ),
        StepDefinition(
            name="result_processing",
            task=process_results,
            description="Processing results",
            retry=RetryPolicy(max_attempts=2, backoff_base_seconds=0.5),
            timeout_seconds=30,
        ),
    ),
)
