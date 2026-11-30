"""
Task 1: context_retrieval

Input:  context.job_id
Output: context.schema  (tables, columns, types, PKs, FKs, row counts)
        context.dialect (SQL dialect the LLM must generate)
"""

import logging

from sqlalchemy.exc import DBAPIError

from app.core.config import get_settings
from app.services.database_service import (
    EnterpriseDatabaseNotFound,
    get_enterprise_engine,
)
from app.services.schema_service import inspect_schema
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import FatalTaskError, RetryableTaskError

logger = logging.getLogger(__name__)


def retrieve_context(context: TextToSQLContext) -> dict:
    settings = get_settings()

    try:
        engine = get_enterprise_engine(settings.enterprise_db_path)
        schema = inspect_schema(engine, settings.allowed_tables)

    except EnterpriseDatabaseNotFound as exc:
        # A configuration problem: retrying won't make the file appear
        raise FatalTaskError(
            "The enterprise database is not available",
            details={"path": str(exc.path)},
        ) from exc

    except DBAPIError as exc:
        # Locked database, dropped connection, ... usually transient
        raise RetryableTaskError(
            "Could not read the database schema",
            details={"error": str(exc.orig)},
        ) from exc

    if not schema.tables:
        raise FatalTaskError("No queryable tables are available")

    context.schema = schema
    context.dialect = schema.dialect

    return {
        "tables": sorted(schema.table_names()),
        "column_count": sum(len(t.columns) for t in schema.tables),
    }
