import asyncio
import json

from collections.abc import AsyncGenerator

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
)
from fastapi.responses import StreamingResponse

from sqlalchemy import select, desc, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.exc import IntegrityError

from app.database.connection import get_db, get_session_factory, SessionLocal
from app.database.events import create_event
from app.database.models import QueryJob, QueryJobStep, QueryJobEvent, utc_now
from app.core.config import get_settings
from app.schemas.jobs import CreateQueryJobRequest
from app.services.result_service import describe_columns, iter_csv, paginate, to_records
from app.services.result_store import (
    ResultNotFound,
    ResultStore,
    StoredResult,
    get_result_store,
)
from app.workflows.runner import run_query_workflow
from app.workflows.status import TERMINAL_JOB_STATUSES, JobStatus, StepStatus
from app.workflows.text_to_sql import TEXT_TO_SQL_WORKFLOW


router = APIRouter(prefix="/api/query-jobs", tags=["Query Jobs"])


# --------------------------------------------------
# Workflow Configuration
# --------------------------------------------------

# Step rows are created from the workflow definition so the API and the
# runner can never disagree on step names or order.
WORKFLOW_STEPS = TEXT_TO_SQL_WORKFLOW.step_names


# --------------------------------------------------
# Helper: Serialize Job
# --------------------------------------------------

def serialize_job(job: QueryJob):
    return {
        "job_id": job.id,
        "question": job.question,
        "status": job.status,
        "generated_sql": job.generated_sql,
        "error_message": job.error_message,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
    }


# --------------------------------------------------
# 1. Create Query Job
# --------------------------------------------------

@router.post("", status_code=202)
def create_query_job(
    request: CreateQueryJobRequest,
    background_tasks: BackgroundTasks,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=100,
    ),
    db: Session = Depends(get_db),
    session_factory: sessionmaker = Depends(get_session_factory),
):
    def schedule(job_id: str) -> None:
        # Runs after the response is sent. Safe to call more than once for
        # the same job: the runner claims QUEUED -> RUNNING atomically, so
        # duplicates are no-ops.
        background_tasks.add_task(run_query_workflow, job_id, session_factory)

    # Check whether this request already exists
    existing_job = db.scalar(
        select(QueryJob).where(
            QueryJob.idempotency_key == idempotency_key
        )
    )

    if existing_job:
        if existing_job.question != request.question:
            raise HTTPException(
                status_code=409,
                detail="Idempotency key already used for another question",
            )

        # A retried request for a job that never started (e.g. the server
        # restarted before running it) gets it scheduled again.
        if existing_job.status == JobStatus.QUEUED:
            schedule(existing_job.id)

        return serialize_job(existing_job)

    # Create new job
    job = QueryJob(
        question=request.question,
        status=JobStatus.QUEUED,
        idempotency_key=idempotency_key,
    )

    db.add(job)

    try:
        db.flush()

        # Initialize workflow steps
        for index, step_name in enumerate(WORKFLOW_STEPS):
            db.add(
                QueryJobStep(
                    job_id=job.id,
                    step_name=step_name,
                    step_order=index + 1,
                    status=StepStatus.PENDING,
                )
            )

        create_event(
            db,
            job.id,
            "job_created",
            {
                "status": JobStatus.QUEUED,
                "message": "Query job created successfully",
            },
        )

        db.commit()
        db.refresh(job)

    except IntegrityError:
        db.rollback()

        # Handle concurrent duplicate requests
        existing_job = db.scalar(
            select(QueryJob).where(
                QueryJob.idempotency_key == idempotency_key
            )
        )

        if existing_job and existing_job.question == request.question:
            if existing_job.status == JobStatus.QUEUED:
                schedule(existing_job.id)
            return serialize_job(existing_job)

        raise HTTPException(
            status_code=409,
            detail="Idempotency key conflict",
        )

    # Only schedule after the commit succeeded, so the runner is
    # guaranteed to find the job and its steps.
    schedule(job.id)

    return serialize_job(job)


# --------------------------------------------------
# 2. Get Job Details
# --------------------------------------------------

@router.get("/{job_id}")
def get_query_job(
    job_id: str,
    db: Session = Depends(get_db),
):
    job = db.get(QueryJob, job_id)

    if not job:
        raise HTTPException(404, "Query job not found")

    return serialize_job(job)


# --------------------------------------------------
# 3. Get Job Steps
# --------------------------------------------------

@router.get("/{job_id}/steps")
def get_job_steps(
    job_id: str,
    db: Session = Depends(get_db),
):
    job = db.get(QueryJob, job_id)

    if not job:
        raise HTTPException(404, "Query job not found")

    return {
        "job_id": job_id,
        "steps": [
            {
                "id": step.id,
                "step_name": step.step_name,
                "step_order": step.step_order,
                "status": step.status,
                "attempt": step.attempt,
                "started_at": step.started_at,
                "completed_at": step.completed_at,
                "error_message": step.error_message,
            }
            for step in job.steps
        ],
    }


# --------------------------------------------------
# 4. Get Job Events
# --------------------------------------------------

@router.get("/{job_id}/events/history")
def get_job_events(
    job_id: str,
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    job = db.get(QueryJob, job_id)

    if not job:
        raise HTTPException(404, "Query job not found")

    events = db.scalars(
        select(QueryJobEvent)
        .where(
            QueryJobEvent.job_id == job_id,
            QueryJobEvent.id > after_id,
        )
        .order_by(QueryJobEvent.id)
        .limit(limit)
    ).all()

    return {
        "job_id": job_id,
        "events": [
            {
                "id": event.id,
                "event_type": event.event_type,
                "payload": event.payload,
                "created_at": event.created_at,
            }
            for event in events
        ],
    }


# --------------------------------------------------
# 5. SSE Progress Stream
# --------------------------------------------------

async def event_generator(
    job_id: str,
    last_event_id: int,
) -> AsyncGenerator[str, None]:

    last_id = last_event_id

    while True:
        # Use a fresh database session for each polling cycle
        db = SessionLocal()

        try:
            job = db.get(QueryJob, job_id)

            if not job:
                yield (
                    "event: failed\n"
                    'data: {"message":"Job not found"}\n\n'
                )
                break

            events = db.scalars(
                select(QueryJobEvent)
                .where(
                    QueryJobEvent.job_id == job_id,
                    QueryJobEvent.id > last_id,
                )
                .order_by(QueryJobEvent.id)
                .limit(100)
            ).all()

            for event in events:
                payload = {
                    "job_id": job_id,
                    **event.payload,
                }

                yield (
                    f"id: {event.id}\n"
                    f"event: {event.event_type}\n"
                    f"data: {json.dumps(payload, default=str)}\n\n"
                )

                last_id = event.id

            if job.status in TERMINAL_JOB_STATUSES and not events:
                break

            # Heartbeat for connection maintenance
            if not events:
                yield ": heartbeat\n\n"

        finally:
            db.close()

        await asyncio.sleep(1)


@router.get("/{job_id}/events")
async def stream_job_events(
    job_id: str,
    last_event_id: str | None = Header(
        default=None,
        alias="Last-Event-ID",
    ),
    db: Session = Depends(get_db),
):
    job = db.get(QueryJob, job_id)

    if not job:
        raise HTTPException(404, "Query job not found")

    try:
        cursor = int(last_event_id or "0")
        if cursor < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(400, "Invalid Last-Event-ID")

    return StreamingResponse(
        event_generator(job_id, cursor),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# --------------------------------------------------
# 6. Cancel Queued Job
# --------------------------------------------------

@router.post("/{job_id}/cancel")
def cancel_query_job(
    job_id: str,
    db: Session = Depends(get_db),
):
    # Conditional UPDATE so we can't race the runner's QUEUED -> RUNNING
    # claim (SQLite ignores SELECT ... FOR UPDATE).
    result = db.execute(
        update(QueryJob)
        .where(QueryJob.id == job_id, QueryJob.status == JobStatus.QUEUED)
        .values(status=JobStatus.CANCELLED, completed_at=utc_now())
    )

    if result.rowcount != 1:
        db.rollback()
        job = db.get(QueryJob, job_id)

        if not job:
            raise HTTPException(404, "Query job not found")

        if job.status in TERMINAL_JOB_STATUSES:
            raise HTTPException(
                409,
                f"Cannot cancel a job with status {job.status}",
            )

        raise HTTPException(
            409,
            "Only queued jobs can currently be cancelled",
        )

    db.execute(
        update(QueryJobStep)
        .where(
            QueryJobStep.job_id == job_id,
            QueryJobStep.status == StepStatus.PENDING,
        )
        .values(status=StepStatus.SKIPPED)
    )

    create_event(
        db,
        job_id,
        "cancelled",
        {
            "status": JobStatus.CANCELLED,
            "message": "Query job cancelled by user",
        },
    )

    db.commit()

    return {
        "job_id": job_id,
        "status": JobStatus.CANCELLED,
        "message": "Job cancelled successfully",
    }


# --------------------------------------------------
# 7. Query Results
# --------------------------------------------------

def get_job_result_store() -> ResultStore:
    return get_result_store(get_settings().result_store_dir)


def load_completed_result(
    job_id: str,
    db: Session,
    store: ResultStore,
) -> tuple[QueryJob, StoredResult]:
    job = db.get(QueryJob, job_id)

    if not job:
        raise HTTPException(404, "Query job not found")

    # Rows are written by query_execution before result_processing runs,
    # so only a COMPLETED job's results are final.
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(
            409,
            f"Results are only available for completed jobs (status: {job.status})",
        )

    try:
        return job, store.load(job.id)
    except ResultNotFound:
        raise HTTPException(404, "Results for this job are no longer available")


@router.get("/{job_id}/results")
def get_job_results(
    job_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
    store: ResultStore = Depends(get_job_result_store),
):
    job, stored = load_completed_result(job_id, db, store)
    metadata = stored.metadata

    columns = metadata.get("columns") or [
        column.to_dict() for column in describe_columns(stored.columns, stored.rows)
    ]
    keys = [column["key"] for column in columns]
    result_page = paginate(stored.rows, page, page_size)

    return {
        "job_id": job.id,
        "question": job.question,
        "sql": metadata.get("sql", job.generated_sql),
        "explanation": metadata.get("explanation"),
        "columns": columns,
        "rows": to_records(result_page.rows, keys),
        "pagination": result_page.info(),
        "truncated": metadata.get("truncated", False),
        "row_limit": metadata.get("row_limit"),
        "execution_ms": metadata.get("execution_ms"),
    }


@router.get("/{job_id}/results.csv")
def download_job_results_csv(
    job_id: str,
    db: Session = Depends(get_db),
    store: ResultStore = Depends(get_job_result_store),
):
    job, stored = load_completed_result(job_id, db, store)

    return StreamingResponse(
        iter_csv(stored.columns, stored.rows),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="query-{job.id}.csv"',
        },
    )


# --------------------------------------------------
# 8. List Query Jobs
# --------------------------------------------------

@router.get("")
def list_query_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    query = select(QueryJob)

    if status:
        if status not in {s.value for s in JobStatus}:
            raise HTTPException(400, "Invalid job status")

        query = query.where(QueryJob.status == status)

    jobs = db.scalars(
        query.order_by(desc(QueryJob.created_at))
        .offset(offset)
        .limit(limit)
    ).all()

    return {
        "jobs": [serialize_job(job) for job in jobs],
        "limit": limit,
        "offset": offset,
    }
