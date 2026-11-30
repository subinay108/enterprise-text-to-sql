import { useState } from 'react'

import { formatSql } from '../lib/sql'
import { CheckIcon, CopyIcon } from './Icons'

interface Props {
  sql: string
  explanation?: string | null
  validated: boolean
  /** The job is over: unvalidated SQL will never be validated now. */
  finished: boolean
}

export function SqlPanel({ sql, explanation, validated, finished }: Props) {
  const [copied, setCopied] = useState(false)

  async function copy() {
    try {
      await navigator.clipboard.writeText(sql)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      // Clipboard can be unavailable (permissions, insecure context)
    }
  }

  return (
    <section className="panel" aria-label="Generated SQL">
      <div className="panel-header">
        <h2 className="panel-title">
          SQL
          <span className="panel-subtitle">
            {validated ? 'validated' : finished ? 'not validated' : 'validating…'}
          </span>
        </h2>
        <button type="button" className="button button-ghost" onClick={() => void copy()}>
          {copied ? <CheckIcon /> : <CopyIcon />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre className="sql">
        <code>{formatSql(sql)}</code>
      </pre>
      {explanation && <p className="sql-explanation">{explanation}</p>}
    </section>
  )
}
