"""
Task 4: security_validation

Input:  context.normalized_sql, context.schema, context.dialect
Output: context.validated_sql (the only SQL query_execution may run)

Every violation is a FatalTaskError: the workflow stops immediately and
the SQL is never regenerated. A violation means either a prompt-injection
attempt or a model ignoring its instructions; neither should be "fixed"
by asking again.
"""

import logging

from app.core.config import get_settings
from app.services.sql_security import (
    SecurityPolicy,
    SecurityViolation,
    enforce_policy,
)
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import FatalTaskError

logger = logging.getLogger(__name__)


def build_policy(context: TextToSQLContext) -> SecurityPolicy:
    settings = get_settings()

    # The schema is already filtered by the allowlist, but re-apply it:
    # this step must not trust that upstream did its job.
    allowed = frozenset(context.schema.table_names())
    if settings.allowed_tables is not None:
        allowed &= settings.allowed_tables

    return SecurityPolicy(
        allowed_tables=allowed,
        max_result_rows=settings.max_result_rows,
        max_table_references=settings.max_table_references,
    )


def validate_security(context: TextToSQLContext) -> dict:
    context.require("normalized_sql", "schema")

    try:
        query = enforce_policy(
            context.normalized_sql, context.dialect, build_policy(context)
        )

    except SecurityViolation as exc:
        # Audit trail: every rejection is logged with the offending SQL
        logger.warning(
            "Security violation in job %s [%s]: %s | sql=%r",
            context.job_id, exc.rule, exc.message, context.normalized_sql,
        )
        raise FatalTaskError(
            exc.message,
            details={"rule": exc.rule, "sql": context.normalized_sql},
        ) from exc

    context.validated_sql = query.sql
    context.row_limit = query.row_limit
    context.limit_enforced = query.limit_enforced

    return {
        "tables": list(query.tables),
        "row_limit": query.row_limit,
        "limit_enforced": query.limit_enforced,
        "validated_sql": query.sql,
    }
