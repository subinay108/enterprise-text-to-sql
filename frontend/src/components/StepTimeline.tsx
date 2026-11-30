import type { StepStatus } from '../api/types'
import { stepDetail } from '../jobs/stepDetail'
import type { Correction, StepState } from '../jobs/timeline'
import { formatDuration } from '../lib/format'
import { CheckIcon, DotIcon, RetryIcon, SkipIcon, SpinnerIcon, XIcon } from './Icons'

const STATUS_ICON: Record<StepStatus, () => React.JSX.Element> = {
  PENDING: () => <DotIcon />,
  RUNNING: () => <SpinnerIcon />,
  RETRYING: () => <RetryIcon />,
  COMPLETED: () => <CheckIcon />,
  FAILED: () => <XIcon />,
  SKIPPED: () => <SkipIcon />,
}

const STATUS_LABEL: Record<StepStatus, string> = {
  PENDING: 'Pending',
  RUNNING: 'Running',
  RETRYING: 'Retrying',
  COMPLETED: 'Completed',
  FAILED: 'Failed',
  SKIPPED: 'Skipped',
}

interface Props {
  steps: StepState[]
  corrections: Correction[]
}

export function StepTimeline({ steps, corrections }: Props) {
  const labels = Object.fromEntries(steps.map((s) => [s.name, s.label]))

  return (
    <section className="panel" aria-label="Progress">
      <ol className="timeline">
        {steps.map((step) => (
          <li key={step.name} className={`step step-${step.status.toLowerCase()}`}>
            <span className="step-icon" role="img" aria-label={STATUS_LABEL[step.status]}>
              {STATUS_ICON[step.status]()}
            </span>
            <div className="step-body">
              <div className="step-heading">
                <span className="step-label">{step.label}</span>
                {step.attempt > 1 && <span className="step-attempt">attempt {step.attempt}</span>}
                <span className="step-duration">
                  {step.status === 'COMPLETED' || step.status === 'FAILED'
                    ? formatDuration(step.durationMs)
                    : ''}
                </span>
              </div>
              <p className="step-detail">{stepDetail(step)}</p>
              {step.error && step.status !== 'PENDING' && (
                <p className="step-error">
                  {step.status === 'RETRYING' && step.retryInSeconds !== undefined
                    ? `Retrying in ${step.retryInSeconds}s — ${step.error}`
                    : step.error}
                </p>
              )}
            </div>
          </li>
        ))}
      </ol>

      {corrections.length > 0 && (
        <div className="corrections">
          <p className="corrections-title">
            SQL corrections ({corrections.length} of {corrections[0].max})
          </p>
          <ol className="corrections-list">
            {corrections.map((c) => (
              <li key={c.number}>
                <span className="corrections-where">
                  Rejected at {labels[c.failedStep] ?? c.failedStep}:
                </span>{' '}
                {c.error}
              </li>
            ))}
          </ol>
        </div>
      )}
    </section>
  )
}
