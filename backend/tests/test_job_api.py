"""
End-to-end tests: HTTP request -> background workflow -> persisted state.

Starlette's TestClient runs background tasks before `client.post` returns,
so the workflow has finished by the time we inspect the job.
"""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.workflows.text_to_sql as text_to_sql
from app.database.connection import get_db, get_session_factory
from app.database.models import QueryJob, QueryJobStep
from app.main import app
from app.workflows.executor import StepDefinition
from app.workflows.runner import WorkflowDefinition, recover_interrupted_jobs


@pytest.fixture
def client(session_factory):
    def override_get_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_session_factory] = lambda: session_factory

    # No `with` block: skip lifespan so startup doesn't touch data/app.db
    yield TestClient(app)

    app.dependency_overrides.clear()


@pytest.fixture
def fake_workflow(monkeypatch):
    """Replace the real (stubbed) tasks with ones that succeed."""
    calls = []

    def task(name):
        def run(ctx):
            calls.append(name)
            if name == "sql_generation":
                ctx.generated_sql = "SELECT COUNT(*) FROM customers"
        return run

    workflow = WorkflowDefinition(
        name="fake",
        build_context=text_to_sql.build_context,
        job_updates=text_to_sql.job_updates,
        steps=tuple(
            StepDefinition(name=name, task=task(name))
            for name in text_to_sql.TEXT_TO_SQL_WORKFLOW.step_names
        ),
    )
    monkeypatch.setattr(text_to_sql, "TEXT_TO_SQL_WORKFLOW", workflow)
    return calls


def create_job(client, key="key-1", question="How many customers?"):
    return client.post(
        "/api/query-jobs",
        json={"question": question},
        headers={"Idempotency-Key": key},
    )


def insert_job(session_factory, status, key):
    with session_factory() as db:
        job = QueryJob(question="Lost question?", status=status, idempotency_key=key)
        db.add(job)
        db.flush()
        for order, name in enumerate(
            text_to_sql.TEXT_TO_SQL_WORKFLOW.step_names, start=1
        ):
            db.add(QueryJobStep(
                job_id=job.id, step_name=name, step_order=order,
                status="COMPLETED" if order == 1 and status == "RUNNING" else "PENDING",
            ))
        db.commit()
        return job.id


# --------------------------------------------------
# Job creation triggers the workflow
# --------------------------------------------------

def test_create_job_runs_workflow_in_background(client, fake_workflow):
    response = create_job(client)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "QUEUED"  # response is sent before the run

    job = client.get(f"/api/query-jobs/{body['job_id']}").json()
    assert job["status"] == "COMPLETED"
    assert job["generated_sql"] == "SELECT COUNT(*) FROM customers"

    steps = client.get(f"/api/query-jobs/{body['job_id']}/steps").json()["steps"]
    assert [s["status"] for s in steps] == ["COMPLETED"] * 6

    events = client.get(f"/api/query-jobs/{body['job_id']}/events/history").json()["events"]
    types = [e["event_type"] for e in events]
    assert types[:2] == ["job_created", "job_started"]
    assert types[-1] == "completed"


@pytest.fixture
def real_pipeline(client, enterprise_db, monkeypatch):
    """Every step is real except the LLM, which always answers with
    `real_pipeline.sql`. Results are read from the test result store."""
    from app.api.routes.jobs import get_job_result_store
    from app.services.llm_service import LLMResponse
    from app.services.result_store import FileResultStore

    class FakeLLM:
        sql = (
            "SELECT employee_id, first_name, department, salary FROM employees "
            "WHERE department = 'Sales' ORDER BY employee_id"
        )

        def complete(self, messages, **kwargs):
            content = json.dumps({"sql": FakeLLM.sql, "explanation": "Sales staff."})
            return LLMResponse(content=content, model="fake")

    monkeypatch.setattr("app.tasks.sql_generation.get_llm_service", FakeLLM)
    app.dependency_overrides[get_job_result_store] = (
        lambda: FileResultStore(enterprise_db.parent / "results")
    )
    return FakeLLM


def test_full_pipeline_completes_and_serves_results(client, real_pipeline):
    job_id = create_job(client).json()["job_id"]

    job = client.get(f"/api/query-jobs/{job_id}").json()
    assert job["status"] == "COMPLETED", job["error_message"]
    assert job["generated_sql"].endswith("ORDER BY employee_id LIMIT 1000")

    steps = client.get(f"/api/query-jobs/{job_id}/steps").json()["steps"]
    assert [s["status"] for s in steps] == ["COMPLETED"] * 6

    events = client.get(f"/api/query-jobs/{job_id}/events/history").json()["events"]
    summaries = {
        e["payload"]["step"]: e["payload"].get("summary")
        for e in events
        if e["payload"].get("status") == "COMPLETED" and "step" in e["payload"]
    }
    assert summaries["context_retrieval"] == {"tables": ["employees"], "column_count": 12}
    assert summaries["syntax_validation"]["tables"] == ["employees"]
    assert summaries["security_validation"]["limit_enforced"] is True
    assert summaries["query_execution"]["row_count"] == 61
    assert summaries["result_processing"]["columns"][3] == {
        "name": "salary", "key": "salary", "type": "integer",
    }
    assert events[-1]["event_type"] == "completed"

    # Paginated JSON results
    page = client.get(
        f"/api/query-jobs/{job_id}/results", params={"page": 3, "page_size": 25}
    ).json()
    assert page["pagination"] == {
        "page": 3, "page_size": 25, "total_rows": 61, "total_pages": 3,
        "has_next": False, "has_previous": True,
    }
    assert len(page["rows"]) == 11
    assert set(page["rows"][0]) == {"employee_id", "first_name", "department", "salary"}
    assert {row["department"] for row in page["rows"]} == {"Sales"}
    assert page["explanation"] == "Sales staff."
    assert page["truncated"] is False
    assert [c["type"] for c in page["columns"]] == ["integer", "text", "text", "integer"]

    # CSV export
    response = client.get(f"/api/query-jobs/{job_id}/results.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert f'filename="query-{job_id}.csv"' in response.headers["content-disposition"]
    lines = response.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "employee_id,first_name,department,salary"
    assert len(lines) == 62


def test_results_unavailable_until_job_completes(client, session_factory):
    job_id = insert_job(session_factory, "RUNNING", "running-key")

    for path in ("results", "results.csv"):
        response = client.get(f"/api/query-jobs/{job_id}/{path}")
        assert response.status_code == 409
        assert "status: RUNNING" in response.json()["detail"]


def test_results_for_unknown_job_return_404(client):
    assert client.get("/api/query-jobs/nope/results").status_code == 404


def test_results_missing_from_store_return_404(client, real_pipeline, enterprise_db):
    from app.services.result_store import FileResultStore

    job_id = create_job(client).json()["job_id"]
    FileResultStore(enterprise_db.parent / "results").delete(job_id)

    response = client.get(f"/api/query-jobs/{job_id}/results")
    assert response.status_code == 404
    assert "no longer available" in response.json()["detail"]


def test_results_page_size_is_bounded(client, real_pipeline):
    job_id = create_job(client).json()["job_id"]

    response = client.get(f"/api/query-jobs/{job_id}/results", params={"page_size": 501})
    assert response.status_code == 422


def test_idempotent_replay_does_not_rerun_finished_job(client, fake_workflow):
    first = create_job(client).json()
    second = create_job(client)

    assert second.status_code == 202
    assert second.json()["job_id"] == first["job_id"]
    assert second.json()["status"] == "COMPLETED"
    assert fake_workflow.count("context_retrieval") == 1


def test_idempotent_replay_starts_job_that_never_ran(client, fake_workflow, session_factory):
    job_id = insert_job(session_factory, "QUEUED", "lost-key")

    response = client.post(
        "/api/query-jobs",
        json={"question": "Lost question?"},
        headers={"Idempotency-Key": "lost-key"},
    )

    assert response.json()["job_id"] == job_id
    assert client.get(f"/api/query-jobs/{job_id}").json()["status"] == "COMPLETED"


# --------------------------------------------------
# Cancellation
# --------------------------------------------------

def test_cancel_queued_job(client, session_factory):
    job_id = insert_job(session_factory, "QUEUED", "c1")

    response = client.post(f"/api/query-jobs/{job_id}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"

    steps = client.get(f"/api/query-jobs/{job_id}/steps").json()["steps"]
    assert {s["status"] for s in steps} == {"SKIPPED"}


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        ("RUNNING", "Only queued jobs can currently be cancelled"),
        ("COMPLETED", "Cannot cancel a job with status COMPLETED"),
    ],
)
def test_cancel_rejects_non_queued_jobs(client, session_factory, status, detail):
    job_id = insert_job(session_factory, status, f"c-{status}")

    response = client.post(f"/api/query-jobs/{job_id}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"] == detail
    assert client.get(f"/api/query-jobs/{job_id}").json()["status"] == status


def test_cancel_unknown_job_returns_404(client):
    assert client.post("/api/query-jobs/nope/cancel").status_code == 404


# --------------------------------------------------
# Startup recovery
# --------------------------------------------------

def test_recovery_fails_running_jobs_and_returns_queued_ones(session_factory):
    running = insert_job(session_factory, "RUNNING", "r")
    queued = insert_job(session_factory, "QUEUED", "q")
    done = insert_job(session_factory, "COMPLETED", "d")

    assert recover_interrupted_jobs(session_factory) == [queued]

    with session_factory() as db:
        job = db.get(QueryJob, running)
        assert job.status == "FAILED"
        assert "restart" in job.error_message
        statuses = [s.status for s in job.steps]
        assert statuses[0] == "COMPLETED"  # finished work is kept
        assert set(statuses[1:]) == {"SKIPPED"}

        assert db.get(QueryJob, queued).status == "QUEUED"
        assert db.get(QueryJob, done).status == "COMPLETED"
