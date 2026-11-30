import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.core.config import BASE_DIR

# The application database (jobs, steps, events). Relative paths are
# anchored to backend/, not the working directory, so starting uvicorn
# from another folder doesn't silently create a second, empty app.db.
_configured = Path(os.getenv("APP_DB_PATH", "data/app.db"))
APP_DB_PATH = _configured if _configured.is_absolute() else BASE_DIR / _configured
APP_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

DATABASE_URL = f"sqlite:///{APP_DB_PATH.as_posix()}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    echo=False,
)


@event.listens_for(engine, "connect")
def configure_sqlite(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    # WAL lets readers (API, SSE polling) proceed while the workflow
    # runner writes, instead of blocking on the database-wide lock.
    cursor.execute("PRAGMA journal_mode=WAL")
    # Wait up to 5s for a competing writer instead of failing at once.
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_session_factory() -> sessionmaker:
    """Dependency for code that opens its own sessions (background work)."""
    return SessionLocal
