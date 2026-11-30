from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.database.connection import get_db, get_session_factory
from app.database.models import QueryJob, utc_now
from app.main import app

IST = timezone(timedelta(hours=5, minutes=30))


def make_job(**kwargs):
    return QueryJob(question="q?", status="QUEUED", idempotency_key="k", **kwargs)


def test_datetimes_round_trip_as_aware_utc(session_factory):
    with session_factory() as db:
        job = make_job()
        db.add(job)
        db.commit()
        job_id = job.id

    with session_factory() as db:
        created = db.get(QueryJob, job_id).created_at

    assert created.tzinfo is not None
    assert created.utcoffset() == timedelta(0)
    assert abs(utc_now() - created) < timedelta(minutes=1)


def test_other_timezones_are_converted_to_utc(session_factory):
    local = datetime(2026, 11, 30, 23, 0, tzinfo=IST)

    with session_factory() as db:
        job = make_job(started_at=local)
        db.add(job)
        db.commit()
        job_id = job.id

    with session_factory() as db:
        stored = db.execute(
            text("SELECT started_at FROM query_jobs WHERE id = :id"), {"id": job_id}
        ).scalar_one()
        started = db.get(QueryJob, job_id).started_at

    assert stored.startswith("2026-11-30 17:30:00")  # stored as UTC
    assert started == local
    assert started.tzinfo == timezone.utc


def test_naive_datetimes_are_rejected(session_factory):
    with session_factory() as db:
        db.add(make_job(started_at=datetime(2026, 1, 1)))
        with pytest.raises(Exception, match="Naive datetimes are not allowed"):
            db.commit()


def test_existing_naive_rows_are_read_as_utc(session_factory):
    """Rows written before this fix were UTC without an offset."""
    with session_factory() as db:
        db.execute(text(
            "INSERT INTO query_jobs (id, question, status, idempotency_key, created_at) "
            "VALUES ('old', 'q?', 'QUEUED', 'old-key', '2026-11-30 17:39:00.461895')"
        ))
        db.commit()

    with session_factory() as db:
        created = db.get(QueryJob, "old").created_at

    assert created == datetime(2026, 11, 30, 17, 39, 0, 461895, tzinfo=timezone.utc)


def test_api_returns_timestamps_with_offset(session_factory):
    def override_get_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    try:
        with session_factory() as db:
            job = make_job()
            db.add(job)
            db.commit()
            job_id = job.id

        client = TestClient(app)
        body = client.get(f"/api/query-jobs/{job_id}").json()
        events = client.get(f"/api/query-jobs/{job_id}/events/history").json()
    finally:
        app.dependency_overrides.clear()

    created_at = body["created_at"]
    assert created_at.endswith("Z") or created_at.endswith("+00:00")
    # JavaScript's Date parses this as UTC, not local time
    assert datetime.fromisoformat(created_at).utcoffset() == timedelta(0)
    assert events["events"] == []
