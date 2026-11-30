/**
 * Job timeline: folds the job's event stream into the state the UI shows.
 *
 * The SSE endpoint replays a job's whole history before streaming live
 * events, so this one pure function is the single source of truth for
 * step progress, retries, the SQL correction loop and failures — for a
 * job that's running now or one that finished last week.
 */
import type { JobEvent, JobStatus, StepStatus } from '../api/types'

export interface StepDefinition {
  name: string
  label: string
  description: string
}

// Mirrors the backend workflow order (backend/app/workflows/text_to_sql.py)
export const STEP_DEFINITIONS: readonly StepDefinition[] = [
  { name: 'context_retrieval', label: 'Read schema', description: 'Inspect tables, columns and keys' },
  { name: 'sql_generation', label: 'Generate SQL', description: 'Ask the LLM to write the query' },
  { name: 'syntax_validation', label: 'Check syntax', description: 'Parse and verify tables, columns, functions' },
  { name: 'security_validation', label: 'Security check', description: 'Read-only, allowed tables, row limit' },
  { name: 'query_execution', label: 'Run query', description: 'Execute against the database' },
  { name: 'result_processing', label: 'Prepare results', description: 'Format records for display and export' },
]

export interface StepState {
  name: string
  label: string
  description: string
  status: StepStatus
  attempt: number
  message?: string
  error?: string
  durationMs?: number
  retryInSeconds?: number
  summary?: Record<string, unknown>
}

export interface Correction {
  number: number
  max: number
  failedStep: string
  restartFrom: string
  error: string
}

export interface TimelineState {
  lastEventId: number
  jobStatus: JobStatus | null
  steps: StepState[]
  corrections: Correction[]
  error?: string
  failedStep?: string | null
}

export function initialTimeline(): TimelineState {
  return {
    lastEventId: 0,
    jobStatus: null,
    steps: STEP_DEFINITIONS.map((definition) => ({
      ...definition,
      status: 'PENDING',
      attempt: 0,
    })),
    corrections: [],
  }
}

const UNFINISHED: readonly StepStatus[] = ['PENDING', 'RUNNING', 'RETRYING']

export function applyEvent(state: TimelineState, event: JobEvent): TimelineState {
  // Replays and reconnects can repeat events; apply each one once
  if (Number.isFinite(event.id) && event.id > 0 && event.id <= state.lastEventId) {
    return state
  }

  const next: TimelineState = {
    ...state,
    lastEventId: Number.isFinite(event.id) && event.id > 0 ? event.id : state.lastEventId,
  }
  const payload = event.payload

  switch (event.event_type) {
    case 'job_created':
      return { ...next, jobStatus: 'QUEUED' }

    case 'job_started':
      return { ...next, jobStatus: 'RUNNING' }

    case 'progress':
      return applyProgress(next, event)

    case 'correction': {
      const restartFrom = String(payload.restart_from ?? '')
      const restartIndex = next.steps.findIndex((s) => s.name === restartFrom)

      return {
        ...next,
        corrections: [
          ...next.corrections,
          {
            number: Number(payload.correction ?? next.corrections.length + 1),
            max: Number(payload.max_corrections ?? 0),
            failedStep: String(payload.failed_step ?? ''),
            restartFrom,
            error: String(payload.error ?? ''),
          },
        ],
        // Steps from the restart point run again: show them as upcoming,
        // keeping attempt counts as history
        steps: next.steps.map((step, index) =>
          restartIndex >= 0 && index >= restartIndex
            ? { ...step, status: 'PENDING', error: undefined, message: undefined, retryInSeconds: undefined }
            : step,
        ),
      }
    }

    case 'completed':
      return { ...next, jobStatus: 'COMPLETED' }

    case 'failed':
      return {
        ...next,
        jobStatus: 'FAILED',
        error: String(payload.error ?? payload.message ?? 'The job failed'),
        failedStep: (payload.step as string | null | undefined) ?? null,
        steps: next.steps.map((step) =>
          UNFINISHED.includes(step.status) ? { ...step, status: 'SKIPPED' } : step,
        ),
      }

    case 'cancelled':
      return {
        ...next,
        jobStatus: 'CANCELLED',
        steps: next.steps.map((step) =>
          UNFINISHED.includes(step.status) ? { ...step, status: 'SKIPPED' } : step,
        ),
      }

    default:
      return next
  }
}

function applyProgress(state: TimelineState, event: JobEvent): TimelineState {
  const payload = event.payload
  const name = payload.step

  if (!name) return state

  const status = payload.status as StepStatus
  const steps = state.steps.some((s) => s.name === name)
    ? state.steps
    : // A step the UI doesn't know yet: show it rather than drop it
      [...state.steps, { name, label: name, description: '', status: 'PENDING' as StepStatus, attempt: 0 }]

  return {
    ...state,
    jobStatus: state.jobStatus ?? 'RUNNING',
    steps: steps.map((step) => {
      if (step.name !== name) return step

      const updated: StepState = {
        ...step,
        status,
        attempt: payload.attempt ?? step.attempt,
        message: payload.message,
      }

      switch (status) {
        case 'RUNNING':
          return { ...updated, error: undefined, retryInSeconds: undefined, durationMs: undefined }
        case 'RETRYING':
          return { ...updated, error: payload.error, retryInSeconds: payload.retry_in_seconds }
        case 'COMPLETED':
          return {
            ...updated,
            error: undefined,
            retryInSeconds: undefined,
            durationMs: payload.duration_ms,
            summary: payload.summary,
          }
        case 'FAILED':
          return { ...updated, error: payload.error, durationMs: payload.duration_ms }
        default:
          return updated
      }
    }),
  }
}

export function buildTimeline(events: readonly JobEvent[]): TimelineState {
  return events.reduce(applyEvent, initialTimeline())
}

/** Events after which the server closes the stream for good. */
export function isFinalEvent(event: JobEvent): boolean {
  return (
    event.event_type === 'completed' ||
    event.event_type === 'failed' ||
    event.event_type === 'cancelled'
  )
}
