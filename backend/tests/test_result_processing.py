import csv
import io
import json

import pytest

from app.services.result_service import (
    csv_cell,
    describe_columns,
    infer_type,
    iter_csv,
    paginate,
    to_records,
    unique_keys,
)
from app.services.result_store import FileResultStore
from app.tasks.result_processing import process_results
from app.workflows.context import QueryResultRef, TextToSQLContext
from app.workflows.exceptions import FatalTaskError, WorkflowStateError

# --------------------------------------------------
# Column metadata
# --------------------------------------------------

@pytest.mark.parametrize(("values", "expected"), [
    ([1, 2, None], "integer"),
    ([1, 2.5], "number"),
    (["Sales", "Data"], "text"),
    (["2024-01-31", None, "2025-12-01"], "date"),
    (["2024-01-31 10:00:00", "2024-01-31T10:00:00Z"], "datetime"),
    (["2024-01-31", "Sales"], "text"),
    ([{"$base64": "AAE="}], "binary"),
    ([1, "one"], "mixed"),
    ([None, None], "empty"),
    ([], "empty"),
])
def test_infer_type(values, expected):
    assert infer_type(values) == expected


def test_unique_keys_disambiguate_repeated_names():
    assert unique_keys(["name", "name", "id", "name", ""]) == [
        "name", "name_2", "id", "name_3", "column",
    ]
    # A real column already called name_2 isn't clobbered
    assert unique_keys(["name", "name_2", "name"]) == ["name", "name_2", "name_3"]


def test_describe_columns():
    columns = describe_columns(
        ("first_name", "first_name", "salary"),
        [["Ann", "Bob", 100], ["Cy", "Di", 200]],
    )

    assert [c.to_dict() for c in columns] == [
        {"name": "first_name", "key": "first_name", "type": "text"},
        {"name": "first_name", "key": "first_name_2", "type": "text"},
        {"name": "salary", "key": "salary", "type": "integer"},
    ]


def test_records_use_unique_keys():
    rows = [["Ann", "Bob"]]
    assert to_records(rows, ["name", "name_2"]) == [{"name": "Ann", "name_2": "Bob"}]


# --------------------------------------------------
# Pagination
# --------------------------------------------------

ROWS = [[i] for i in range(1, 8)]  # 7 rows


@pytest.mark.parametrize(("page", "size", "rows", "info"), [
    (1, 3, [[1], [2], [3]], (7, 3, True, False)),
    (3, 3, [[7]], (7, 3, False, True)),
    (4, 3, [], (7, 3, False, True)),  # past the end: empty, not an error
    (1, 10, ROWS, (7, 1, False, False)),
])
def test_paginate(page, size, rows, info):
    result = paginate(ROWS, page, size)

    assert result.rows == rows
    assert (result.total_rows, result.total_pages, result.has_next, result.has_previous) == info


def test_paginate_empty_result():
    result = paginate([], 1, 50)
    assert result.info() == {
        "page": 1, "page_size": 50, "total_rows": 0, "total_pages": 0,
        "has_next": False, "has_previous": False,
    }


@pytest.mark.parametrize(("page", "size"), [(0, 10), (1, 0)])
def test_paginate_rejects_invalid_input(page, size):
    with pytest.raises(ValueError):
        paginate(ROWS, page, size)


# --------------------------------------------------
# CSV export
# --------------------------------------------------

@pytest.mark.parametrize(("value", "expected"), [
    ("=HYPERLINK(\"http://evil\")", "'=HYPERLINK(\"http://evil\")"),
    ("+1+1", "'+1+1"),
    ("-2+3", "'-2+3"),
    ("@SUM(A1)", "'@SUM(A1)"),
    ("\tcmd", "'\tcmd"),
    ("Sales", "Sales"),
    (-5, -5),  # negative numbers are data, not formulas
    (None, ""),
    ({"$base64": "AAE="}, "AAE="),
])
def test_csv_cells_are_neutralized(value, expected):
    assert csv_cell(value) == expected


def test_iter_csv_writes_bom_header_and_rows():
    text = "".join(iter_csv(
        ["name", "city"],
        [["Müller", "Berlin"], ["O'Brien, Pat", None], ["=1+1", "x"]],
    ))

    assert text.startswith("﻿")
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    assert rows == [
        ["name", "city"],
        ["Müller", "Berlin"],
        ["O'Brien, Pat", ""],
        ["'=1+1", "x"],
    ]


def test_csv_header_is_neutralized_too():
    text = "".join(iter_csv(["=cmd()"], []))
    assert text == "﻿'=cmd()\r\n"


# --------------------------------------------------
# Task
# --------------------------------------------------

@pytest.fixture
def store(enterprise_db):
    return FileResultStore(enterprise_db.parent / "results")


def make_context(row_count=2, columns=("department", "headcount"), truncated=False):
    return TextToSQLContext(
        job_id="job-1",
        question="Headcount by department",
        validated_sql="SELECT department, COUNT(*) AS headcount FROM employees "
                      "GROUP BY department LIMIT 1000",
        sql_explanation="Counts employees per department.",
        row_limit=1000,
        limit_enforced=True,
        query_result=QueryResultRef(
            result_id="job-1",
            row_count=row_count,
            columns=columns,
            execution_ms=1.5,
            truncated=truncated,
        ),
    )


def test_process_results_builds_and_stages_metadata(store):
    store.save("job-1", ("department", "headcount"), [("Data", 24), ("Sales", 61)])
    context = make_context()

    summary = process_results(context)

    expected_columns = [
        {"name": "department", "key": "department", "type": "text"},
        {"name": "headcount", "key": "headcount", "type": "integer"},
    ]
    assert summary == {"row_count": 2, "truncated": False, "columns": expected_columns}
    assert context.final_result == {
        "result_id": "job-1",
        "row_count": 2,
        "truncated": False,
        "row_limit": 1000,
        "execution_ms": 1.5,
        "columns": expected_columns,
        "sql": context.validated_sql,
        "explanation": "Counts employees per department.",
    }

    stored = store.load("job-1")
    assert stored.metadata == context.final_result
    assert stored.rows == [["Data", 24], ["Sales", 61]]  # rows untouched


def test_process_results_handles_empty_result(store):
    store.save("job-1", ("department", "headcount"), [])

    summary = process_results(make_context(row_count=0))

    assert summary["row_count"] == 0
    assert {c["type"] for c in summary["columns"]} == {"empty"}


def test_missing_results_are_fatal(store):
    with pytest.raises(FatalTaskError, match="no longer available"):
        process_results(make_context())


def test_corrupted_results_are_fatal(store):
    store.directory.mkdir(parents=True, exist_ok=True)
    (store.directory / "job-1.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(FatalTaskError, match="corrupted"):
        process_results(make_context())


def test_mismatched_results_are_fatal(store):
    store.save("job-1", ("department", "headcount"), [("Data", 24)])

    with pytest.raises(FatalTaskError, match="don't match"):
        process_results(make_context(row_count=2))


def test_requires_query_result(enterprise_db):
    with pytest.raises(WorkflowStateError, match="query_result"):
        process_results(TextToSQLContext(job_id="j", question="q"))
