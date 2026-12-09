
from fastapi import FastAPI

from app.api.bug_routes import router as bug_router, v2_router as bug_v2_router
from app.api.fix_plan_routes import router as fix_plan_router
from app.api.fix_routes import router as fix_router
from app.api.phase3_routes import router as phase3_router


app = FastAPI(
    title="AI Bug Analysis Agent",
    description="AI-powered software bug analysis",
    version="0.1.0",
)


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "ai-bug-analysis-agent",
    }


app.include_router(bug_router)
app.include_router(bug_v2_router)
app.include_router(fix_router)
app.include_router(fix_plan_router)
app.include_router(phase3_router)
