# Text-to-SQL frontend

React 19 + TypeScript + Vite UI for the Text-to-SQL backend: ask a question,
watch the workflow run live, inspect the generated SQL, and browse or export
the results.

## Run

```bash
npm install
npm run dev        # http://localhost:5173 — needs the backend on :8000
```

Vite proxies `/api` to the backend (`VITE_API_TARGET`, default
`http://localhost:8000`), including the Server-Sent Events progress stream,
so no CORS setup is needed in development.

| Script | Does |
|---|---|
| `npm run dev` | Dev server with hot reload |
| `npm test` | Unit tests (Vitest) |
| `npm run lint` | oxlint |
| `npm run build` | Type-check and production build to `dist/` |

## How it works

```
src/
├── api/           Typed client and response types for the backend
├── jobs/
│   ├── timeline.ts    Pure reducer: job events -> step states (tested)
│   ├── stepDetail.ts  One-line description of each finished step
│   └── hooks.ts       SSE stream, job, job list and paginated results
├── components/    Question form, job history, timeline, SQL and results panels
└── lib/           Formatting helpers (numbers, durations, SQL layout)
```

- **Events are the source of truth.** The SSE endpoint replays a job's full
  history, then streams live. `timeline.ts` folds those events into what the
  UI shows, so a running job and one from last week render the same way,
  including retries and the SQL correction loop.
- **The stream is closed after the final event** (`completed`, `failed`,
  `cancelled`). The server ends it there, and `EventSource` would otherwise
  reconnect forever.
- **The selected job lives in the URL** (`?job=<id>`), so refresh, back and
  forward, and shared links work.
- **Results are fetched per page** from `/results`; the CSV button downloads
  the full result from `/results.csv`.
