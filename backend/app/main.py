
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.database.connection import engine
from app.database.models import Base
from app.api.routes.jobs import router as jobs_router
from app.workflows.runner import recover_interrupted_jobs, run_query_workflow


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create application database tables
    Base.metadata.create_all(bind=engine)

    # Jobs that were RUNNING when the server stopped are failed; jobs that
    # were still QUEUED are started again.
    queued_job_ids = await asyncio.to_thread(recover_interrupted_jobs)

    # Keep references so the tasks aren't garbage-collected mid-run
    recovery_tasks = {
        asyncio.create_task(run_query_workflow(job_id))
        for job_id in queued_job_ids
    }

    yield

    for task in recovery_tasks:
        task.cancel()

    await asyncio.gather(*recovery_tasks, return_exceptions=True)


app = FastAPI(
    title="Enterprise Text-to-SQL API",
    description="AI-powered natural language database querying platform",
    version="0.1.0",
    lifespan=lifespan,
)

# Frontend development configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(jobs_router)


@app.get("/")
def root():
    return {
        "message": "Enterprise Text-to-SQL API is running",
        "version": app.version,
    }


@app.get("/health")
def health():
    return {"status": "healthy"}
