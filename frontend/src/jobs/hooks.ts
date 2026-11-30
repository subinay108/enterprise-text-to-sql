import { useEffect, useState } from 'react'

import { eventsUrl, getJob, getResults, listJobs } from '../api/client'
import type { Job, JobEvent, JobEventType, JobResults } from '../api/types'
import { JOB_EVENT_TYPES } from '../api/types'
import { applyEvent, initialTimeline, isFinalEvent, type TimelineState } from './timeline'

export type ConnectionState = 'connecting' | 'open' | 'reconnecting' | 'closed'

/**
 * Live job progress over Server-Sent Events.
 *
 * The stream replays the job's full history, then follows it live. The
 * browser reconnects by itself (resending Last-Event-ID) after network
 * drops. We close the stream ourselves after the final event: the server
 * ends it there, and EventSource would otherwise reconnect forever.
 *
 * Mount with `key={jobId}` so switching jobs starts from a clean state.
 */
export function useJobStream(jobId: string) {
  const [timeline, setTimeline] = useState<TimelineState>(initialTimeline)
  const [connection, setConnection] = useState<ConnectionState>('connecting')

  useEffect(() => {
    const source = new EventSource(eventsUrl(jobId))

    const onEvent = (raw: Event) => {
      const message = raw as MessageEvent<string>
      let payload: JobEvent['payload']

      try {
        payload = JSON.parse(message.data)
      } catch {
        return
      }

      const event: JobEvent = {
        id: Number(message.lastEventId || Number.NaN),
        event_type: message.type as JobEventType,
        payload,
      }

      setTimeline((state) => applyEvent(state, event))

      if (isFinalEvent(event)) {
        source.close()
        setConnection('closed')
      }
    }

    for (const type of JOB_EVENT_TYPES) {
      source.addEventListener(type, onEvent)
    }

    source.onopen = () => setConnection('open')
    source.onerror = () => {
      setConnection(source.readyState === EventSource.CLOSED ? 'closed' : 'reconnecting')
    }

    return () => source.close()
  }, [jobId])

  return { timeline, connection }
}

interface AsyncState<T> {
  data: T | null
  error: string | null
  loading: boolean
}

/** Job details; fetched again when `version` changes (e.g. job finished). */
export function useJob(jobId: string, version: unknown): AsyncState<Job> {
  const [state, setState] = useState<AsyncState<Job>>({ data: null, error: null, loading: true })

  useEffect(() => {
    let active = true

    getJob(jobId).then(
      (data) => active && setState({ data, error: null, loading: false }),
      (error: Error) => active && setState((s) => ({ ...s, error: error.message, loading: false })),
    )

    return () => {
      active = false
    }
  }, [jobId, version])

  return state
}

export function useJobList(version: number): AsyncState<Job[]> {
  const [state, setState] = useState<AsyncState<Job[]>>({ data: null, error: null, loading: true })

  useEffect(() => {
    let active = true

    listJobs(30).then(
      (list) => active && setState({ data: list.jobs, error: null, loading: false }),
      (error: Error) => active && setState((s) => ({ ...s, error: error.message, loading: false })),
    )

    return () => {
      active = false
    }
  }, [version])

  return state
}

export const PAGE_SIZES = [25, 50, 100] as const

/** One page of results; the previous page stays visible while loading. */
export function useResults(jobId: string) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState<number>(PAGE_SIZES[0])
  const [state, setState] = useState<{
    data: JobResults | null
    error: string | null
    // Which request the data/error belong to
    key: string | null
  }>({ data: null, error: null, key: null })

  const requestKey = `${jobId}:${page}:${pageSize}`

  useEffect(() => {
    let active = true

    getResults(jobId, page, pageSize).then(
      (data) => active && setState({ data, error: null, key: requestKey }),
      (error: Error) => active && setState((s) => ({ ...s, error: error.message, key: requestKey })),
    )

    return () => {
      active = false
    }
  }, [jobId, page, pageSize, requestKey])

  return {
    data: state.data,
    error: state.error,
    // Derived, not stored: loading until the current request has answered
    loading: state.key !== requestKey,
    page,
    pageSize,
    setPage,
    setPageSize: (size: number) => {
      setPageSize(size)
      setPage(1)
    },
  }
}
