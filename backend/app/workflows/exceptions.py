"""
Exception hierarchy for the workflow engine.

Tasks communicate *how* they failed by the exception type they raise.
The executor and runner use that type to decide what to do next:

    RetryableTaskError    -> executor retries the same step with backoff
                             (LLM rate limit / 5xx, DB connection dropped)
    CorrectableTaskError  -> step fails; the runner may re-run an upstream
                             step with feedback (invalid SQL, unknown column)
    FatalTaskError        -> stop the workflow immediately
                             (security violation)
    any other Exception   -> treated as fatal: an unexpected bug is never
                             retried blindly

Tasks only ever raise TaskError subclasses (or let unexpected errors
escape). Orchestration errors (StepFailedError, JobNotRunnableError) are
raised by the engine itself.
"""

from typing import Any


class WorkflowError(Exception):
    """Base class for every error raised by the workflow engine."""


# --------------------------------------------------
# Errors raised by tasks
# --------------------------------------------------

class TaskError(WorkflowError):
    """Base class for expected, classified task failures.

    `message` is safe to show to end users (it is published in progress
    events). Put anything internal in `details`.
    """

    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class RetryableTaskError(TaskError):
    """Transient failure; running the same step again may succeed."""


class CorrectableTaskError(TaskError):
    """The input produced by an earlier step is wrong.

    Re-running *this* step is pointless (validating the same bad SQL fails
    the same way). The runner can instead re-run the producing step and
    pass `feedback` to it.
    """

    def __init__(
        self,
        message: str,
        *,
        feedback: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, details=details)
        self.feedback = feedback or message


class FatalTaskError(TaskError):
    """Unrecoverable failure; the workflow must stop."""


class StepTimeoutError(TaskError):
    """The step exceeded its configured timeout."""


# --------------------------------------------------
# Errors raised by the engine
# --------------------------------------------------

class WorkflowStateError(WorkflowError):
    """A task's required input is missing from the context.

    This indicates a wiring bug (steps in the wrong order), not bad data.
    """


class JobNotFoundError(WorkflowError):
    def __init__(self, job_id: str):
        super().__init__(f"Job {job_id} not found")
        self.job_id = job_id


class JobNotRunnableError(WorkflowError):
    """The job is not RUNNING (e.g. it was cancelled), so no step may start."""

    def __init__(self, job_id: str, status: str):
        super().__init__(f"Job {job_id} is {status}, not RUNNING")
        self.job_id = job_id
        self.status = status


class StepFailedError(WorkflowError):
    """Raised by the executor once a step has failed for good.

    The original exception is available as `cause` so the runner can branch
    on its type (e.g. CorrectableTaskError -> regenerate SQL).
    """

    def __init__(self, step_name: str, attempts: int, cause: BaseException):
        super().__init__(
            f"Step '{step_name}' failed after {attempts} attempt(s): {cause}"
        )
        self.step_name = step_name
        self.attempts = attempts
        self.cause = cause
