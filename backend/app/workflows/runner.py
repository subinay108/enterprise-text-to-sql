"""
Workflow runner: executes a workflow definition for one job.

Responsibilities (the executor handles everything *inside* a step):
  * claim the job atomically (QUEUED -> RUNNING), so it never runs twice,
  * build the workflow context from the job,
  * run steps in order through the executor,
  * run the correction loop: when a step raises CorrectableTaskError,
    rewind to the producing step (e.g. sql_generation) with feedback,
  * mark the job COMPLETED or FAILED and skip steps that never ran,
  * never leave a job stuck in RUNNING, even if the engine itself crashes.

The runner is workflow-agnostic. Everything Text-to-SQL specific lives in
a WorkflowDefinition (see app/workflows/text_to_sql.py).
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database.connection import SessionLocal
from app.database.events import create_event
from app.database.models import QueryJob, QueryJobStep, utc_now
from app.workflows.context import WorkflowContext
from app.workflows.exceptions import (
    CorrectableTaskError,
    JobNotRunnableError,
    StepFailedError,
)
from app.workflows.executor import (
    INTERNAL_ERROR_MESSAGE,
    SessionFactory,
    StepDefinition,
    describe_error,
    execute_step,
)
from app.workflows.status import JobStatus, StepStatus

logger = logging.getLogger(__name__)


# --------------------------------------------------
# Workflow definition
# --------------------------------------------------

@dataclass(frozen=True)
class CorrectionPolicy[C: WorkflowContext]:
    """Rewind-and-retry loop driven by CorrectableTaskError.

    When a step at or after `restart_from` raises CorrectableTaskError,
    `prepare(context, error)` updates the context (e.g. appends feedback and
    clears stale outputs) and execution resumes at `restart_from`.

    `max_corrections` counts rewinds: 2 corrections = 3 total attempts.
    """

    restart_from: str
    max_corrections: int
    prepare: Callable[[C, CorrectableTaskError], None]
    message: str = "Retrying with feedback"


@dataclass(frozen=True)
class WorkflowDefinition[C: WorkflowContext]:
    name: str
    steps: tuple[StepDefinition[C], ...]

    # Builds the initial context from the job row.
    build_context: Callable[[QueryJob], C]

    correction: CorrectionPolicy[C] | None = None

    # Workflow outputs to copy onto the job row when the job finishes
    # (successfully or not), e.g. {"generated_sql": ...}.
    job_updates: Callable[[C], dict[str, Any]] | None = None

    def __post_init__(self):
        names = self.step_names

        if len(set(names)) != len(names):
            raise ValueError(f"Workflow '{self.name}' has duplicate step names")

        if self.correction and self.correction.restart_from not in names:
            raise ValueError(
                f"Correction restart step '{self.correction.restart_from}' "
                f"is not part of workflow '{self.name}'"
            )

    @property
    def step_names(self) -> list[str]:
        return [step.name for step in self.steps]

    def index_of(self, step_name: str) -> int:
        return self.step_names.index(step_name)


# --------------------------------------------------
# Public API
# --------------------------------------------------

async def run_workflow[C: WorkflowContext](
    definition: WorkflowDefinition[C],
    job_id: str,
    *,
    session_factory: SessionFactory = SessionLocal,
) -> JobStatus | None:
    """Run `definition` for `job_id` to completion.

    Returns the final job status, or None if the job could not be claimed
    (already running, finished or cancelled). Never raises: this is meant
    to be the top of a background task, where exceptions vanish.
    """
    try:
        context = await asyncio.to_thread(
            _claim_job, session_factory, definition, job_id
        )

        if context is None:
            logger.info("Job %s was not claimed (not QUEUED)", job_id)
            return None

        return await _run_steps(definition, context, session_factory)

    except JobNotRunnableError as exc:
        # The job left RUNNING under us (e.g. cancelled). Whoever changed
        # its status owns it now; don't overwrite.
        logger.info("Job %s stopped: %s", job_id, exc)
        return None

    except Exception:
        logger.exception("Workflow engine crashed for job %s", job_id)

        try:
            await asyncio.to_thread(
                _fail_job, session_factory, job_id,
                failed_step=None,
                public_error=INTERNAL_ERROR_MESSAGE,
                internal_error="Workflow engine error (see logs)",
                job_updates={},
            )
        except Exception:
            logger.exception("Could not mark job %s as FAILED", job_id)

        return JobStatus.FAILED


async def _run_steps[C: WorkflowContext](
    definition: WorkflowDefinition[C],
    context: C,
    session_factory: SessionFactory,
) -> JobStatus:
    job_id = context.job_id
    correction = definition.correction
    corrections_used = 0
    index = 0

    while index < len(definition.steps):
        step = definition.steps[index]

        try:
            await execute_step(step, context, session_factory=session_factory)

        except StepFailedError as err:
            cause = err.cause

            if _can_correct(definition, index, cause, corrections_used):
                corrections_used += 1
                correction.prepare(context, cause)

                await asyncio.to_thread(
                    _record_correction, session_factory, definition,
                    job_id, step.name, cause, corrections_used,
                )

                index = definition.index_of(correction.restart_from)
                continue

            public_error, internal_error = describe_error(cause)

            if isinstance(cause, CorrectableTaskError) and corrections_used:
                suffix = f" (gave up after {corrections_used} correction attempt(s))"
                public_error += suffix
                internal_error += suffix

            await asyncio.to_thread(
                _fail_job, session_factory, job_id,
                failed_step=step.name,
                public_error=public_error,
                internal_error=internal_error,
                job_updates=_job_updates(definition, context),
            )
            return JobStatus.FAILED

        index += 1

    await asyncio.to_thread(
        _complete_job, session_factory, job_id,
        _job_updates(definition, context),
    )
    return JobStatus.COMPLETED


def _can_correct(
    definition: WorkflowDefinition,
    failed_index: int,
    cause: BaseException,
    corrections_used: int,
) -> bool:
    correction = definition.correction

    return (
        correction is not None
        and isinstance(cause, CorrectableTaskError)
        # Can only rewind to a step at or before the one that failed
        and failed_index >= definition.index_of(correction.restart_from)
        and corrections_used < correction.max_corrections
    )


def _job_updates(definition: WorkflowDefinition, context) -> dict[str, Any]:
    if definition.job_updates is None:
        return {}

    try:
        return definition.job_updates(context)
    except Exception:
        # Losing a convenience column must not mask the real outcome
        logger.exception("job_updates hook failed for job %s", context.job_id)
        return {}


# --------------------------------------------------
# Persistence (each call = one short transaction)
# --------------------------------------------------

def _claim_job[C: WorkflowContext](
    session_factory: SessionFactory,
    definition: WorkflowDefinition[C],
    job_id: str,
) -> C | None:
    with session_factory() as db:
        # Conditional UPDATE is atomic: if two workers race, exactly one
        # sees rowcount == 1.
        result = db.execute(
            update(QueryJob)
            .where(QueryJob.id == job_id, QueryJob.status == JobStatus.QUEUED)
            .values(status=JobStatus.RUNNING, started_at=utc_now())
        )

        if result.rowcount != 1:
            db.rollback()
            return None

        job = db.get(QueryJob, job_id)
        context = definition.build_context(job)

        create_event(db, job_id, "job_started", {
            "status": JobStatus.RUNNING,
            "workflow": definition.name,
            "message": "Workflow started",
        })

        db.commit()
        return context


def _record_correction(
    session_factory: SessionFactory,
    definition: WorkflowDefinition,
    job_id: str,
    failed_step: str,
    cause: CorrectableTaskError,
    correction_number: int,
) -> None:
    correction = definition.correction
    restart_index = definition.index_of(correction.restart_from)
    steps_to_reset = definition.step_names[restart_index:]

    with session_factory() as db:
        # Steps that will run again go back to PENDING so the UI shows
        # them as upcoming. Attempt counters are kept as history.
        rows = db.scalars(
            select(QueryJobStep).where(
                QueryJobStep.job_id == job_id,
                QueryJobStep.step_name.in_(steps_to_reset),
            )
        ).all()

        for row in rows:
            row.status = StepStatus.PENDING
            row.completed_at = None

        create_event(db, job_id, "correction", {
            "failed_step": failed_step,
            "restart_from": correction.restart_from,
            "correction": correction_number,
            "max_corrections": correction.max_corrections,
            "error": cause.message,
            "message": correction.message,
        })

        db.commit()


def _complete_job(
    session_factory: SessionFactory,
    job_id: str,
    job_updates: dict[str, Any],
) -> None:
    with session_factory() as db:
        job = _load_running_job(db, job_id)

        for column, value in job_updates.items():
            setattr(job, column, value)

        job.status = JobStatus.COMPLETED
        job.completed_at = utc_now()
        job.error_message = None

        create_event(db, job_id, "completed", {
            "status": JobStatus.COMPLETED,
            "message": "Workflow completed successfully",
        })

        db.commit()


def _fail_job(
    session_factory: SessionFactory,
    job_id: str,
    *,
    failed_step: str | None,
    public_error: str,
    internal_error: str,
    job_updates: dict[str, Any],
) -> None:
    with session_factory() as db:
        job = _load_running_job(db, job_id)

        for column, value in job_updates.items():
            setattr(job, column, value)

        job.status = JobStatus.FAILED
        job.completed_at = utc_now()
        job.error_message = internal_error

        # Steps that never got to run (or were interrupted) are SKIPPED
        for step in job.steps:
            if step.status in (
                StepStatus.PENDING, StepStatus.RUNNING, StepStatus.RETRYING
            ):
                step.status = StepStatus.SKIPPED

        create_event(db, job_id, "failed", {
            "status": JobStatus.FAILED,
            "step": failed_step,
            "error": public_error,
            "message": "Workflow failed",
        })

        db.commit()


def _load_running_job(db: Session, job_id: str) -> QueryJob:
    job = db.get(QueryJob, job_id)

    if job is None or job.status != JobStatus.RUNNING:
        raise JobNotRunnableError(job_id, job.status if job else "MISSING")

    return job


# --------------------------------------------------
# Entry point for the Text-to-SQL workflow
# --------------------------------------------------

async def run_query_workflow(
    job_id: str,
    session_factory: SessionFactory = SessionLocal,
) -> JobStatus | None:
    """Background-task entry point used by the job API."""
    from app.workflows.text_to_sql import TEXT_TO_SQL_WORKFLOW

    return await run_workflow(
        TEXT_TO_SQL_WORKFLOW, job_id, session_factory=session_factory
    )


# --------------------------------------------------
# Startup recovery
# --------------------------------------------------

INTERRUPTED_MESSAGE = "Job was interrupted by a server restart"


def recover_interrupted_jobs(
    session_factory: SessionFactory = SessionLocal,
) -> list[str]:
    """Clean up after a restart. Call once at startup, before serving.

    BackgroundTasks live in process memory, so a restart loses them:
      * RUNNING jobs were mid-workflow -> mark FAILED (their partial state
        is gone; retrying blindly could re-run a query twice).
      * QUEUED jobs never started -> returned so the caller can re-launch
        them (the runner's atomic claim makes that safe).

    Assumes a single server process owns all jobs. With several worker
    processes, one worker's startup would fail another's live jobs; that
    is the point where we move to a real queue with leases/heartbeats.
    """
    with session_factory() as db:
        running = db.scalars(
            select(QueryJob).where(QueryJob.status == JobStatus.RUNNING)
        ).all()

        for job in running:
            job.status = JobStatus.FAILED
            job.completed_at = utc_now()
            job.error_message = INTERRUPTED_MESSAGE

            for step in job.steps:
                if step.status in (
                    StepStatus.PENDING, StepStatus.RUNNING, StepStatus.RETRYING
                ):
                    step.status = StepStatus.SKIPPED

            create_event(db, job.id, "failed", {
                "status": JobStatus.FAILED,
                "step": None,
                "error": INTERRUPTED_MESSAGE,
                "message": "Workflow failed",
            })

        queued_ids = list(db.scalars(
            select(QueryJob.id)
            .where(QueryJob.status == JobStatus.QUEUED)
            .order_by(QueryJob.created_at)
        ))

        db.commit()

    if running:
        logger.warning("Marked %d interrupted job(s) as FAILED", len(running))

    return queued_ids
