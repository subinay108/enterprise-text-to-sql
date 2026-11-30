import type { StepState } from './timeline'

const integer = new Intl.NumberFormat()

/** One line describing what a step did (from its COMPLETED summary). */
export function stepDetail(step: StepState): string {
  const s = step.summary

  if (step.status !== 'COMPLETED' || !s) {
    if (step.status === 'RUNNING' && step.message) return step.message
    return step.description
  }

  switch (step.name) {
    case 'context_retrieval': {
      const tables = Array.isArray(s.tables) ? s.tables.length : 0
      return `${plural(tables, 'table')} · ${plural(Number(s.column_count ?? 0), 'column')}`
    }
    case 'sql_generation': {
      const parts = [s.model, s.tokens ? `${integer.format(Number(s.tokens))} tokens` : null]
      return parts.filter(Boolean).join(' · ') || 'SQL generated'
    }
    case 'syntax_validation':
      if (s.deferred_to) return 'Handed to the security check'
      return Array.isArray(s.tables) && s.tables.length
        ? `Valid · reads ${s.tables.join(', ')}`
        : 'Valid'
    case 'security_validation':
      return s.limit_enforced
        ? `Approved · row limit ${integer.format(Number(s.row_limit))} added`
        : 'Approved'
    case 'query_execution': {
      const rows = plural(Number(s.row_count ?? 0), 'row')
      return s.truncated ? `${rows} (truncated)` : rows
    }
    case 'result_processing':
      return Array.isArray(s.columns) ? plural(s.columns.length, 'column') : 'Ready'
    default:
      return step.description
  }
}

function plural(count: number, noun: string): string {
  return `${integer.format(count)} ${noun}${count === 1 ? '' : 's'}`
}
