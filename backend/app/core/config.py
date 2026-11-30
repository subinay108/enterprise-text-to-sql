import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

# backend/ directory, so paths don't depend on where uvicorn is started
BASE_DIR = Path(__file__).resolve().parents[2]

load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    # The business database users ask questions about (read-only)
    enterprise_db_path: Path

    # Tables the LLM may see and query. None = every table.
    allowed_tables: frozenset[str] | None

    # LLM provider (OpenAI-compatible API)
    llm_api_key: str | None = field(default=None, repr=False)
    llm_base_url: str = "https://tokenharbor.ai/v1"
    llm_model: str = "deepseek-v4.1-flash:free"
    llm_timeout_seconds: float = 45.0

    # Query safety limits
    max_result_rows: int = 1000
    max_table_references: int = 10

    # Enforced inside SQLite; keep it below the query_execution step
    # timeout so the database stops the query before the step gives up.
    query_timeout_seconds: float = 20.0

    # Where query results are stored (see app/services/result_store.py)
    result_store_dir: Path = BASE_DIR / "data" / "results"


def _resolve(path: str) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else BASE_DIR / candidate


def _parse_tables(raw: str | None) -> frozenset[str] | None:
    if not raw or not raw.strip():
        return None
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


@lru_cache
def get_settings() -> Settings:
    defaults = Settings(enterprise_db_path=Path(), allowed_tables=None)

    return Settings(
        enterprise_db_path=_resolve(
            os.getenv("ENTERPRISE_DB_PATH", "data/enterprise.db")
        ),
        allowed_tables=_parse_tables(os.getenv("ENTERPRISE_ALLOWED_TABLES")),
        llm_api_key=os.getenv("TOKENHARBOR_API_KEY") or None,
        llm_base_url=os.getenv("LLM_BASE_URL", defaults.llm_base_url),
        llm_model=os.getenv("LLM_MODEL", defaults.llm_model),
        llm_timeout_seconds=float(
            os.getenv("LLM_TIMEOUT_SECONDS", defaults.llm_timeout_seconds)
        ),
        max_result_rows=int(
            os.getenv("MAX_RESULT_ROWS", defaults.max_result_rows)
        ),
        max_table_references=int(
            os.getenv("MAX_TABLE_REFERENCES", defaults.max_table_references)
        ),
        query_timeout_seconds=float(
            os.getenv("QUERY_TIMEOUT_SECONDS", defaults.query_timeout_seconds)
        ),
        result_store_dir=_resolve(
            os.getenv("RESULT_STORE_DIR", str(defaults.result_store_dir))
        ),
    )
