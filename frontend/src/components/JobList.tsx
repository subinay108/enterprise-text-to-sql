import { useJobList } from '../jobs/hooks'
import { formatRelativeTime } from '../lib/format'
import { StatusDot } from './StatusBadge'

interface Props {
  selectedId: string | null
  onSelect: (jobId: string) => void
  version: number
}

export function JobList({ selectedId, onSelect, version }: Props) {
  const { data: jobs, error, loading } = useJobList(version)

  if (error && !jobs) {
    return <p className="sidebar-note sidebar-error">{error}</p>
  }

  if (loading && !jobs) {
    return <p className="sidebar-note">Loading history…</p>
  }

  if (!jobs?.length) {
    return <p className="sidebar-note">Your questions will appear here.</p>
  }

  return (
    <nav aria-label="Recent questions">
      <ul className="job-list">
        {jobs.map((job) => (
          <li key={job.job_id}>
            <button
              type="button"
              className="job-item"
              aria-current={job.job_id === selectedId ? 'page' : undefined}
              onClick={() => onSelect(job.job_id)}
            >
              <StatusDot status={job.status} />
              <span className="job-item-text">
                <span className="job-item-question">{job.question}</span>
                <span className="job-item-time">{formatRelativeTime(job.created_at)}</span>
              </span>
            </button>
          </li>
        ))}
      </ul>
    </nav>
  )
}
