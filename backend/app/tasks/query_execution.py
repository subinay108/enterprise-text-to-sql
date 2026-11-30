"""
Task 5: query_execution

Input:  context.validated_sql (never generated_sql/normalized_sql)
        context.row_limit, context.limit_enforced
Output: context.query_result (a QueryResultRef; rows go to the result store)

Error handling:
  * Errors caused by the query itself (no such column, misuse of
    aggregate, ...) -> CorrectableTaskError: the LLM gets the database's
    message and regenerates.
  * Transient database problems (locked, I/O) -> RetryableTaskError.
  * Timeout, missing database, a write attempt -> FatalTaskError.
"""

import logging
import sqlite3

from app.core.config import get_settings
from app.services.database_service import (
    EnterpriseDatabaseNotFound,
    QueryTimeout,
    get_enterprise_engine,
    run_readonly_query,
)
from app.services.result_store import get_result_store
from app.workflows.context import QueryResultRef, TextToSQLContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    FatalTaskError,
    RetryableTaskError,
)

logger = logging.getLogger(__name__)

_TRANSIENT_ERRORS = (
    "database is locked",
    "database table is locked",
    "unable to open database file",
    "disk i/o error",
)

_WRITE_ERRORS = (
    "readonly database",
    "attempt to write",
)


def execute_query(context: TextToSQLContext) -> dict:
    context.require("validated_sql")
    settings = get_settings()

    try:
        engine = get_enterprise_engine(settings.enterprise_db_path)
        execution = run_readonly_query(
            engine,
            context.validated_sql,
            timeout_seconds=settings.query_timeout_seconds,
            max_rows=settings.max_result_rows,
        )

    except EnterpriseDatabaseNotFound as exc:
        raise FatalTaskError(
            "The enterprise database is not available",
            details={"path": str(exc.path)},
        ) from exc

    except QueryTimeout as exc:
        raise FatalTaskError(
            f"The query took longer than {exc.timeout_seconds:g} seconds "
            f"and was stopped",
        ) from exc

    except sqlite3.Error as exc:
        raise _classify_database_error(exc, context) from exc

    result_id = context.job_id
    get_result_store(settings.result_store_dir).save(
        result_id, execution.columns, execution.rows
    )

    row_count = len(execution.rows)

    # Truncated if the driver had to drop rows, or the policy-imposed
    # LIMIT was reached (there may have been more).
    truncated = execution.truncated or (
        context.limit_enforced
        and context.row_limit is not None
        and row_count >= context.row_limit
    )

    context.query_result = QueryResultRef(
        result_id=result_id,
        row_count=row_count,
        columns=execution.columns,
        execution_ms=execution.execution_ms,
        truncated=truncated,
    )

    return {
        "row_count": row_count,
        "columns": list(execution.columns),
        "execution_ms": execution.execution_ms,
        "truncated": truncated,
    }


def _classify_database_error(
    exc: sqlite3.Error,
    context: TextToSQLContext,
) -> Exception:
    message = str(exc)
    lowered = message.lower()

    if any(text in lowered for text in _WRITE_ERRORS):
        # The read-only connection caught something security validation
        # missed. That's a bug in the policy: make it loud.
        logger.error(
            "Write attempt blocked by read-only connection in job %s: %r",
            context.job_id, context.validated_sql,
        )
        return FatalTaskError(
            "The query attempted to modify data and was blocked",
            details={"error": message},
        )

    if any(text in lowered for text in _TRANSIENT_ERRORS):
        return RetryableTaskError(
            "The database is temporarily unavailable",
            details={"error": message},
        )

    if isinstance(exc, sqlite3.OperationalError):
        # SQLite reports query mistakes as OperationalError: no such
        # column/table/function, misuse of aggregate, wrong argument
        # count, ... The LLM can fix these.
        feedback = f"The database rejected the query: {message}"
        return CorrectableTaskError(feedback, feedback=feedback)

    # IntegrityError, ProgrammingError, ...: not something to regenerate
    return FatalTaskError(
        "The query could not be executed",
        details={"error": f"{type(exc).__name__}: {message}"},
    )
