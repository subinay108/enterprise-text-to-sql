"""
Workflow context: the state object that flows through a workflow.

Every task receives the context, reads its inputs from it and writes its
outputs back. The orchestrator owns the context; tasks never persist it.

Two rules keep it scalable:
  * It holds small, structured data only. Large payloads (query result
    rows, documents) live in a result store and the context carries a
    reference to them (see QueryResultRef).
  * It holds no errors. Failures are exceptions, and their history is
    recorded in the database by the executor. The one exception is
    `correction_feedback`, which is *input* for the next SQL generation.
"""

from dataclasses import dataclass, field
from typing import Any

from app.workflows.exceptions import WorkflowStateError


@dataclass(kw_only=True)
class WorkflowContext:
    """Base context shared by every workflow type."""

    job_id: str

    # Free-form scratch space for workflow-specific values that don't
    # warrant a dedicated field yet.
    metadata: dict[str, Any] = field(default_factory=dict)

    def require(self, *names: str) -> None:
        """Assert that earlier steps produced the given fields.

        Tasks call this first so a mis-ordered workflow fails with a clear
        message instead of an AttributeError/None deep inside the task.
        """
        missing = [
            name for name in names if getattr(self, name, None) in (None, "")
        ]

        if missing:
            raise WorkflowStateError(
                f"Context for job {self.job_id} is missing: {', '.join(missing)}"
            )


# --------------------------------------------------
# Text-to-SQL data structures
# --------------------------------------------------

@dataclass(frozen=True)
class ColumnInfo:
    name: str
    data_type: str
    nullable: bool = True
    primary_key: bool = False
    # Every distinct value, for low-cardinality text columns only, so the
    # LLM matches stored values exactly ('Engineering', not 'engineering')
    sample_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class ForeignKeyInfo:
    column: str
    references_table: str
    references_column: str


@dataclass(frozen=True)
class TableInfo:
    name: str
    columns: tuple[ColumnInfo, ...]
    foreign_keys: tuple[ForeignKeyInfo, ...] = ()
    row_count: int | None = None

    def column_names(self) -> set[str]:
        return {column.name for column in self.columns}

    def to_ddl(self) -> str:
        """Render as CREATE TABLE, the format LLMs read most reliably."""
        pk = [c.name for c in self.columns if c.primary_key]
        # (definition, trailing comment)
        entries: list[tuple[str, str]] = []

        for column in self.columns:
            line = f"  {column.name} {column.data_type}"
            if column.primary_key and len(pk) == 1:
                line += " PRIMARY KEY"
            elif not column.nullable:
                line += " NOT NULL"

            comment = ""
            if column.sample_values:
                values = ", ".join(
                    "'" + v.replace("'", "''") + "'" for v in column.sample_values
                )
                comment = f"  -- values: {values}"

            entries.append((line, comment))

        if len(pk) > 1:
            entries.append((f"  PRIMARY KEY ({', '.join(pk)})", ""))

        for fk in self.foreign_keys:
            entries.append((
                f"  FOREIGN KEY ({fk.column}) "
                f"REFERENCES {fk.references_table}({fk.references_column})",
                "",
            ))

        body = "\n".join(
            definition + ("," if i < len(entries) - 1 else "") + comment
            for i, (definition, comment) in enumerate(entries)
        )

        header = f"-- {self.row_count} rows\n" if self.row_count is not None else ""
        return f"{header}CREATE TABLE {self.name} (\n{body}\n);"


@dataclass(frozen=True)
class SchemaContext:
    """Output of context_retrieval: what the LLM is allowed to know."""

    dialect: str
    tables: tuple[TableInfo, ...]

    def table_names(self) -> set[str]:
        return {table.name for table in self.tables}

    def get_table(self, name: str) -> TableInfo | None:
        return next((t for t in self.tables if t.name == name), None)

    def to_prompt(self) -> str:
        """Schema section of the SQL-generation prompt."""
        return f"-- Dialect: {self.dialect}\n\n" + "\n\n".join(
            table.to_ddl() for table in self.tables
        )


@dataclass(frozen=True)
class QueryResultRef:
    """Pointer to query results held in a result store.

    Rows are deliberately absent: query_execution writes them to the store
    and result_processing reads them back through `result_id`.
    """

    result_id: str
    row_count: int
    columns: tuple[str, ...]
    execution_ms: float
    truncated: bool = False


# --------------------------------------------------
# Text-to-SQL workflow context
# --------------------------------------------------

@dataclass(kw_only=True)
class TextToSQLContext(WorkflowContext):
    # Input
    question: str
    dialect: str = "sqlite"

    # context_retrieval ->
    schema: SchemaContext | None = None

    # sql_generation ->
    generated_sql: str | None = None
    sql_explanation: str | None = None

    # Validation errors from previous generation attempts. The runner
    # appends to this before re-running sql_generation, and the prompt
    # includes it so the LLM can fix its mistake.
    correction_feedback: list[str] = field(default_factory=list)

    # syntax_validation -> the query re-generated from its parsed AST in
    # the target dialect (canonical formatting, dialect fixes applied).
    # Later steps work on this, not on the raw LLM output.
    normalized_sql: str | None = None

    # security_validation ->
    validated_sql: str | None = None
    # The outer LIMIT of validated_sql, and whether the policy imposed it
    # (rather than the user asking for it). If it was imposed and the
    # query fills it, the result is likely truncated.
    row_limit: int | None = None
    limit_enforced: bool = False

    # query_execution ->
    query_result: QueryResultRef | None = None

    # result_processing ->
    final_result: dict[str, Any] | None = None

    @property
    def generation_attempts(self) -> int:
        """Number of SQL generations that have been rejected so far."""
        return len(self.correction_feedback)
