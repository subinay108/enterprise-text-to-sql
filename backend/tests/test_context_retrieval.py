import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.config import Settings
from app.services.database_service import get_enterprise_engine
from app.services.schema_service import inspect_schema
from app.tasks.context_retrieval import retrieve_context
from app.workflows.context import TextToSQLContext
from app.workflows.exceptions import FatalTaskError
from scripts.seed_enterprise_db import generate_employees


def make_context():
    return TextToSQLContext(job_id="job-1", question="How many employees?")


def use_settings(monkeypatch, path, allowed_tables=None):
    settings = Settings(enterprise_db_path=path, allowed_tables=allowed_tables)
    monkeypatch.setattr("app.tasks.context_retrieval.get_settings", lambda: settings)


# --------------------------------------------------
# Seed data
# --------------------------------------------------

def test_seed_data_is_deterministic_and_consistent():
    rows = generate_employees(300, seed=42)

    assert rows == generate_employees(300, seed=42)
    assert len(rows) == 300
    assert len({r[3] for r in rows}) == 300  # unique emails

    ids = {r[0] for r in rows}
    managers = [r[11] for r in rows]
    assert managers.count(None) == 1  # a single root
    assert all(m in ids for m in managers if m is not None)


# --------------------------------------------------
# Schema inspection
# --------------------------------------------------

def test_inspect_schema_describes_employees_table(enterprise_db):
    schema = inspect_schema(get_enterprise_engine(enterprise_db))

    assert schema.dialect == "sqlite"
    assert schema.table_names() == {"employees"}

    table = schema.get_table("employees")
    assert table.row_count == 300
    assert len(table.columns) == 12

    columns = {c.name: c for c in table.columns}
    assert columns["employee_id"].primary_key
    assert not columns["employee_id"].nullable
    assert columns["salary"].data_type == "NUMERIC(10, 2)"
    assert columns["hire_date"].data_type == "DATE"
    assert not columns["email"].nullable
    assert columns["manager_id"].nullable

    (fk,) = table.foreign_keys
    assert (fk.column, fk.references_table, fk.references_column) == (
        "manager_id", "employees", "employee_id",
    )


def test_schema_renders_as_ddl_for_the_prompt(enterprise_db):
    prompt = inspect_schema(get_enterprise_engine(enterprise_db)).to_prompt()

    assert prompt.startswith("-- Dialect: sqlite")
    assert "-- 300 rows" in prompt
    assert "CREATE TABLE employees (" in prompt
    assert "  employee_id INTEGER PRIMARY KEY," in prompt
    assert "  manager_id INTEGER," in prompt
    assert "FOREIGN KEY (manager_id) REFERENCES employees(employee_id)" in prompt


@pytest.fixture
def two_table_db(tmp_path):
    path = tmp_path / "two.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE salaries_secret (id INTEGER PRIMARY KEY, amount INTEGER);
            CREATE TABLE "order items" (
                id INTEGER,
                line INTEGER,
                secret_id INTEGER REFERENCES salaries_secret(id),
                PRIMARY KEY (id, line)
            );
            INSERT INTO "order items" VALUES (1, 1, NULL), (1, 2, NULL);
        """)
    return path


def test_disallowed_tables_and_their_foreign_keys_are_hidden(two_table_db):
    schema = inspect_schema(
        get_enterprise_engine(two_table_db),
        allowed_tables=frozenset({"order items"}),
    )

    assert schema.table_names() == {"order items"}
    table = schema.get_table("order items")
    assert table.row_count == 2  # quoted name with a space works
    assert table.foreign_keys == ()
    assert "salaries_secret" not in schema.to_prompt()
    assert "PRIMARY KEY (id, line)" in schema.to_prompt()


def test_enterprise_engine_is_read_only(enterprise_db):
    engine = get_enterprise_engine(enterprise_db)

    with pytest.raises(OperationalError, match="readonly"):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM employees"))

    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM employees")).scalar() == 300


# --------------------------------------------------
# The task
# --------------------------------------------------

def test_retrieve_context_populates_context(enterprise_db):
    context = make_context()

    summary = retrieve_context(context)

    assert summary == {"tables": ["employees"], "column_count": 12}
    assert context.schema.table_names() == {"employees"}
    assert context.dialect == "sqlite"
    context.require("schema")


def test_missing_database_is_fatal(tmp_path, monkeypatch):
    use_settings(monkeypatch, tmp_path / "missing.db")

    with pytest.raises(FatalTaskError, match="not available") as err:
        retrieve_context(make_context())

    assert "missing.db" in err.value.details["path"]


def test_database_without_allowed_tables_is_fatal(two_table_db, monkeypatch):
    use_settings(monkeypatch, two_table_db, allowed_tables=frozenset({"nope"}))

    with pytest.raises(FatalTaskError, match="No queryable tables"):
        retrieve_context(make_context())
