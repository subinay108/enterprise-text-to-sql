import { useEffect, useEffectEvent, useState } from 'react'

import { cancelJob } from '../api/client'
import { isTerminal } from '../api/types'
import { useJob, useJobStream } from '../jobs/hooks'
import type { TimelineState } from '../jobs/timeline'
import { elapsedMs, formatDuration } from '../lib/format'
import { AlertIcon } from './Icons'
import { ResultsPanel } from './ResultsPanel'
import { SqlPanel } from './SqlPanel'
import { StatusBadge } from './StatusBadge'
import { StepTimeline } from './StepTimeline'

interface Props {
  jobId: string
  /** Called once when the job reaches a final state. */
  onFinished: () => void
}

/** Mount with key={jobId}: all state belongs to one job. */
export function JobView({ jobId, onFinished }: Props) {
  const { timeline, connection } = useJobStream(jobId)
  const finished = timeline.jobStatus !== null && isTerminal(timeline.jobStatus)

  // Re-fetch job details when the job finishes (final SQL, timestamps)
  const { data: job, error: jobError } = useJob(jobId, finished)

  const notifyFinished = useEffectEvent(onFinished)
  useEffect(() => {
    if (finished) notifyFinished()
  }, [finished])

  const [cancelError, setCancelError] = useState<string | null>(null)

  if (jobError && !job) {
    return (
      <section className="panel">
        <p className="panel-error">{jobError}</p>
      </section>
    )
  }

  const status = timeline.jobStatus ?? job?.status ?? 'QUEUED'
  const sql = currentSql(timeline)
  const duration = job && finished ? elapsedMs(job.started_at ?? job.created_at, job.completed_at) : null

  async function cancel() {
    setCancelError(null)
    try {
      await cancelJob(jobId)
    } catch (err) {
      setCancelError(err instanceof Error ? err.message : 'Could not cancel the job')
    }
  }

  return (
    <article className="job" aria-live="polite" aria-busy={!finished}>
      <header className="job-header">
        <h1 className="job-question">{job?.question ?? '…'}</h1>
        <div className="job-meta">
          <StatusBadge status={status} />
          {duration !== null && <span className="job-duration">{formatDuration(duration)}</span>}
          {connection === 'reconnecting' && !finished && (
            <span className="job-connection">Reconnecting…</span>
          )}
          {status === 'QUEUED' && (
            <button type="button" className="button button-ghost" onClick={() => void cancel()}>
              Cancel
            </button>
          )}
        </div>
        {cancelError && <p className="ask-error">{cancelError}</p>}
      </header>

      {status === 'FAILED' && (
        <section className="panel panel-danger" role="alert">
          <p className="failure">
            <AlertIcon />
            <span>
              <strong>
                {timeline.failedStep
                  ? `Stopped at “${stepLabel(timeline, timeline.failedStep)}”`
                  : 'The job failed'}
              </strong>
              <span className="failure-message">{timeline.error ?? job?.error_message}</span>
            </span>
          </p>
        </section>
      )}

      <StepTimeline steps={timeline.steps} corrections={timeline.corrections} />

      {sql && (
        <SqlPanel
          sql={sql.text}
          explanation={sql.explanation}
          validated={sql.validated}
          finished={finished}
        />
      )}

      {status === 'COMPLETED' && <ResultsPanel jobId={jobId} />}
    </article>
  )
}

/** The best SQL available so far: validated (with row cap) if we have it. */
function currentSql(timeline: TimelineState) {
  const byName = Object.fromEntries(timeline.steps.map((s) => [s.name, s]))
  const generation = byName.sql_generation
  const security = byName.security_validation

  // Only show SQL from the current attempt, not one a correction rejected
  if (generation?.status !== 'COMPLETED' || !generation.summary?.sql) return null

  const validated = security?.status === 'COMPLETED' ? security.summary?.validated_sql : null

  return {
    text: String(validated ?? generation.summary.sql),
    explanation: generation.summary.explanation as string | undefined,
    validated: Boolean(validated),
  }
}

function stepLabel(timeline: TimelineState, name: string): string {
  return timeline.steps.find((s) => s.name === name)?.label ?? name
}
