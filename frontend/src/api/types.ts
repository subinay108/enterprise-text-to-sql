// Shapes returned by the FastAPI backend (backend/app/api/routes/jobs.py).

export type JobStatus = 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'CANCELLED'

export type StepStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'RETRYING'
  | 'COMPLETED'
  | 'FAILED'
  | 'SKIPPED'

export const TERMINAL_JOB_STATUSES: readonly JobStatus[] = ['COMPLETED', 'FAILED', 'CANCELLED']

export function isTerminal(status: JobStatus): boolean {
  return TERMINAL_JOB_STATUSES.includes(status)
}

export interface Job {
  job_id: string
  question: string
  status: JobStatus
  generated_sql: string | null
  error_message: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
}

export interface JobList {
  jobs: Job[]
  limit: number
  offset: number
}

export interface JobStep {
  id: string
  step_name: string
  step_order: number
  status: StepStatus
  attempt: number
  started_at: string | null
  completed_at: string | null
  error_message: string | null
}

// ---- Events (SSE stream and /events/history) ----

export type JobEventType =
  | 'job_created'
  | 'job_started'
  | 'progress'
  | 'correction'
  | 'completed'
  | 'failed'
  | 'cancelled'

export const JOB_EVENT_TYPES: readonly JobEventType[] = [
  'job_created',
  'job_started',
  'progress',
  'correction',
  'completed',
  'failed',
  'cancelled',
]

export interface JobEventPayload {
  status?: string
  message?: string
  // progress
  step?: string | null
  attempt?: number
  duration_ms?: number
  error?: string
  retry_in_seconds?: number
  summary?: Record<string, unknown>
  // correction
  failed_step?: string
  restart_from?: string
  correction?: number
  max_corrections?: number
  [key: string]: unknown
}

export interface JobEvent {
  id: number
  event_type: JobEventType
  payload: JobEventPayload
}

// ---- Results ----

export type ColumnType =
  | 'integer'
  | 'number'
  | 'text'
  | 'date'
  | 'datetime'
  | 'binary'
  | 'mixed'
  | 'empty'

export interface ResultColumn {
  name: string
  key: string
  type: ColumnType
}

export interface Pagination {
  page: number
  page_size: number
  total_rows: number
  total_pages: number
  has_next: boolean
  has_previous: boolean
}

export interface JobResults {
  job_id: string
  question: string
  sql: string | null
  explanation: string | null
  columns: ResultColumn[]
  rows: Record<string, unknown>[]
  pagination: Pagination
  truncated: boolean
  row_limit: number | null
  execution_ms: number | null
}
