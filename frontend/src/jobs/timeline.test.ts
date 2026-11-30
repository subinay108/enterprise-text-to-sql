import { describe, expect, it } from 'vitest'

import type { JobEvent, JobEventPayload, JobEventType } from '../api/types'
import { applyEvent, buildTimeline, initialTimeline, isFinalEvent } from './timeline'

let nextId = 1

function ev(event_type: JobEventType, payload: JobEventPayload = {}, id = nextId++): JobEvent {
  return { id, event_type, payload }
}

function progress(step: string, status: string, extra: JobEventPayload = {}): JobEvent {
  return ev('progress', { step, status, attempt: 1, ...extra })
}

const STEPS = [
  'context_retrieval',
  'sql_generation',
  'syntax_validation',
  'security_validation',
  'query_execution',
  'result_processing',
]

function runSteps(names: string[]): JobEvent[] {
  return names.flatMap((name) => [
    progress(name, 'RUNNING'),
    progress(name, 'COMPLETED', { duration_ms: 12, summary: { ok: name } }),
  ])
}

describe('timeline', () => {
  it('starts with six pending steps', () => {
    const state = initialTimeline()
    expect(state.jobStatus).toBeNull()
    expect(state.steps.map((s) => s.name)).toEqual(STEPS)
    expect(state.steps.every((s) => s.status === 'PENDING' && s.attempt === 0)).toBe(true)
  })

  it('follows a successful run', () => {
    const state = buildTimeline([
      ev('job_created', { status: 'QUEUED' }),
      ev('job_started', { status: 'RUNNING' }),
      ...runSteps(STEPS),
      ev('completed', { status: 'COMPLETED' }),
    ])

    expect(state.jobStatus).toBe('COMPLETED')
    expect(state.steps.every((s) => s.status === 'COMPLETED')).toBe(true)
    expect(state.steps[1].durationMs).toBe(12)
    expect(state.steps[1].summary).toEqual({ ok: 'sql_generation' })
  })

  it('shows a step that is running', () => {
    const state = buildTimeline([
      ev('job_started'),
      progress('context_retrieval', 'RUNNING', { message: 'Retrieving database schema' }),
    ])

    expect(state.jobStatus).toBe('RUNNING')
    expect(state.steps[0].status).toBe('RUNNING')
    expect(state.steps[0].message).toBe('Retrieving database schema')
  })

  it('tracks transient retries within a step', () => {
    const events = [
      ev('job_started'),
      progress('sql_generation', 'RUNNING'),
      progress('sql_generation', 'RETRYING', { error: 'rate limited', retry_in_seconds: 2 }),
    ]

    let state = buildTimeline(events)
    expect(state.steps[1]).toMatchObject({ status: 'RETRYING', error: 'rate limited', retryInSeconds: 2 })

    state = applyEvent(state, progress('sql_generation', 'RUNNING', { attempt: 2 }))
    expect(state.steps[1]).toMatchObject({ status: 'RUNNING', attempt: 2, error: undefined })
  })

  it('rewinds steps during the SQL correction loop', () => {
    const state = buildTimeline([
      ev('job_started'),
      ...runSteps(['context_retrieval', 'sql_generation']),
      progress('syntax_validation', 'RUNNING'),
      progress('syntax_validation', 'FAILED', { error: "Column 'emial' does not exist" }),
      ev('correction', {
        failed_step: 'syntax_validation',
        restart_from: 'sql_generation',
        correction: 1,
        max_corrections: 2,
        error: "Column 'emial' does not exist",
      }),
    ])

    expect(state.corrections).toEqual([
      {
        number: 1,
        max: 2,
        failedStep: 'syntax_validation',
        restartFrom: 'sql_generation',
        error: "Column 'emial' does not exist",
      },
    ])
    // Schema is kept; everything from SQL generation on runs again
    expect(state.steps[0].status).toBe('COMPLETED')
    expect(state.steps.slice(1).every((s) => s.status === 'PENDING')).toBe(true)
    expect(state.steps[2].error).toBeUndefined()
    expect(state.steps[1].attempt).toBe(1) // attempt history kept
  })

  it('marks unfinished steps as skipped when the job fails', () => {
    const state = buildTimeline([
      ev('job_started'),
      ...runSteps(['context_retrieval', 'sql_generation', 'syntax_validation']),
      progress('security_validation', 'RUNNING'),
      progress('security_validation', 'FAILED', { error: 'Only read-only SELECT queries are allowed' }),
      ev('failed', {
        status: 'FAILED',
        step: 'security_validation',
        error: 'Only read-only SELECT queries are allowed',
      }),
    ])

    expect(state.jobStatus).toBe('FAILED')
    expect(state.error).toBe('Only read-only SELECT queries are allowed')
    expect(state.failedStep).toBe('security_validation')
    expect(state.steps.map((s) => s.status)).toEqual([
      'COMPLETED', 'COMPLETED', 'COMPLETED', 'FAILED', 'SKIPPED', 'SKIPPED',
    ])
  })

  it('handles a failure with no failed step (e.g. server restart)', () => {
    const state = buildTimeline([
      ev('job_started'),
      progress('context_retrieval', 'RUNNING'),
      ev('failed', { step: null, error: 'Job was interrupted by a server restart' }),
    ])

    expect(state.failedStep).toBeNull()
    expect(state.steps[0].status).toBe('SKIPPED')
  })

  it('skips all steps when a queued job is cancelled', () => {
    const state = buildTimeline([ev('job_created'), ev('cancelled', { status: 'CANCELLED' })])

    expect(state.jobStatus).toBe('CANCELLED')
    expect(state.steps.every((s) => s.status === 'SKIPPED')).toBe(true)
  })

  it('ignores events it has already applied', () => {
    const started = ev('job_started', {}, 100)
    const running = progress('context_retrieval', 'RUNNING')
    const state = buildTimeline([started, running])

    expect(applyEvent(state, started)).toBe(state)
    expect(applyEvent(state, { ...running })).toBe(state)
  })

  it('applies events without an id (e.g. "job not found")', () => {
    const state = applyEvent(initialTimeline(), {
      id: Number.NaN,
      event_type: 'failed',
      payload: { message: 'Job not found' },
    })

    expect(state.jobStatus).toBe('FAILED')
    expect(state.error).toBe('Job not found')
    expect(state.lastEventId).toBe(0)
  })

  it('shows unknown steps instead of dropping them', () => {
    const state = buildTimeline([progress('future_step', 'RUNNING')])
    expect(state.steps.at(-1)).toMatchObject({ name: 'future_step', label: 'future_step', status: 'RUNNING' })
  })

  it('recognizes the events that end the stream', () => {
    expect(isFinalEvent(ev('completed'))).toBe(true)
    expect(isFinalEvent(ev('failed'))).toBe(true)
    expect(isFinalEvent(ev('cancelled'))).toBe(true)
    expect(isFinalEvent(ev('progress'))).toBe(false)
    expect(isFinalEvent(ev('correction'))).toBe(false)
  })
})
