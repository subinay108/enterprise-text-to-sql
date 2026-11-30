"""
SQL security policy enforcement.

Fail closed: anything that cannot be positively verified as a safe,
read-only query over allowed tables is rejected. The whole AST is walked,
not just the top-level statement, because dangerous operations can hide
inside a SELECT (`SELECT ... INTO`, data-modifying CTEs).

Layers of defence, in order:
  1. Single statement, and that statement is a read query.
  2. No write/DDL/session/transaction node anywhere in the tree.
  3. Only allowed tables; no system tables, other databases or
     table-valued functions.
  4. No dangerous functions (file access, extensions, huge blobs).
  5. Bounded cost: at most N table references, at most M result rows.

The enterprise database connection is also opened read-only, so a gap
here still can't modify data. Execution timeouts bound runaway queries
(e.g. recursive CTEs, which stay allowed for hierarchy questions).
"""

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


@dataclass(frozen=True)
class SecurityPolicy:
    allowed_tables: frozenset[str]
    max_result_rows: int = 1000
    max_table_references: int = 10


@dataclass(frozen=True)
class SecureQuery:
    sql: str
    tables: tuple[str, ...]
    row_limit: int
    # True if the policy added or lowered the LIMIT
    limit_enforced: bool


class SecurityViolation(Exception):
    """`message` is safe to show users; `rule` identifies the policy."""

    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule
        self.message = message


# Node types that must not appear anywhere in a query. Looked up by name
# so the list keeps working across sqlglot versions that add/rename nodes.
_FORBIDDEN_NODE_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter",
    "TruncateTable", "Command", "Into", "Pragma", "Attach", "Detach",
    "Transaction", "Commit", "Rollback", "Set", "Use", "Lock", "Copy",
    "Grant", "Revoke", "Analyze", "Kill",
)
_FORBIDDEN_NODES = tuple(
    node for name in _FORBIDDEN_NODE_NAMES if (node := getattr(exp, name, None))
)

_FORBIDDEN_FUNCTIONS = {
    "LOAD_EXTENSION",  # native code execution
    "READFILE", "WRITEFILE", "EDIT",  # filesystem access (sqlite3 CLI)
    "FTS3_TOKENIZER",  # historically exploitable
    "ZEROBLOB", "RANDOMBLOB",  # memory exhaustion with large arguments
}
_FORBIDDEN_FUNCTION_PREFIXES = ("SQLITE_",)  # engine/build introspection

_SYSTEM_TABLE_PREFIXES = ("sqlite_",)
_DEFAULT_SCHEMAS = {"main"}


def enforce_policy(sql: str, dialect: str, policy: SecurityPolicy) -> SecureQuery:
    tree = _parse_single_query(sql, dialect)

    _reject_forbidden_nodes(tree)
    tables = _check_tables(tree, policy)
    _reject_forbidden_functions(tree, dialect)

    tree, row_limit, enforced = _enforce_row_limit(tree, policy.max_result_rows)

    return SecureQuery(
        # Comments dropped: nothing hidden travels to the database
        sql=tree.sql(dialect=dialect, comments=False),
        tables=tables,
        row_limit=row_limit,
        limit_enforced=enforced,
    )


# --------------------------------------------------
# 1. Statement shape
# --------------------------------------------------

def _parse_single_query(sql: str, dialect: str) -> exp.Query:
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except SqlglotError as exc:
        raise SecurityViolation(
            "unparseable", "The query could not be verified as safe"
        ) from exc

    if len(statements) != 1:
        raise SecurityViolation(
            "multiple_statements", "Only a single SQL statement is allowed"
        )

    statement = statements[0]

    if not isinstance(statement, exp.Query):
        kind = statement.key.upper()
        raise SecurityViolation(
            "not_read_only",
            f"Only read-only SELECT queries are allowed (got {kind})",
        )

    return statement


# --------------------------------------------------
# 2. Write / DDL / session operations anywhere in the tree
# --------------------------------------------------

def _reject_forbidden_nodes(tree: exp.Expression) -> None:
    node = tree.find(*_FORBIDDEN_NODES)

    if node is not None:
        kind = "SELECT INTO" if isinstance(node, exp.Into) else node.key.upper()
        raise SecurityViolation(
            "not_read_only",
            f"The query contains a forbidden operation ({kind})",
        )


# --------------------------------------------------
# 3. Table access
# --------------------------------------------------

def _check_tables(tree: exp.Expression, policy: SecurityPolicy) -> tuple[str, ...]:
    allowed = {name.lower(): name for name in policy.allowed_tables}
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    used: set[str] = set()
    references = 0

    for table in tree.find_all(exp.Table):
        references += 1
        name = table.name.lower()

        if not name:
            raise SecurityViolation(
                "table_function", "Table-valued functions are not allowed"
            )

        if table.catalog or (table.db and table.db.lower() not in _DEFAULT_SCHEMAS):
            raise SecurityViolation(
                "other_database", "Access to other databases is not allowed"
            )

        if name in cte_names and not table.db:
            continue

        if name.startswith(_SYSTEM_TABLE_PREFIXES):
            raise SecurityViolation(
                "system_table", "Access to system tables is not allowed"
            )

        if name not in allowed:
            raise SecurityViolation(
                "table_not_allowed",
                f"Access to table '{table.name}' is not allowed",
            )

        used.add(allowed[name])

    if references > policy.max_table_references:
        raise SecurityViolation(
            "too_complex",
            f"The query references too many tables ({references}; "
            f"the limit is {policy.max_table_references})",
        )

    return tuple(sorted(used))


# --------------------------------------------------
# 4. Functions
# --------------------------------------------------

_FUNCTION_CALL = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _reject_forbidden_functions(tree: exp.Expression, dialect: str) -> None:
    for func in tree.find_all(exp.Func):
        for name in _function_names(func, dialect):
            if name in _FORBIDDEN_FUNCTIONS or name.startswith(_FORBIDDEN_FUNCTION_PREFIXES):
                raise SecurityViolation(
                    "forbidden_function",
                    f"The function {name} is not allowed",
                )


def _function_names(func: exp.Func, dialect: str) -> set[str]:
    """Both sqlglot's name for the function and the name that will be
    sent to the database. They differ for typed nodes: sqlite_version()
    parses as CurrentVersion, so checking only one name misses it."""
    if isinstance(func, exp.Anonymous):
        return {func.name.upper()}

    names = {func.sql_name().upper()}
    match = _FUNCTION_CALL.match(func.sql(dialect=dialect))
    if match:
        names.add(match.group(1).upper())
    return names


# --------------------------------------------------
# 5. Result size
# --------------------------------------------------

def _enforce_row_limit(
    tree: exp.Query,
    max_rows: int,
) -> tuple[exp.Query, int, bool]:
    """Ensure the outermost query returns at most `max_rows` rows.

    A LIMIT that isn't a non-negative integer literal (LIMIT -1 means
    "unlimited" in SQLite; LIMIT (SELECT ...) can't be checked) is
    replaced by the cap.
    """
    current = _literal_limit(tree)

    if current is not None and current <= max_rows:
        return tree, current, False

    return tree.limit(max_rows, copy=True), max_rows, True


def _literal_limit(tree: exp.Query) -> int | None:
    limit = tree.args.get("limit")

    if limit is None:
        return None

    value = limit.expression

    if isinstance(value, exp.Literal) and not value.is_string:
        try:
            number = int(value.this)
        except ValueError:
            return None
        return number if number >= 0 else None

    return None
