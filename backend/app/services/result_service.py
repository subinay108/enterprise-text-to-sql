"""
Result formatting: column metadata, records, pagination and CSV export.

Pure functions over stored rows, shared by the result_processing task
(which computes metadata once) and the results API (which pages and
exports on request).
"""

import csv
import io
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from typing import Any

# --------------------------------------------------
# Column metadata
# --------------------------------------------------

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")


@dataclass(frozen=True)
class ColumnMeta:
    # Label as returned by the query (may repeat, e.g. two "name" columns)
    name: str
    # Unique key used in JSON records
    key: str
    # integer | number | text | date | datetime | binary | mixed | empty
    type: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def describe_columns(columns: Iterable[str], rows: list[list[Any]]) -> list[ColumnMeta]:
    columns = list(columns)
    keys = unique_keys(columns)

    return [
        ColumnMeta(
            name=name,
            key=key,
            type=infer_type(row[index] for row in rows),
        )
        for index, (name, key) in enumerate(zip(columns, keys))
    ]


def unique_keys(columns: list[str]) -> list[str]:
    """`SELECT a.name, b.name` yields two "name" columns; records need
    distinct keys, so repeats become name_2, name_3, ..."""
    used: set[str] = set()
    keys = []

    for name in columns:
        base = name or "column"
        key, suffix = base, 2

        while key in used:
            key = f"{base}_{suffix}"
            suffix += 1

        used.add(key)
        keys.append(key)

    return keys


def infer_type(values: Iterable[Any]) -> str:
    present = [v for v in values if v is not None]

    if not present:
        return "empty"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in present):
        return "integer"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present):
        return "number"
    if all(isinstance(v, str) for v in present):
        if all(_DATE.match(v) for v in present):
            return "date"
        if all(_DATETIME.match(v) for v in present):
            return "datetime"
        return "text"
    if all(isinstance(v, dict) and "$base64" in v for v in present):
        return "binary"
    return "mixed"


# --------------------------------------------------
# Records & pagination
# --------------------------------------------------

def to_records(rows: list[list[Any]], keys: list[str]) -> list[dict[str, Any]]:
    return [dict(zip(keys, row)) for row in rows]


@dataclass(frozen=True)
class Page:
    rows: list[list[Any]]
    page: int
    page_size: int
    total_rows: int
    total_pages: int

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages

    @property
    def has_previous(self) -> bool:
        return self.page > 1 and self.total_rows > 0

    def info(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "page_size": self.page_size,
            "total_rows": self.total_rows,
            "total_pages": self.total_pages,
            "has_next": self.has_next,
            "has_previous": self.has_previous,
        }


def paginate(rows: list[list[Any]], page: int, page_size: int) -> Page:
    """1-based pages. A page past the end is empty, not an error."""
    if page < 1 or page_size < 1:
        raise ValueError("page and page_size must be positive")

    start = (page - 1) * page_size

    return Page(
        rows=rows[start:start + page_size],
        page=page,
        page_size=page_size,
        total_rows=len(rows),
        total_pages=math.ceil(len(rows) / page_size),
    )


# --------------------------------------------------
# CSV export
# --------------------------------------------------

# Spreadsheet apps execute cells starting with these as formulas
# ("CSV injection"); a leading apostrophe makes them plain text.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, dict) and "$base64" in value:
        return value["$base64"]
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    # Numbers (including negatives) are left alone: they aren't formulas
    return value


def iter_csv(columns: Iterable[str], rows: Iterable[list[Any]]) -> Iterator[str]:
    """Stream CSV text. Starts with a UTF-8 BOM so Excel detects the
    encoding (names like "Müller" otherwise turn into mojibake)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")

    def flush() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    writer.writerow([csv_cell(name) for name in columns])
    yield "﻿" + flush()

    for row in rows:
        writer.writerow([csv_cell(value) for value in row])
        yield flush()
