"""
Task executor: runs one workflow step and does all of its bookkeeping.

For each step it:
  * checks the job is still RUNNING (so a cancelled job stops promptly),
  * marks the step RUNNING / RETRYING / COMPLETED / FAILED with timestamps,
  * increments the attempt counter,
  * publishes a `progress` event for every transition,
  * retries transient failures with exponential backoff,
  * enforces an optional timeout.

Tasks stay pure: they get the context, enrich it, and optionally return a
small summary dict that is attached to the COMPLETED event. They know
nothing about the database, events, retries or SSE.

Session discipline: every bookkeeping write opens its own short-lived
session and commits immediately. No session or transaction is held while
the task runs, so a slow LLM call never holds a SQLite write lock.
"""

import asyncio
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.connection import SessionLocal
from app.database.events import create_event
from app.database.models import QueryJob, QueryJobStep, utc_now
from app.workflows.context import WorkflowContext
from app.workflows.exceptions import (
    JobNotFoundError,
    JobNotRunnableError,
    RetryableTaskError,
    StepFailedError,
    StepTimeoutError,
    TaskError,
    WorkflowError,
)
from app.workflows.status import JobStatus, StepStatus

logger = logging.getLogger(__name__)

PROGRESS_EVENT = "progress"
MAX_ERROR_LENGTH = 2000
INTERNAL_ERROR_MESSAGE = "An unexpected internal error occurred"

type TaskResult = dict[str, Any] | None
type Task[C: WorkflowContext] = Callable[[C], TaskResult | Awaitable[TaskResult]]
type SessionFactory = Callable[[], Session]


# --------------------------------------------------
# Step configuration
# --------------------------------------------------

@dataclass(frozen=True)
class RetryPolicy:
    """How the executor retries RetryableTaskError for a single step.

    `max_attempts` counts the first try: max_attempts=3 means 1 + 2 retries.
    """

    max_attempts: int = 1
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    jitter: bool = True
    retry_on_timeout: bool = False

    def __post_init__(self):
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")

    def delay_for(self, attempt: int) -> float:
        """Backoff before the retry that follows `attempt` (1-based)."""
        delay = min(
            self.backoff_max_seconds,
            self.backoff_base_seconds * 2 ** (attempt - 1),
        )

        if self.jitter:
            # "Equal jitter": keep at least half the delay, randomize the rest
            delay = delay / 2 + random.uniform(0, delay / 2)

        return delay


@dataclass(frozen=True)
class StepDefinition[C: WorkflowContext]:
    """Declarative description of one workflow step.

    The runner holds an ordered list of these; the executor runs them.
    """

    name: str
    task: Task[C]
    description: str = ""
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    timeout_seconds: float | None = None


# --------------------------------------------------
# Public API
# --------------------------------------------------

async def execute_step[C: WorkflowContext](
    step: StepDefinition[C],
    context: C,
    *,
    session_factory: SessionFactory = SessionLocal,
) -> TaskResult:
    """Run `step.task` against `context` with full bookkeeping.

    Returns the task's summary dict (or None) on success.

    Raises:
        StepFailedError: the step failed for good; inspect `.cause`.
        JobNotRunnableError / JobNotFoundError: the job can't run steps.
    """
    job_id = context.job_id
    local_attempt = 0

    while True:
        local_attempt += 1

        db_attempt = await asyncio.to_thread(
            _mark_running, session_factory, job_id, step
        )

        started = time.perf_counter()

        try:
            summary = await _run_task(step, context)

        except asyncio.CancelledError:
            # The worker is shutting down. Record it synchronously (we
            # can't await anymore) and let cancellation propagate.
            _mark_failed(
                session_factory, job_id, step.name, db_attempt,
                internal_error="Step execution was cancelled",
                public_error="Step execution was cancelled",
                duration_ms=_elapsed_ms(started),
            )
            raise

        except Exception as exc:
            duration_ms = _elapsed_ms(started)
            public_error, internal_error = describe_error(exc)

            if (
                _is_retryable(exc, step.retry)
                and local_attempt < step.retry.max_attempts
            ):
                delay = step.retry.delay_for(local_attempt)

                logger.warning(
                    "Job %s step %s attempt %d failed, retrying in %.2fs: %s",
                    job_id, step.name, db_attempt, delay, internal_error,
                )

                await asyncio.to_thread(
                    _mark_retrying, session_factory, job_id, step.name,
                    db_attempt, public_error, internal_error, delay,
                    duration_ms,
                )
                await asyncio.sleep(delay)
                continue

            if isinstance(exc, TaskError):
                logger.info(
                    "Job %s step %s failed: %s", job_id, step.name, internal_error
                )
            else:
                logger.exception(
                    "Job %s step %s raised an unexpected error", job_id, step.name
                )

            await asyncio.to_thread(
                _mark_failed, session_factory, job_id, step.name, db_attempt,
                internal_error=internal_error,
                public_error=public_error,
                duration_ms=duration_ms,
            )

            raise StepFailedError(step.name, local_attempt, exc) from exc

        await asyncio.to_thread(
            _mark_completed, session_factory, job_id, step.name, db_attempt,
            summary, _elapsed_ms(started),
        )

        return summary


# --------------------------------------------------
# Task invocation
# --------------------------------------------------

async def _run_task(step: StepDefinition, context: WorkflowContext) -> TaskResult:
    awaitable = _invoke(step.task, context)

    if step.timeout_seconds is not None:
        try:
            result = await asyncio.wait_for(awaitable, step.timeout_seconds)
        except TimeoutError as exc:
            raise StepTimeoutError(
                f"Step '{step.name}' timed out after {step.timeout_seconds}s"
            ) from exc
    else:
        result = await awaitable

    if result is not None and not isinstance(result, dict):
        raise TypeError(
            f"Task for step '{step.name}' must return a dict or None, "
            f"got {type(result).__name__}"
        )

    return result


async def _invoke(task: Task, context: WorkflowContext) -> TaskResult:
    """Call async tasks directly; push sync tasks onto a worker thread so
    blocking I/O (DB queries, SDK calls) doesn't stall the event loop.

    Note: on timeout a sync task's thread keeps running until it finishes;
    Python cannot kill threads. Blocking tasks should also set their own
    driver-level timeouts (e.g. the DB executor).
    """
    if inspect.iscoroutinefunction(task):
        return await task(context)

    result = await asyncio.to_thread(task, context)

    if inspect.isawaitable(result):
        result = await result

    return result


# --------------------------------------------------
# Error classification
# --------------------------------------------------

def _is_retryable(exc: Exception, policy: RetryPolicy) -> bool:
    if isinstance(exc, StepTimeoutError):
        return policy.retry_on_timeout

    return isinstance(exc, RetryableTaskError)


def describe_error(exc: Exception) -> tuple[str, str]:
    """Return (public message for events, internal message for the DB)."""
    if isinstance(exc, TaskError):
        public = exc.message
        internal = exc.message
        if exc.details:
            internal = f"{exc.message} | details={exc.details}"
    else:
        # Unexpected errors may contain paths, SQL, credentials... keep
        # them out of the event stream that goes to the browser.
        public = INTERNAL_ERROR_MESSAGE
        internal = f"{type(exc).__name__}: {exc}"

    return public[:MAX_ERROR_LENGTH], internal[:MAX_ERROR_LENGTH]


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


# --------------------------------------------------
# Persistence (each call = one short transaction)
# --------------------------------------------------

def _load_step(db: Session, job_id: str, step_name: str) -> QueryJobStep:
    step = db.scalar(
        select(QueryJobStep).where(
            QueryJobStep.job_id == job_id,
            QueryJobStep.step_name == step_name,
        )
    )

    if step is None:
        raise WorkflowError(f"Job {job_id} has no step named '{step_name}'")

    return step


def _mark_running(
    session_factory: SessionFactory,
    job_id: str,
    step: StepDefinition,
) -> int:
    with session_factory() as db:
        job = db.get(QueryJob, job_id)

        if job is None:
            raise JobNotFoundError(job_id)

        if job.status != JobStatus.RUNNING:
            raise JobNotRunnableError(job_id, job.status)

        row = _load_step(db, job_id, step.name)
        row.status = StepStatus.RUNNING
        row.attempt += 1
        row.started_at = utc_now()
        row.completed_at = None
        row.error_message = None

        create_event(db, job_id, PROGRESS_EVENT, {
            "step": step.name,
            "status": StepStatus.RUNNING,
            "attempt": row.attempt,
            "message": step.description or f"Running {step.name}",
        })

        db.commit()
        return row.attempt


def _mark_retrying(
    session_factory: SessionFactory,
    job_id: str,
    step_name: str,
    attempt: int,
    public_error: str,
    internal_error: str,
    retry_in_seconds: float,
    duration_ms: float,
) -> None:
    with session_factory() as db:
        row = _load_step(db, job_id, step_name)
        row.status = StepStatus.RETRYING
        row.error_message = internal_error

        create_event(db, job_id, PROGRESS_EVENT, {
            "step": step_name,
            "status": StepStatus.RETRYING,
            "attempt": attempt,
            "error": public_error,
            "retry_in_seconds": round(retry_in_seconds, 2),
            "duration_ms": duration_ms,
            "message": f"Attempt {attempt} failed, retrying",
        })

        db.commit()


def _mark_failed(
    session_factory: SessionFactory,
    job_id: str,
    step_name: str,
    attempt: int,
    *,
    internal_error: str,
    public_error: str,
    duration_ms: float,
) -> None:
    with session_factory() as db:
        row = _load_step(db, job_id, step_name)
        row.status = StepStatus.FAILED
        row.completed_at = utc_now()
        row.error_message = internal_error

        create_event(db, job_id, PROGRESS_EVENT, {
            "step": step_name,
            "status": StepStatus.FAILED,
            "attempt": attempt,
            "error": public_error,
            "duration_ms": duration_ms,
            "message": f"Step {step_name} failed",
        })

        db.commit()


def _mark_completed(
    session_factory: SessionFactory,
    job_id: str,
    step_name: str,
    attempt: int,
    summary: TaskResult,
    duration_ms: float,
) -> None:
    with session_factory() as db:
        row = _load_step(db, job_id, step_name)
        row.status = StepStatus.COMPLETED
        row.completed_at = utc_now()
        row.error_message = None

        payload: dict[str, Any] = {
            "step": step_name,
            "status": StepStatus.COMPLETED,
            "attempt": attempt,
            "duration_ms": duration_ms,
            "message": f"Step {step_name} completed",
        }

        if summary:
            payload["summary"] = summary

        create_event(db, job_id, PROGRESS_EVENT, payload)

        db.commit()
