import hashlib
import json
import logging
import threading
import time
from typing import Any
from uuid import uuid4

import psycopg

from app.config import Settings
from app.schemas.workflow import (
    BugWorkflowResumeRequest,
    BugWorkflowStartRequest,
)


logger = logging.getLogger(__name__)
_LEASE_SECONDS = 90
_HEARTBEAT_SECONDS = 20


class WorkflowJobConflictError(RuntimeError):
    """A queued workflow ID was reused for different inputs."""


class WorkflowJobQueueError(RuntimeError):
    """Durable job storage could not persist or read a job."""


class WorkflowJobQueue:
    def __init__(self, config: Settings):
        self.config = config
        self.database_url = config.workflow_database_url.get_secret_value()
        if not self.database_url:
            raise WorkflowJobQueueError(
                "WORKFLOW_DATABASE_URL is not configured"
            )
        self.worker_id = str(uuid4())

    def _connect(self):
        return psycopg.connect(self.database_url)

    def ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_bug_workflow_jobs (
                    job_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    action TEXT NOT NULL CHECK (action IN ('start', 'resume')),
                    payload JSONB NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'done', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    worker_id TEXT,
                    locked_at TIMESTAMPTZ,
                    error_type TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS ai_bug_workflow_jobs_ready
                ON ai_bug_workflow_jobs (status, created_at)
                """
            )

    def enqueue_start(self, request: BugWorkflowStartRequest) -> dict[str, Any]:
        self.ensure_schema()
        payload = request.model_dump(mode="json")
        job_id = f"{request.workflow_id}:start"
        return self._enqueue(job_id, request.workflow_id, "start", payload)

    def enqueue_resume(
        self,
        workflow_id: str,
        request: BugWorkflowResumeRequest,
    ) -> dict[str, Any]:
        self.ensure_schema()
        payload = request.model_dump(mode="json", exclude_none=True)
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        job_id = f"{workflow_id}:resume:{digest}"
        return self._enqueue(job_id, workflow_id, "resume", payload)

    def _enqueue(
        self,
        job_id: str,
        workflow_id: str,
        action: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO ai_bug_workflow_jobs
                    (job_id, workflow_id, action, payload)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (job_id) DO NOTHING
                """,
                (job_id, workflow_id, action, json.dumps(payload)),
            )
            row = connection.execute(
                """
                SELECT status, action, error_type, payload
                FROM ai_bug_workflow_jobs
                WHERE job_id = %s
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            raise WorkflowJobQueueError(
                "Workflow job could not be persisted"
            )
        existing_payload = row[3]
        if isinstance(existing_payload, str):
            existing_payload = json.loads(existing_payload)
        if row[1] != action or existing_payload != payload:
            raise WorkflowJobConflictError(
                "Workflow job ID already belongs to different inputs"
            )
        return {
            "status": row[0],
            "action": row[1],
            "error": row[2],
        }

    def latest_status(self, workflow_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT job.status, job.action, job.error_type,
                    (
                        SELECT start_job.payload->>'bug_id'
                        FROM ai_bug_workflow_jobs AS start_job
                        WHERE start_job.workflow_id = job.workflow_id
                            AND start_job.action = 'start'
                        ORDER BY start_job.created_at
                        LIMIT 1
                    )
                FROM ai_bug_workflow_jobs AS job
                WHERE job.workflow_id = %s
                ORDER BY job.created_at DESC
                LIMIT 1
                """,
                (workflow_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": row[0],
            "action": row[1],
            "error": row[2],
            "bug_id": row[3],
        }

    def healthcheck(self) -> None:
        self.ensure_schema()
        with self._connect() as connection:
            connection.execute("SELECT 1").fetchone()

    def _claim(self) -> tuple[str, str, str, dict[str, Any]] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT job_id, workflow_id, action, payload
                FROM ai_bug_workflow_jobs
                WHERE status = 'queued'
                   OR (
                       status = 'running'
                       AND locked_at < NOW() - (%s * INTERVAL '1 second')
                   )
                ORDER BY created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """,
                (_LEASE_SECONDS,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                UPDATE ai_bug_workflow_jobs
                SET status = 'running',
                    attempts = attempts + 1,
                    worker_id = %s,
                    locked_at = NOW(),
                    updated_at = NOW(),
                    error_type = NULL
                WHERE job_id = %s
                """,
                (self.worker_id, row[0]),
            )
        payload = row[3]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise WorkflowJobQueueError(
                "Persisted workflow job payload is invalid"
            )
        return row[0], row[1], row[2], payload

    def _heartbeat(self, job_id: str, stopped: threading.Event) -> None:
        while not stopped.wait(_HEARTBEAT_SECONDS):
            try:
                with self._connect() as connection:
                    connection.execute(
                        """
                        UPDATE ai_bug_workflow_jobs
                        SET locked_at = NOW(), updated_at = NOW()
                        WHERE job_id = %s AND worker_id = %s
                        """,
                        (job_id, self.worker_id),
                    )
            except psycopg.Error:
                logger.warning("Workflow worker heartbeat failed")

    def _finish(self, job_id: str, status: str, error_type: str | None) -> None:
        with self._connect() as connection:
            result = connection.execute(
                """
                UPDATE ai_bug_workflow_jobs
                SET status = %s,
                    error_type = %s,
                    worker_id = NULL,
                    locked_at = NULL,
                    updated_at = NOW()
                WHERE job_id = %s AND worker_id = %s
                """,
                (status, error_type, job_id, self.worker_id),
            )
        if result.rowcount != 1:
            logger.warning("Workflow job lease was lost before completion")

    def run_one(self) -> bool:
        self.ensure_schema()
        job = self._claim()
        if job is None:
            return False
        job_id, workflow_id, action, payload = job
        stopped = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat,
            args=(job_id, stopped),
            name="workflow-job-heartbeat",
            daemon=True,
        )
        heartbeat.start()
        status = "done"
        error_type = None
        try:
            from app.workflows.bug_workflow import BugWorkflowService

            service = BugWorkflowService(self.config)
            if action == "start":
                service.start(BugWorkflowStartRequest.model_validate(payload))
            else:
                service.resume(
                    workflow_id,
                    BugWorkflowResumeRequest.model_validate(payload),
                )
        except Exception as exc:
            status = "failed"
            error_type = type(exc).__name__
            logger.error(
                "Workflow job failed (%s)", error_type
            )
        finally:
            stopped.set()
            heartbeat.join(timeout=_HEARTBEAT_SECONDS + 1)
            self._finish(job_id, status, error_type)
        return True


def run_worker(
    config: Settings, stopped: threading.Event | None = None
) -> None:
    if config.workflow_checkpointer != "postgres":
        raise ValueError(
            "The workflow worker requires WORKFLOW_CHECKPOINTER=postgres"
        )
    stopped = stopped or threading.Event()
    queue = WorkflowJobQueue(config)
    while not stopped.is_set():
        try:
            if not queue.run_one():
                stopped.wait(1)
        except psycopg.Error:
            logger.exception("Workflow worker database operation failed")
            stopped.wait(5)
