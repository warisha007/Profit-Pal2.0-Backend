"""Application factory.

Run with:  uvicorn app.main:create_app --factory
"""

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.dependencies import SUPPORT_HEADER
from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.core.error_handlers import register_error_handlers
from app.core.logging import configure_logging
from app.core.middleware import (
    BodySizeLimitMiddleware,
    RequestContextMiddleware,
    UnhandledErrorMiddleware,
)
from app.core.rate_limit import RateLimitMiddleware, RateLimits
from app.core.request_context import REQUEST_ID_HEADER
from app.infrastructure.authentication.token_verifier import build_token_verifier
from app.infrastructure.database.session import create_db_engine, create_session_factory
from app.infrastructure.storage import build_storage
from app.modules.health.router import router as health_router
from app.modules.quick_entry.ai import build_extractor

logger = logging.getLogger(__name__)

# File uploads (attachments, import files) may be larger than other request bodies.
UPLOAD_PATHS = re.compile(r"/api/v1/(transactions/[0-9a-fA-F-]{36}/attachments|imports)")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(settings)  # lazy: no connection is opened here
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.token_verifier = build_token_verifier(settings)
        logger.info(
            "application started",
            extra={"environment": settings.environment.value, "version": settings.app_version},
        )
        try:
            yield
        finally:
            engine.dispose()
            logger.info("application stopped")

    docs_enabled = settings.effective_docs_enabled
    app = FastAPI(
        title="ProfitPal API",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.settings = settings
    app.state.storage = build_storage(settings)
    app.state.rate_limits = RateLimits(
        per_ip=settings.rate_limit_per_ip,
        per_user=settings.rate_limit_per_user,
        heavy=settings.rate_limit_heavy,
    )
    app.state.extractor = build_extractor(settings)

    register_error_handlers(app)
    app.include_router(health_router)
    app.include_router(api_router)

    # add_middleware wraps the current stack, so the last one added is the outermost.
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.max_request_body_bytes,
        # Multipart overhead on top of the largest allowed file.
        upload_max_bytes=settings.max_upload_bytes + 65_536,
        upload_path=UPLOAD_PATHS,
    )
    app.add_middleware(UnhandledErrorMiddleware)
    if settings.effective_rate_limit_enabled:
        app.add_middleware(RateLimitMiddleware, limits=app.state.rate_limits)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=False,  # bearer tokens, no cookies
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", REQUEST_ID_HEADER, SUPPORT_HEADER],
        expose_headers=[REQUEST_ID_HEADER],
        max_age=600,
    )
    app.add_middleware(RequestContextMiddleware, enable_hsts=settings.is_production)
    return app
