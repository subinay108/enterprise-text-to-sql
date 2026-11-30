import { describe, expect, it } from 'vitest'

import { formatSql } from './sql'

describe('formatSql', () => {
  it('breaks a one-line query before its main clauses', () => {
    expect(
      formatSql(
        "SELECT department, COUNT(*) AS n FROM employees WHERE is_active = 1 GROUP BY department ORDER BY n DESC LIMIT 1000",
      ),
    ).toBe(
      [
        'SELECT department, COUNT(*) AS n',
        'FROM employees',
        'WHERE is_active = 1',
        'GROUP BY department',
        'ORDER BY n DESC',
        'LIMIT 1000',
      ].join('\n'),
    )
  })

  it('handles joins and CTEs', () => {
    expect(
      formatSql('WITH d AS (SELECT 1) SELECT * FROM employees AS e JOIN employees AS m ON e.manager_id = m.employee_id'),
    ).toBe('WITH d AS (SELECT 1)\nSELECT *\nFROM employees AS e\nJOIN employees AS m ON e.manager_id = m.employee_id')
  })

  it('does not touch keywords inside string literals', () => {
    expect(formatSql("SELECT * FROM t WHERE note = 'pick FROM list WHERE ok'")).toBe(
      "SELECT *\nFROM t\nWHERE note = 'pick FROM list WHERE ok'",
    )
  })

  it('keeps SQL that is already multi-line', () => {
    const sql = 'SELECT a\n  FROM t\n  WHERE x = 1'
    expect(formatSql(`  ${sql}  `)).toBe(sql)
  })
})
