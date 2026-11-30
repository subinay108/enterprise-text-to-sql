"""
Task 6: result_processing

Input:  context.query_result (reference into the result store)
Output: context.final_result (small summary; rows stay in the store)

Loads the stored rows once, derives column metadata (unique keys and
types), and stages it next to the rows so the results API can page and
export without recomputing anything.
"""

import json

from app.core.config import get_settings
from app.services.result_service import describe_columns
from app.services.result_store import ResultNotFound, get_result_store
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import FatalTaskError


def process_results(context: TextToSQLContext) -> dict:
    context.require("query_result")
    ref = context.query_result
    store = get_result_store(get_settings().result_store_dir)

    try:
        stored = store.load(ref.result_id)
    except ResultNotFound as exc:
        raise FatalTaskError("The query results are no longer available") from exc
    except (json.JSONDecodeError, KeyError) as exc:
        raise FatalTaskError(
            "The stored query results are corrupted",
            details={"error": f"{type(exc).__name__}: {exc}"},
        ) from exc

    if len(stored.rows) != ref.row_count or stored.columns != ref.columns:
        # Another execution overwrote the file, or the store is broken
        raise FatalTaskError(
            "The stored query results don't match the executed query",
            details={"expected_rows": ref.row_count, "stored_rows": len(stored.rows)},
        )

    columns = describe_columns(stored.columns, stored.rows)

    final_result = {
        "result_id": ref.result_id,
        "row_count": ref.row_count,
        "truncated": ref.truncated,
        "row_limit": context.row_limit,
        "execution_ms": ref.execution_ms,
        "columns": [column.to_dict() for column in columns],
        "sql": context.validated_sql,
        "explanation": context.sql_explanation,
    }

    # Stage the metadata next to the rows for the results API
    store.save(ref.result_id, stored.columns, stored.rows, metadata=final_result)

    context.final_result = final_result

    return {
        "row_count": ref.row_count,
        "truncated": ref.truncated,
        "columns": final_result["columns"],
    }
