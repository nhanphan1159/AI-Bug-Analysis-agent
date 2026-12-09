import asyncio
import os
from uuid import uuid4

import pytest
import psycopg
from pydantic import ValidationError

from app.api import workflow_routes
from app.config import Settings
from app.schemas.workflow import BugWorkflowStartRequest
from app.workflows.bug_workflow import WorkflowNotFoundError
from app.workflows.job_queue import WorkflowJobQueue


WORKFLOW_ID = "11111111-1111-4111-8111-111111111111"


def test_settings_load_secret_from_file(tmp_path, monkeypatch):
    secret_file = tmp_path / "ai-api-key"
    secret_file.write_text("test-secret\n", encoding="utf-8")
    monkeypatch.setenv("AI_API_KEY_FILE", str(secret_file))
    monkeypatch.delenv("AI_API_KEY", raising=False)

    config = Settings(_env_file=None)

    assert config.ai_api_key.get_secret_value() == "test-secret"


def test_production_settings_require_postgres_checkpointer():
    with pytest.raises(ValidationError, match="Production requires"):
        Settings(_env_file=None, app_env="production")


def test_postgres_workflow_start_and_get_report_queued_job(
    monkeypatch,
):
    config = Settings(
        _env_file=None,
        workflow_checkpointer="postgres",
        workflow_database_url="postgresql://localhost/bug_agent",
    )

    class QueuedService:
        def __init__(self):
            self.config = config

        def get(self, _workflow_id):
            raise WorkflowNotFoundError("Workflow checkpoint not found")

    class FakeQueue:
        def __init__(self, _config):
            pass

        def enqueue_start(self, _request):
            return {"status": "queued", "action": "start", "error": None}

        def latest_status(self, _workflow_id):
            return {
                "status": "queued",
                "action": "start",
                "error": None,
                "bug_id": "BUG-1",
            }

    monkeypatch.setattr(workflow_routes, "WorkflowJobQueue", FakeQueue)
    service = QueuedService()
    request = BugWorkflowStartRequest(
        workflow_id=WORKFLOW_ID,
        bug_id="BUG-1",
        repo_path="/repo",
        video_path="/video.mp4",
        title="Issue",
        description="Description",
        github_repository="owner/repo",
        github_base_branch="main",
    )

    started = asyncio.run(workflow_routes.start_workflow(request, service))
    fetched = asyncio.run(
        workflow_routes.get_workflow(service, WORKFLOW_ID)
    )

    assert started.status == fetched.status == "queued"
    assert started.bug_id == fetched.bug_id == "BUG-1"
    assert started.workflow_id == fetched.workflow_id == WORKFLOW_ID


@pytest.mark.provider
@pytest.mark.skipif(
    not os.getenv("TEST_WORKFLOW_DATABASE_URL"),
    reason="Set TEST_WORKFLOW_DATABASE_URL to an isolated PostgreSQL test database",
)
def test_worker_restart_reclaims_abandoned_job_lease():
    database_url = os.environ["TEST_WORKFLOW_DATABASE_URL"]
    config = Settings(
        _env_file=None,
        workflow_checkpointer="postgres",
        workflow_database_url=database_url,
    )
    queue = WorkflowJobQueue(config)
    queue.ensure_schema()
    job_id = f"restart-test:{uuid4()}"

    try:
        with psycopg.connect(database_url) as connection:
            active_jobs = connection.execute(
                """
                SELECT COUNT(*) FROM ai_bug_workflow_jobs
                WHERE status IN ('queued', 'running')
                """
            ).fetchone()[0]
            if active_jobs:
                pytest.skip("PostgreSQL test database must have no active jobs")
            connection.execute(
                """
                INSERT INTO ai_bug_workflow_jobs
                    (job_id, workflow_id, action, payload, status,
                     worker_id, locked_at)
                VALUES (
                    %s, %s, 'start', %s::jsonb, 'running',
                    'previous-worker', NOW() - INTERVAL '5 minutes'
                )
                """,
                (
                    job_id,
                    WORKFLOW_ID,
                    '{"bug_id":"BUG-1"}',
                ),
            )

        restarted_queue = WorkflowJobQueue(config)
        reclaimed = restarted_queue._claim()

        assert reclaimed is not None
        assert reclaimed[:3] == (
            job_id,
            WORKFLOW_ID,
            "start",
        )
        with psycopg.connect(database_url) as connection:
            worker_id = connection.execute(
                "SELECT worker_id FROM ai_bug_workflow_jobs WHERE job_id = %s",
                (job_id,),
            ).fetchone()[0]
        assert worker_id == restarted_queue.worker_id
    finally:
        with psycopg.connect(database_url) as connection:
            connection.execute(
                "DELETE FROM ai_bug_workflow_jobs WHERE job_id = %s",
                (job_id,),
            )
