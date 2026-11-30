# Enterprise Text-to-SQL

A learning project that shows how a Text-to-SQL agent works in an
enterprise-style production system: users ask questions in natural
language, an LLM writes SQL, and a workflow engine validates, secures and
executes it, streaming progress to the client.

```
Question -> schema context -> LLM SQL -> syntax check -> security check -> execute -> results
                                 ^               |                               |
                                 +---- correction feedback (max 2 retries) ------+
```

## Setup

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                                    # install dependencies
cp .env.example .env                       # then set TOKENHARBOR_API_KEY
uv run python scripts/seed_enterprise_db.py   # create data/enterprise.db (300 employees)
uv run fastapi dev app/main.py             # API on http://localhost:8000
uv run pytest                              # tests (no network, no real LLM)
```

All settings are documented in `.env.example`.

## Architecture

```
app/
├── api/routes/jobs.py     HTTP API: jobs, steps, events (SSE), results, CSV
├── core/config.py         Settings from environment / .env
├── database/              Application DB (jobs, steps, events) — app.db
├── workflows/             The workflow engine (no Text-to-SQL knowledge)
│   ├── context.py         State passed between tasks
│   ├── executor.py        Runs one step: status, events, retries, timeout
│   ├── runner.py          Runs a workflow: claim job, order, correction loop
│   ├── text_to_sql.py     The Text-to-SQL workflow definition
│   └── exceptions.py      How tasks report failure
├── tasks/                 The six workflow steps
└── services/              Integrations: LLM, schema, SQL analysis,
                           security policy, query execution, result store
```

Design rules:

- **Tasks don't know about the orchestrator, database bookkeeping or SSE.**
  They read and enrich the context, and raise typed exceptions.
- **The orchestrator owns state transitions.** Every status change is a
  persisted event; the SSE endpoint streams those events.
- **No database transaction is held while a task runs** (e.g. during an
  LLM call).
- **Large data travels by reference.** Query rows live in the result
  store; the context carries a `QueryResultRef`.

### Workflow steps

| Step | Does | Failure handling |
|---|---|---|
| `context_retrieval` | Reads tables, columns, keys and low-cardinality values from `enterprise.db` | Retries transient DB errors |
| `sql_generation` | Prompts the LLM with the schema and any correction feedback | Retries LLM outages; unparseable replies trigger regeneration |
| `syntax_validation` | SQLGlot: parses, checks tables/columns/functions exist in SQLite | Regenerates with feedback |
| `security_validation` | Single read-only query, allowed tables, no dangerous functions, row cap | **Stops immediately** |
| `query_execution` | Runs on a read-only connection with a SQLite-level timeout | DB rejections regenerate; timeouts stop |
| `result_processing` | Column types and keys, staged for pagination and CSV | Stops |

### Error types

Tasks signal intent through the exception they raise:

| Exception | Engine behavior |
|---|---|
| `RetryableTaskError` | Retry the same step with exponential backoff |
| `CorrectableTaskError` | Re-run `sql_generation` with feedback (max 2 corrections) |
| `FatalTaskError` | Fail the job |
| anything else | Fail the job; details logged, generic message shown to users |

## Statuses

Job: `QUEUED` → `RUNNING` → `COMPLETED` | `FAILED`, or `QUEUED` → `CANCELLED`.

Step: `PENDING` → `RUNNING` → `COMPLETED` | `FAILED`, with `RETRYING`
between attempts and `SKIPPED` for steps that never ran.

Jobs still `RUNNING` when the server restarts are marked `FAILED`;
`QUEUED` jobs are started again.

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/query-jobs` | Create a job (requires `Idempotency-Key` header) |
| `GET` | `/api/query-jobs` | List jobs (`status`, `limit`, `offset`) |
| `GET` | `/api/query-jobs/{id}` | Job details |
| `GET` | `/api/query-jobs/{id}/steps` | Step statuses and attempts |
| `GET` | `/api/query-jobs/{id}/events` | Server-Sent Events progress stream (supports `Last-Event-ID`) |
| `GET` | `/api/query-jobs/{id}/events/history` | Past events (`after_id`, `limit`) |
| `POST` | `/api/query-jobs/{id}/cancel` | Cancel a queued job |
| `GET` | `/api/query-jobs/{id}/results` | Paginated results (`page`, `page_size` ≤ 500) |
| `GET` | `/api/query-jobs/{id}/results.csv` | CSV download (formula-injection safe) |

All timestamps are UTC with an explicit offset.

## Current limitations

- Single server process: jobs run as FastAPI background tasks, not a
  durable queue, and startup recovery assumes one process owns all jobs.
- Result files in `data/results/` are never deleted (no retention policy).
- Access control is per table; every column of an allowed table is queryable.
