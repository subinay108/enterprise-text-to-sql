import { describe, expect, it } from 'vitest'

import { elapsedMs, formatCell, formatDuration, formatRelativeTime } from './format'

describe('formatCell', () => {
  it('marks nulls as muted', () => {
    expect(formatCell(null, 'text')).toEqual({ text: 'NULL', muted: true })
  })

  it('keeps small integers (ids, years) ungrouped', () => {
    expect(formatCell(2024, 'integer').text).toBe('2024')
    expect(formatCell(42, 'integer').text).toBe('42')
  })

  it('groups large numbers and limits decimals', () => {
    expect(formatCell(1234567, 'integer').text).toBe(new Intl.NumberFormat().format(1234567))
    expect(formatCell(102950.123, 'number').text).toBe(
      new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(102950.12),
    )
  })

  it('shows binary values as a placeholder', () => {
    expect(formatCell({ $base64: 'AAE=' }, 'binary')).toEqual({ text: 'binary', muted: true })
  })

  it('passes text through', () => {
    expect(formatCell('Müller', 'text').text).toBe('Müller')
  })
})

describe('formatDuration', () => {
  it.each([
    [0.4, '<1 ms'],
    [340, '340 ms'],
    [1234, '1.2 s'],
    [125_000, '2 min 5 s'],
    [null, ''],
  ])('%s -> %s', (ms, expected) => {
    expect(formatDuration(ms)).toBe(expected)
  })
})

describe('formatRelativeTime', () => {
  const now = new Date('2026-11-30T18:00:00Z')

  it('says "just now" for recent times', () => {
    expect(formatRelativeTime('2026-11-30T17:59:40Z', now)).toBe('just now')
  })

  it('uses minutes and hours', () => {
    expect(formatRelativeTime('2026-11-30T17:55:00Z', now)).toBe(
      new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' }).format(-5, 'minute'),
    )
    expect(formatRelativeTime('2026-11-30T15:00:00Z', now)).toBe(
      new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' }).format(-3, 'hour'),
    )
  })

  it('reads backend timestamps as UTC', () => {
    // The backend sends explicit offsets; without them this would be local time
    expect(formatRelativeTime('2026-11-30T17:59:40+00:00', now)).toBe('just now')
  })
})

describe('elapsedMs', () => {
  it('measures between timestamps', () => {
    expect(elapsedMs('2026-11-30T18:00:00Z', '2026-11-30T18:00:02.5Z')).toBe(2500)
  })

  it('needs both ends', () => {
    expect(elapsedMs('2026-11-30T18:00:00Z', null)).toBeNull()
  })
})
