import type { JobStatus } from '../api/types'

const LABELS: Record<JobStatus, string> = {
  QUEUED: 'Queued',
  RUNNING: 'Running',
  COMPLETED: 'Completed',
  FAILED: 'Failed',
  CANCELLED: 'Cancelled',
}

export function StatusBadge({ status }: { status: JobStatus }) {
  return (
    <span className={`badge badge-${status.toLowerCase()}`}>
      {status === 'RUNNING' && <span className="badge-pulse" aria-hidden="true" />}
      {LABELS[status]}
    </span>
  )
}

export function StatusDot({ status }: { status: JobStatus }) {
  return (
    <span
      className={`status-dot status-dot-${status.toLowerCase()}`}
      role="img"
      aria-label={LABELS[status]}
    />
  )
}
