import type { Job, JobEvent, JobList, JobResults } from './types'

const BASE = '/api/query-jobs'

export class ApiError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response

  try {
    response = await fetch(path, {
      ...init,
      headers: { Accept: 'application/json', ...init?.headers },
    })
  } catch {
    throw new ApiError(0, 'Cannot reach the server. Is the backend running?')
  }

  if (!response.ok) {
    throw new ApiError(response.status, await errorMessage(response))
  }

  return (await response.json()) as T
}

async function errorMessage(response: Response): Promise<string> {
  try {
    const body = await response.json()
    const detail = body?.detail

    if (typeof detail === 'string') return detail
    // FastAPI validation errors: [{ loc, msg, type }, ...]
    if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg)
  } catch {
    // not JSON
  }
  return `Request failed (${response.status})`
}

export function createJob(question: string): Promise<Job> {
  return request<Job>(BASE, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      // A fresh key per submission; retries of the same request reuse it
      'Idempotency-Key': crypto.randomUUID(),
    },
    body: JSON.stringify({ question }),
  })
}

export function getJob(jobId: string): Promise<Job> {
  return request<Job>(`${BASE}/${encodeURIComponent(jobId)}`)
}

export function listJobs(limit = 20): Promise<JobList> {
  return request<JobList>(`${BASE}?limit=${limit}`)
}

export function cancelJob(jobId: string): Promise<{ status: string }> {
  return request(`${BASE}/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' })
}

export function getResults(jobId: string, page: number, pageSize: number): Promise<JobResults> {
  const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
  return request<JobResults>(`${BASE}/${encodeURIComponent(jobId)}/results?${params}`)
}

export function eventsUrl(jobId: string): string {
  return `${BASE}/${encodeURIComponent(jobId)}/events`
}

export function csvUrl(jobId: string): string {
  return `${BASE}/${encodeURIComponent(jobId)}/results.csv`
}

export type { JobEvent }
