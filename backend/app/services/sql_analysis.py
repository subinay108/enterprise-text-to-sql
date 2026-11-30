"""
SQL analysis with SQLGlot: parsing, schema reference checks and dialect
compatibility checks.

Every check raises an SqlAnalysisError whose message is written for the
LLM: it says what is wrong and what to use instead, because it is fed
back into the next SQL generation attempt.

This module has no workflow knowledge; tasks decide what an error means.
"""

import logging
import re
import sqlite3
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, SqlglotError, TokenError
from sqlglot.optimizer.qualify import qualify

from app.workflows.context import SchemaContext, TableInfo

logger = logging.getLogger(__name__)


class SqlAnalysisError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class SqlSyntaxError(SqlAnalysisError):
    pass


class SchemaReferenceError(SqlAnalysisError):
    pass


class DialectError(SqlAnalysisError):
    pass


# --------------------------------------------------
# Parsing
# --------------------------------------------------

_TOKEN_REPR = re.compile(r"<Token token_type: [^,]+, text: (.*?), line: .*?>")


def parse_statements(sql: str, dialect: str) -> list[exp.Expression]:
    """Parse `sql` into one AST per statement."""
    try:
        statements = sqlglot.parse(sql, read=dialect)

    except ParseError as exc:
        raise SqlSyntaxError(_describe_parse_error(exc)) from exc

    except TokenError as exc:
        raise SqlSyntaxError(
            "The SQL could not be tokenized. Check for unterminated string "
            "literals or unbalanced quotes."
        ) from exc

    except SqlglotError as exc:
        raise SqlSyntaxError(f"The SQL could not be parsed: {exc}") from exc

    statements = [s for s in statements if s is not None]

    if not statements:
        raise SqlSyntaxError("The SQL is empty.")

    return statements


def _describe_parse_error(exc: ParseError) -> str:
    if not exc.errors:
        return f"Syntax error: {exc}"

    error = exc.errors[0]
    # sqlglot embeds raw token reprs: "...but got <Token ... text: WHERE ...>"
    description = _TOKEN_REPR.sub(r"'\1'", error.get("description") or "invalid syntax")

    return (
        f"Syntax error at line {error.get('line')}, column {error.get('col')}: "
        f"{description}."
    )


def is_read_query(statement: exp.Expression) -> bool:
    """SELECT, UNION/INTERSECT/EXCEPT, optionally with CTEs."""
    return isinstance(statement, exp.Query)


def references_restricted_source(tree: exp.Expression) -> bool:
    """System tables, other databases or table-valued functions.

    These are access-control questions, not typos, so they are left for
    the security policy to reject instead of being "corrected".
    """
    return any(
        not table.name
        or table.name.lower().startswith("sqlite_")
        or table.catalog
        or (table.db and table.db.lower() != "main")
        for table in tree.find_all(exp.Table)
    )


# --------------------------------------------------
# Schema references
# --------------------------------------------------

def referenced_tables(tree: exp.Expression, schema: SchemaContext) -> list[str]:
    """Schema tables the query reads from (CTE names excluded)."""
    known = {name.lower(): name for name in schema.table_names()}
    found = {
        known[table.name.lower()]
        for table in tree.find_all(exp.Table)
        if table.name and table.name.lower() in known
    }
    return sorted(found)


def check_tables(tree: exp.Expression, schema: SchemaContext) -> None:
    known = {name.lower() for name in schema.table_names()}
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    unknown: list[str] = []

    for table in tree.find_all(exp.Table):
        name = table.name.lower()

        if not name:
            # Table-valued function, e.g. FROM pragma_table_info('x')
            unknown.append(table.sql())
        elif table.db and table.db.lower() != "main":
            unknown.append(f"{table.db}.{table.name}")
        elif name not in known and name not in cte_names:
            unknown.append(table.name)

    if unknown:
        names = ", ".join(f"'{n}'" for n in dict.fromkeys(unknown))
        available = ", ".join(sorted(schema.table_names()))
        raise SchemaReferenceError(
            f"Unknown table {names}. Only these tables exist: {available}."
        )

    _check_qualifiers(tree)


def _check_qualifiers(tree: exp.Expression) -> None:
    """Every `x.column` must use a table, alias, CTE or subquery name that
    the query defines. qualify() reports these as unresolvable columns,
    which sends the LLM looking in the wrong place."""
    defined: set[str] = set()

    for table in tree.find_all(exp.Table):
        defined.update({table.name.lower(), table.alias_or_name.lower()})
    for node in tree.find_all(exp.CTE, exp.Subquery):
        if node.alias:
            defined.add(node.alias.lower())

    undefined = sorted({
        column.table
        for column in tree.find_all(exp.Column)
        if column.table and column.table.lower() not in defined
    })

    if undefined:
        names = ", ".join(f"'{n}'" for n in undefined)
        raise SchemaReferenceError(
            f"Table alias {names} is used but never defined. Define it in "
            f"the FROM/JOIN clause or use one of the existing aliases."
        )


_UNRESOLVED_COLUMN = re.compile(r"Column '(.+?)' could not be resolved")
_UNKNOWN_COLUMN = re.compile(r"Unknown column: (\S+)")


def check_columns(
    tree: exp.Expression,
    schema: SchemaContext,
    dialect: str,
) -> None:
    """Resolve every column reference against the schema.

    Uses sqlglot's qualify(), which understands aliases, joins, CTEs and
    subqueries. Call check_tables first: qualify ignores unknown tables.
    """
    mapping = {
        table.name: {
            column.name: _sqlglot_type(column.data_type, dialect)
            for column in table.columns
        }
        for table in schema.tables
    }

    try:
        qualify(
            tree.copy(),
            schema=mapping,
            dialect=dialect,
            validate_qualify_columns=True,
        )

    except OptimizeError as exc:
        raise SchemaReferenceError(_column_feedback(str(exc), tree, schema)) from exc

    except SqlglotError:
        # An analysis limitation, not proof the SQL is wrong. Don't block
        # the query; execution will surface any real error.
        logger.warning("Column check skipped: qualify failed", exc_info=True)


def _sqlglot_type(data_type: str, dialect: str) -> str:
    try:
        exp.DataType.build(data_type, dialect=dialect)
        return data_type
    except SqlglotError:
        return "UNKNOWN"


def _column_feedback(error: str, tree: exp.Expression, schema: SchemaContext) -> str:
    match = _UNRESOLVED_COLUMN.search(error) or _UNKNOWN_COLUMN.search(error)

    if not match:
        return f"Column reference error: {error}"

    column = match.group(1).strip("\"'`")
    tables = [
        schema.get_table(name) for name in referenced_tables(tree, schema)
    ] or list(schema.tables)

    owners = [t.name for t in tables if column.lower() in _lower_columns(t)]

    if owners:
        return (
            f"Column '{column}' is ambiguous or used outside its table's "
            f"scope. Prefix it with the alias of the table it belongs to "
            f"({', '.join(owners)})."
        )

    available = "; ".join(
        f"{t.name}({', '.join(c.name for c in t.columns)})" for t in tables
    )
    return f"Column '{column}' does not exist. Available columns: {available}."


def _lower_columns(table: TableInfo) -> set[str]:
    return {name.lower() for name in table.column_names()}


# --------------------------------------------------
# Dialect compatibility
# --------------------------------------------------

# Parsed as functions by sqlglot but are SQL syntax, not callable functions
_SYNTAX_FUNCTIONS = {"CAST", "EXISTS"}
_FUNCTION_NAME = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(")

_SQLITE_HINTS = {
    frozenset({"DATE_TRUNC", "EXTRACT", "DATE_PART", "YEAR", "MONTH", "DAY",
               "NOW", "TO_CHAR", "DATEDIFF", "DATE_ADD", "DATE_SUB"}):
        "For dates use strftime('%Y', col), strftime('%Y-%m', col), "
        "date(col, '+1 month'), julianday(a) - julianday(b) or date('now').",
    frozenset({"MEDIAN", "PERCENTILE_CONT", "PERCENTILE_DISC"}):
        "SQLite has no median/percentile functions; use window functions "
        "(ROW_NUMBER, COUNT OVER) or ORDER BY with LIMIT/OFFSET.",
}


@lru_cache
def sqlite_functions() -> frozenset[str] | None:
    """Names of functions built into the linked SQLite library."""
    try:
        with sqlite3.connect(":memory:") as conn:
            rows = conn.execute("SELECT name FROM pragma_function_list").fetchall()
        return frozenset(name.upper() for (name,) in rows)
    except sqlite3.Error:
        logger.warning("pragma_function_list unavailable; skipping function checks")
        return None


def check_functions(tree: exp.Expression, dialect: str) -> None:
    """Reject functions the target database doesn't have.

    Names are taken from the dialect-specific rendering of each function,
    so functions sqlglot can translate (STRING_AGG -> GROUP_CONCAT) pass.
    """
    if dialect != "sqlite":
        return

    available = sqlite_functions()
    if available is None:
        return

    # Report the name the LLM wrote (MEDIAN), not sqlglot's rendering of
    # it (PERCENTILE_CONT), or the feedback won't match its query.
    missing = sorted({
        _written_name(func)
        for func in tree.find_all(exp.Func)
        if (name := _function_name(func, dialect))
        and name not in available
        and name not in _SYNTAX_FUNCTIONS
    })

    if not missing:
        return

    names = ", ".join(missing)
    hints = [hint for group, hint in _SQLITE_HINTS.items() if group & set(missing)]

    raise DialectError(
        f"Function(s) not available in SQLite: {names}. " + " ".join(hints)
    )


def _written_name(func: exp.Func) -> str:
    if isinstance(func, exp.Anonymous):
        return func.name.upper()
    return func.sql_name().upper()


def _function_name(func: exp.Func, dialect: str) -> str | None:
    if isinstance(func, exp.Anonymous):
        return func.name.upper()

    match = _FUNCTION_NAME.match(func.sql(dialect=dialect))
    return match.group(1).upper() if match else None


def to_dialect_sql(tree: exp.Expression, dialect: str) -> str:
    return tree.sql(dialect=dialect)
