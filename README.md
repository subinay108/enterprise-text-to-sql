# Enterprise Text-to-SQL

Ask questions about a database in plain English. An LLM writes the SQL, a
workflow engine validates, secures and runs it, and a web UI shows each step
live and presents the results.

| Folder | What | Stack |
|---|---|---|
| [`backend/`](backend/README.md) | Job API, workflow engine, the six Text-to-SQL steps | Python 3.13, FastAPI, SQLAlchemy, SQLGlot, SQLite |
| [`frontend/`](frontend/README.md) | Question box, live progress, SQL and results views | React 19, TypeScript, Vite |

## Quick start

```bash
# 1. Backend (http://localhost:8000)
cd backend
uv sync
cp .env.example .env                          # set TOKENHARBOR_API_KEY
uv run python scripts/seed_enterprise_db.py   # demo database: 300 employees
uv run fastapi dev app/main.py

# 2. Frontend (http://localhost:5173), in a second terminal
cd frontend
npm install
npm run dev
```

The frontend proxies `/api` to the backend, so open http://localhost:5173.

## Tests

```bash
cd backend && uv run pytest     # never calls the real LLM
cd frontend && npm test
```
