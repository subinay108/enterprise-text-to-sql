"""
Schema introspection for the enterprise database.

Uses SQLAlchemy's Inspector rather than SQLite PRAGMAs, so the same code
works when the enterprise database moves to PostgreSQL, MySQL, etc.
"""

from sqlalchemy import Connection, Engine, String, inspect, text

from app.workflows.context import (
    ColumnInfo,
    ForeignKeyInfo,
    SchemaContext,
    TableInfo,
)

# Text columns with at most this many distinct values get them listed in
# the prompt. Higher-cardinality columns (names, emails) are skipped:
# they'd bloat the prompt and could leak personal data to the LLM.
MAX_SAMPLE_VALUES = 25
MAX_SAMPLE_VALUE_LENGTH = 60


def inspect_schema(
    engine: Engine,
    allowed_tables: frozenset[str] | None = None,
) -> SchemaContext:
    """Describe every queryable table the caller is allowed to see.

    Tables outside `allowed_tables` are invisible: they are left out, and so
    are foreign keys that point at them, so their names never reach the LLM.
    """
    inspector = inspect(engine)
    quote = engine.dialect.identifier_preparer.quote

    table_names = sorted(
        name
        for name in inspector.get_table_names()
        if not name.startswith("sqlite_")
        and (allowed_tables is None or name in allowed_tables)
    )
    visible = set(table_names)

    tables = []

    with engine.connect() as conn:
        for name in table_names:
            quoted_table = quote(name)
            pk_columns = set(
                inspector.get_pk_constraint(name).get("constrained_columns") or []
            )

            columns = tuple(
                ColumnInfo(
                    name=column["name"],
                    data_type=str(column["type"]),
                    nullable=bool(column["nullable"]) and column["name"] not in pk_columns,
                    primary_key=column["name"] in pk_columns,
                    sample_values=(
                        _distinct_values(conn, quoted_table, quote(column["name"]))
                        if isinstance(column["type"], String)
                        and column["name"] not in pk_columns
                        else ()
                    ),
                )
                for column in inspector.get_columns(name)
            )

            foreign_keys = tuple(
                ForeignKeyInfo(
                    column=local,
                    references_table=fk["referred_table"],
                    references_column=remote,
                )
                for fk in inspector.get_foreign_keys(name)
                if fk["referred_table"] in visible
                for local, remote in zip(
                    fk["constrained_columns"], fk["referred_columns"]
                )
            )

            row_count = conn.execute(
                text(f"SELECT COUNT(*) FROM {quoted_table}")
            ).scalar_one()

            tables.append(TableInfo(
                name=name,
                columns=columns,
                foreign_keys=foreign_keys,
                row_count=row_count,
            ))

    return SchemaContext(dialect=engine.dialect.name, tables=tuple(tables))


def _distinct_values(
    conn: Connection,
    quoted_table: str,
    quoted_column: str,
) -> tuple[str, ...]:
    """All distinct values of a column, or () if there are too many."""
    # Fetch one more than the limit to detect "too many" without
    # counting the whole column.
    values = conn.execute(text(
        f"SELECT DISTINCT {quoted_column} FROM {quoted_table} "
        f"WHERE {quoted_column} IS NOT NULL ORDER BY {quoted_column} "
        f"LIMIT {MAX_SAMPLE_VALUES + 1}"
    )).scalars().all()

    if len(values) > MAX_SAMPLE_VALUES:
        return ()

    if any(len(str(v)) > MAX_SAMPLE_VALUE_LENGTH for v in values):
        return ()

    return tuple(str(v) for v in values)
