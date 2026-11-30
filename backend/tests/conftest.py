import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database.models import Base


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        # Fail fast instead of waiting 5s if someone holds a write lock
        connect_args={"check_same_thread": False, "timeout": 0.2},
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def enterprise_db(tmp_path, monkeypatch):
    """A freshly seeded enterprise.db that context_retrieval will use."""
    from app.core.config import Settings
    from app.services.database_service import dispose_enterprise_engines
    from scripts.seed_enterprise_db import seed

    path = tmp_path / "enterprise.db"
    seed(path, rows=300, seed_value=42)

    settings = Settings(
        enterprise_db_path=path,
        allowed_tables=None,
        result_store_dir=tmp_path / "results",
    )
    for module in (
        "context_retrieval", "security_validation",
        "query_execution", "result_processing",
    ):
        monkeypatch.setattr(f"app.tasks.{module}.get_settings", lambda: settings)

    yield path

    dispose_enterprise_engines()


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Tests never call the real LLM API. Tests that need a model install
    a fake over this."""
    from app.services.llm_service import LLMConfigurationError

    def blocked():
        raise LLMConfigurationError("Real LLM calls are disabled in tests")

    monkeypatch.setattr("app.tasks.sql_generation.get_llm_service", blocked)
