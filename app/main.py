
import logging

import psycopg
from fastapi import FastAPI, HTTPException

from app.api.backlog_routes import router as backlog_router
from app.api.bug_routes import router as bug_router, v2_router as bug_v2_router
from app.api.fix_plan_routes import router as fix_plan_router
from app.api.fix_routes import router as fix_router
from app.api.execution_target_routes import router as execution_target_router
from app.api.github_routes import router as github_router
from app.api.phase3_routes import router as phase3_router
from app.api.workflow_routes import router as workflow_router
from app.config import settings
from app.observability import (
    configure_error_monitoring,
    configure_logging,
)
from app.workflows.bug_workflow import (
    BugWorkflowService,
    WorkflowConfigurationError,
)

configure_logging()
configure_error_monitoring(settings)


app = FastAPI(
    title="AI Bug Analysis Agent",
    description="AI-powered software bug analysis",
    version="0.1.0",
)
logger = logging.getLogger(__name__)


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "ai-bug-analysis-agent",
    }


@app.get("/ready")
def readiness_check():
    try:
        return BugWorkflowService(settings).healthcheck()
    except (WorkflowConfigurationError, psycopg.Error) as exc:
        logger.error("Application dependencies are not ready")
        raise HTTPException(
            status_code=503, detail="Workflow storage is unavailable"
        ) from exc


app.include_router(bug_router)
app.include_router(bug_v2_router)
app.include_router(backlog_router)
app.include_router(fix_router)
app.include_router(execution_target_router)
app.include_router(fix_plan_router)
app.include_router(phase3_router)
app.include_router(github_router)
app.include_router(workflow_router)
