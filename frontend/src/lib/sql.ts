// Break before the main clauses so long one-line queries stay readable.
// Purely cosmetic: string literals are left untouched.
const CLAUSES = [
  'WITH', 'SELECT', 'FROM', 'LEFT JOIN', 'RIGHT JOIN', 'INNER JOIN', 'JOIN', 'WHERE',
  'GROUP BY', 'HAVING', 'ORDER BY', 'LIMIT', 'UNION ALL', 'UNION',
]
const CLAUSE_PATTERN = new RegExp(`\\s+(${CLAUSES.join('|').replaceAll(' ', '\\s+')})\\b`, 'gi')

export function formatSql(sql: string): string {
  if (sql.includes('\n')) return sql.trim()

  // Split on string literals so keywords inside quotes stay on their line
  return sql
    .split(/('(?:[^']|'')*')/)
    .map((part, index) => (index % 2 === 1 ? part : part.replace(CLAUSE_PATTERN, '\n$1')))
    .join('')
    .trim()
}
