from sqlalchemy.orm import Session

from app.database.models import QueryJobEvent


def create_event(
    db: Session,
    job_id: str,
    event_type: str,
    payload: dict,
) -> QueryJobEvent:
    """Stage a job event in the current transaction.

    The caller commits. The SSE endpoint picks up committed events by
    polling, so nothing here needs to know about SSE.
    """
    event = QueryJobEvent(
        job_id=job_id,
        event_type=event_type,
        payload=payload,
    )

    db.add(event)
    db.flush()

    return event
