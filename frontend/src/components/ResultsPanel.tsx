import { csvUrl } from '../api/client'
import { PAGE_SIZES, useResults } from '../jobs/hooks'
import { formatCell, formatDuration, isNumericColumn } from '../lib/format'
import { AlertIcon, DownloadIcon } from './Icons'

const integer = new Intl.NumberFormat()

export function ResultsPanel({ jobId }: { jobId: string }) {
  const results = useResults(jobId)
  const { data, error, loading, page, pageSize } = results

  if (error && !data) {
    return (
      <section className="panel">
        <p className="panel-error">{error}</p>
      </section>
    )
  }

  if (!data) {
    return (
      <section className="panel">
        <p className="panel-note">Loading results…</p>
      </section>
    )
  }

  const { columns, rows, pagination } = data
  const first = pagination.total_rows === 0 ? 0 : (page - 1) * pageSize + 1
  const last = Math.min(page * pageSize, pagination.total_rows)

  return (
    <section className="panel results" aria-label="Results" aria-busy={loading}>
      <div className="panel-header">
        <h2 className="panel-title">
          Results
          <span className="panel-subtitle">
            {integer.format(pagination.total_rows)} row{pagination.total_rows === 1 ? '' : 's'}
            {data.execution_ms !== null && ` · ${formatDuration(data.execution_ms)}`}
          </span>
        </h2>
        <a className="button button-ghost" href={csvUrl(jobId)} download>
          <DownloadIcon />
          CSV
        </a>
      </div>

      {data.truncated && (
        <p className="notice">
          <AlertIcon />
          Showing the first {integer.format(data.row_limit ?? pagination.total_rows)} rows.
          Ask a more specific question to see the rest.
        </p>
      )}

      {pagination.total_rows === 0 ? (
        <p className="panel-note">The query ran successfully but returned no rows.</p>
      ) : (
        <div className="table-wrap" tabIndex={0} aria-label="Result table, scrollable">
          <table className="table">
            <thead>
              <tr>
                {columns.map((column) => (
                  <th
                    key={column.key}
                    scope="col"
                    className={isNumericColumn(column.type) ? 'num' : undefined}
                    title={column.type}
                  >
                    {column.name}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={first + index}>
                  {columns.map((column) => {
                    const cell = formatCell(row[column.key], column.type)
                    const classes = [
                      isNumericColumn(column.type) ? 'num' : '',
                      cell.muted ? 'muted' : '',
                    ].join(' ').trim()

                    return (
                      <td key={column.key} className={classes || undefined}>
                        {cell.text}
                      </td>
                    )
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {pagination.total_rows > 0 && (
        <div className="pager">
          <span className="pager-range">
            {integer.format(first)}–{integer.format(last)} of {integer.format(pagination.total_rows)}
          </span>
          <label className="pager-size">
            Rows per page
            <select
              value={pageSize}
              onChange={(e) => results.setPageSize(Number(e.target.value))}
            >
              {PAGE_SIZES.map((size) => (
                <option key={size} value={size}>
                  {size}
                </option>
              ))}
            </select>
          </label>
          <div className="pager-buttons">
            <button
              type="button"
              className="button button-ghost"
              disabled={!pagination.has_previous || loading}
              onClick={() => results.setPage(page - 1)}
            >
              Previous
            </button>
            <button
              type="button"
              className="button button-ghost"
              disabled={!pagination.has_next || loading}
              onClick={() => results.setPage(page + 1)}
            >
              Next
            </button>
          </div>
        </div>
      )}
    </section>
  )
}
