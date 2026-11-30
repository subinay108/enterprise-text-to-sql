"""
Connections to the enterprise (business) database.

The engine is opened in SQLite read-only mode: even if a destructive
statement got past security validation, the driver would refuse to write.
This is defence in depth, not a replacement for validation.
"""

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine


class EnterpriseDatabaseNotFound(Exception):
    def __init__(self, path: Path):
        super().__init__(f"Enterprise database not found at {path}")
        self.path = path


_engines: dict[Path, Engine] = {}
_lock = threading.Lock()


def get_enterprise_engine(path: Path) -> Engine:
    """Return a cached read-only engine for the database at `path`."""
    path = path.resolve()

    # Check every time: sqlite would otherwise fail with a vague
    # "unable to open database file" on first use.
    if not path.is_file():
        raise EnterpriseDatabaseNotFound(path)

    with _lock:
        engine = _engines.get(path)

        if engine is None:
            uri = f"{path.as_uri()}?mode=ro"
            engine = create_engine(
                "sqlite://",
                creator=lambda: sqlite3.connect(
                    uri, uri=True, check_same_thread=False
                ),
            )
            _engines[path] = engine

        return engine


@dataclass(frozen=True)
class QueryExecution:
    columns: tuple[str, ...]
    rows: list[tuple[Any, ...]]
    execution_ms: float
    # More rows existed than `max_rows`; the extras were discarded
    truncated: bool


class QueryTimeout(Exception):
    def __init__(self, timeout_seconds: float):
        super().__init__(f"Query exceeded {timeout_seconds}s and was interrupted")
        self.timeout_seconds = timeout_seconds


# How often (in SQLite VM instructions) the deadline is checked. Small
# enough to react within milliseconds, large enough to cost nothing.
_PROGRESS_INTERVAL = 1000


def run_readonly_query(
    engine: Engine,
    sql: str,
    *,
    timeout_seconds: float,
    max_rows: int,
) -> QueryExecution:
    """Execute one query with a database-level timeout and a row cap.

    The timeout is enforced by SQLite itself through a progress handler,
    so a runaway query (huge join, infinite recursive CTE) is actually
    stopped, not just abandoned in a background thread.

    Raises QueryTimeout, or the driver's sqlite3.Error for other failures.
    """
    raw = engine.raw_connection()
    driver = raw.driver_connection
    deadline = time.monotonic() + timeout_seconds
    timed_out = False

    def check_deadline() -> int:
        nonlocal timed_out
        if time.monotonic() > deadline:
            timed_out = True
            return 1  # non-zero aborts the statement
        return 0

    driver.set_progress_handler(check_deadline, _PROGRESS_INTERVAL)
    started = time.perf_counter()

    try:
        cursor = raw.cursor()
        try:
            cursor.execute(sql)
            columns = tuple(d[0] for d in cursor.description or ())
            # One extra row tells us whether anything was cut off
            rows = cursor.fetchmany(max_rows + 1)
        finally:
            cursor.close()

    except sqlite3.OperationalError as exc:
        if timed_out:
            raise QueryTimeout(timeout_seconds) from exc
        raise

    finally:
        # The connection goes back to the pool: never leak the handler
        driver.set_progress_handler(None, 0)
        raw.close()

    execution_ms = round((time.perf_counter() - started) * 1000, 2)
    truncated = len(rows) > max_rows

    return QueryExecution(
        columns=columns,
        rows=[tuple(row) for row in rows[:max_rows]],
        execution_ms=execution_ms,
        truncated=truncated,
    )


def dispose_enterprise_engines() -> None:
    """Close all pooled connections (tests, shutdown)."""
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
