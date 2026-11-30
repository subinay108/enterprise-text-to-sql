"""
Task 3: syntax_validation

Input:  context.generated_sql, context.schema, context.dialect
Output: context.normalized_sql

Checks, in order (each failure is a CorrectableTaskError whose feedback
goes back to the LLM):
  1. The SQL parses in the target dialect.
  2. Every table exists in the (visible) schema.
  3. Every column resolves to a real column (aliases, joins, CTEs).
  4. Every function exists in the target database.

Policy is *not* decided here. If the SQL isn't a single read query
(DELETE, multiple statements, ...) or reaches for restricted sources
(system tables, other databases, table-valued functions), it is passed
through unchanged so security_validation can reject it as a fatal
violation, instead of the correction loop quietly asking the LLM for
something else.
"""

from app.services.sql_analysis import (
    DialectError,
    SchemaReferenceError,
    SqlSyntaxError,
    check_columns,
    check_functions,
    check_tables,
    is_read_query,
    parse_statements,
    references_restricted_source,
    referenced_tables,
    to_dialect_sql,
)
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import CorrectableTaskError


def validate_syntax(context: TextToSQLContext) -> dict:
    context.require("generated_sql", "schema")

    try:
        statements = parse_statements(context.generated_sql, context.dialect)
    except SqlSyntaxError as exc:
        raise CorrectableTaskError(exc.message, feedback=exc.message) from exc

    if (
        len(statements) != 1
        or not is_read_query(statements[0])
        or references_restricted_source(statements[0])
    ):
        context.normalized_sql = context.generated_sql
        return {
            "statement_types": [s.key.upper() for s in statements],
            "deferred_to": "security_validation",
        }

    tree = statements[0]

    try:
        check_tables(tree, context.schema)
        check_columns(tree, context.schema, context.dialect)
        check_functions(tree, context.dialect)
    except (SchemaReferenceError, DialectError) as exc:
        raise CorrectableTaskError(exc.message, feedback=exc.message) from exc

    context.normalized_sql = to_dialect_sql(tree, context.dialect)

    return {
        "statement_type": tree.key.upper(),
        "tables": referenced_tables(tree, context.schema),
        "normalized_sql": context.normalized_sql,
    }
