"""
Result store: where query result rows live between query_execution and
result_processing (and later, for pagination and CSV export).

The workflow context only carries a QueryResultRef pointing here, so
results never bloat the context or the progress events.

FileResultStore keeps one JSON file per result. The ResultStore protocol
is the seam for moving to object storage or a database later.
"""

import base64
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class StoredResult:
    columns: tuple[str, ...]
    rows: list[list[Any]]
    # Written by result_processing (column types, keys, query info)
    metadata: dict[str, Any] = field(default_factory=dict)


class ResultNotFound(Exception):
    pass


class ResultStore(Protocol):
    def save(
        self,
        result_id: str,
        columns: tuple[str, ...],
        rows: list,
        metadata: dict[str, Any] | None = None,
    ) -> None: ...
    def load(self, result_id: str) -> StoredResult: ...
    def delete(self, result_id: str) -> None: ...


_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


class FileResultStore:
    def __init__(self, directory: Path):
        self.directory = directory

    def save(
        self,
        result_id: str,
        columns: tuple[str, ...],
        rows: list,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        path = self._path(result_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        payload = {
            "columns": list(columns),
            "rows": [[_to_json_value(v) for v in row] for row in rows],
            "metadata": metadata or {},
        }

        # Write-then-rename: readers never see a half-written file
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def load(self, result_id: str) -> StoredResult:
        path = self._path(result_id)

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ResultNotFound(result_id) from exc

        return StoredResult(
            columns=tuple(payload["columns"]),
            rows=payload["rows"],
            metadata=payload.get("metadata") or {},
        )

    def delete(self, result_id: str) -> None:
        self._path(result_id).unlink(missing_ok=True)

    def _path(self, result_id: str) -> Path:
        # IDs become file names: refuse anything that could escape the dir
        if not _SAFE_ID.match(result_id):
            raise ValueError(f"Invalid result id: {result_id!r}")
        return self.directory / f"{result_id}.json"


def _to_json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float) and value != value:  # NaN
        return None
    return value


def get_result_store(directory: Path) -> ResultStore:
    return FileResultStore(directory)
