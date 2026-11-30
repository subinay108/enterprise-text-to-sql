import { describe, expect, it } from 'vitest'

import type { StepStatus } from '../api/types'
import { stepDetail } from './stepDetail'
import { STEP_DEFINITIONS, type StepState } from './timeline'

function step(name: string, status: StepStatus, summary?: Record<string, unknown>, message?: string): StepState {
  const definition = STEP_DEFINITIONS.find((d) => d.name === name)!
  return { ...definition, status, attempt: 1, summary, message }
}

describe('stepDetail', () => {
  it('describes pending steps', () => {
    expect(stepDetail(step('context_retrieval', 'PENDING'))).toBe('Inspect tables, columns and keys')
  })

  it('shows the live message while running', () => {
    expect(stepDetail(step('sql_generation', 'RUNNING', undefined, 'Generating SQL using LLM'))).toBe(
      'Generating SQL using LLM',
    )
  })

  it.each([
    ['context_retrieval', { tables: ['employees'], column_count: 12 }, '1 table · 12 columns'],
    ['sql_generation', { model: 'deepseek', tokens: 1646 }, `deepseek · ${(1646).toLocaleString()} tokens`],
    ['syntax_validation', { tables: ['employees'] }, 'Valid · reads employees'],
    ['syntax_validation', { deferred_to: 'security_validation' }, 'Handed to the security check'],
    ['security_validation', { limit_enforced: true, row_limit: 1000 }, `Approved · row limit ${(1000).toLocaleString()} added`],
    ['security_validation', { limit_enforced: false, row_limit: 3 }, 'Approved'],
    ['query_execution', { row_count: 1, truncated: false }, '1 row'],
    ['query_execution', { row_count: 1000, truncated: true }, `${(1000).toLocaleString()} rows (truncated)`],
    ['result_processing', { columns: [{}, {}, {}] }, '3 columns'],
  ])('%s %j -> %s', (name, summary, expected) => {
    expect(stepDetail(step(name, 'COMPLETED', summary))).toBe(expected)
  })
})
