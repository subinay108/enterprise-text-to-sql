import type { ColumnType } from '../api/types'

const integerFormat = new Intl.NumberFormat()
const numberFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })

export interface FormattedCell {
  text: string
  muted?: boolean
}

/** Render a result value for the table, using the column's inferred type. */
export function formatCell(value: unknown, type: ColumnType): FormattedCell {
  if (value === null || value === undefined) return { text: 'NULL', muted: true }

  if (typeof value === 'object') {
    if ('$base64' in value) return { text: 'binary', muted: true }
    return { text: JSON.stringify(value) }
  }

  if (typeof value === 'number') {
    // IDs and years read badly with grouping separators (1,234 / 2,024)
    if (type === 'integer' && Number.isInteger(value) && Math.abs(value) < 10000) {
      return { text: String(value) }
    }
    return { text: Number.isInteger(value) ? integerFormat.format(value) : numberFormat.format(value) }
  }

  return { text: String(value) }
}

export function isNumericColumn(type: ColumnType): boolean {
  return type === 'integer' || type === 'number'
}

/** "1.2 s", "340 ms" */
export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return ''
  if (ms < 1) return '<1 ms'
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`
  const minutes = Math.floor(ms / 60_000)
  const seconds = Math.round((ms % 60_000) / 1000)
  return `${minutes} min ${seconds} s`
}

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })

/** "just now", "5 minutes ago", "yesterday", then a date. */
export function formatRelativeTime(iso: string, now: Date = new Date()): string {
  const then = new Date(iso)
  const seconds = Math.round((then.getTime() - now.getTime()) / 1000)
  const abs = Math.abs(seconds)

  if (Number.isNaN(seconds)) return ''
  if (abs < 45) return 'just now'
  if (abs < 3600) return relative.format(Math.round(seconds / 60), 'minute')
  if (abs < 86_400) return relative.format(Math.round(seconds / 3600), 'hour')
  if (abs < 7 * 86_400) return relative.format(Math.round(seconds / 86_400), 'day')
  return then.toLocaleDateString()
}

/** Elapsed time between two ISO timestamps, if both are present. */
export function elapsedMs(start: string | null, end: string | null): number | null {
  if (!start || !end) return null
  const ms = new Date(end).getTime() - new Date(start).getTime()
  return Number.isFinite(ms) && ms >= 0 ? ms : null
}
