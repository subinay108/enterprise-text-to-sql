"""
Create the application database tables (data/app.db).

    uv run python scripts/init_db.py

The API also does this on startup, so this is only needed to prepare a
database without starting the server. Tables come from
app/database/models.py, the single source of truth for the schema.
"""

import sys
from pathlib import Path

# Running `python scripts/init_db.py` puts scripts/ on the path, not backend/
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database.connection import DATABASE_URL, engine  # noqa: E402
from app.database.models import Base  # noqa: E402


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


if __name__ == "__main__":
    init_db()
    print(f"Initialized {DATABASE_URL}")
