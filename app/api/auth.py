import hmac
from typing import Annotated

from fastapi import Header, HTTPException

from app.config import settings


def require_workflow_operator(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.workflow_approval_token.get_secret_value()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Workflow approval authorization is not configured",
        )
    supplied = (
        authorization.removeprefix("Bearer ").strip()
        if authorization
        else ""
    )
    if not authorization or not authorization.startswith("Bearer ") or not hmac.compare_digest(
        supplied, expected
    ):
        raise HTTPException(
            status_code=401,
            detail="Workflow operator authorization is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
