"""Health endpoints (unversioned, unauthenticated).

/health    liveness: the process is up. Used by Render's health check.
/health/db readiness of the database: a real round trip through the pool.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import Engine

from app.api.dependencies import get_engine, get_settings
from app.core.config import Settings
from app.modules.health.service import database_is_reachable
from app.shared.schemas import ApiSchema

router = APIRouter(prefix="/health", tags=["health"])


class HealthResponse(ApiSchema):
    status: Literal["ok"]
    version: str


class DatabaseHealthResponse(ApiSchema):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unavailable"]


@router.get("", response_model=HealthResponse, summary="Liveness check")
def liveness(settings: Annotated[Settings, Depends(get_settings)]) -> HealthResponse:
    return HealthResponse(status="ok", version=settings.app_version)


@router.get(
    "/db",
    response_model=DatabaseHealthResponse,
    summary="Database connectivity check",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": DatabaseHealthResponse}},
)
def database(
    response: Response,
    engine: Annotated[Engine, Depends(get_engine)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> DatabaseHealthResponse:
    if database_is_reachable(engine, statement_timeout_ms=settings.health_db_statement_timeout_ms):
        return DatabaseHealthResponse(status="ok", database="ok")
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return DatabaseHealthResponse(status="unavailable", database="unavailable")
