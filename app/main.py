from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.routes import router
from app.core.config import get_settings
from app.core.oracle import OracleUnavailable, close_pool, connection_for_api_key, reset_connection, try_create_pool, use_connection

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    if not (settings.api_key or "").strip():
        raise RuntimeError("API_KEY must be set in .env before starting the middleware")
    if (settings.api_key_2 or "").strip() and not settings.oracle2_enabled():
        logger.error("API_KEY_2 is set but ORACLE2_* is incomplete; that key will be rejected")
    if not try_create_pool("primary", settings):
        logger.warning("Middleware started without the primary Oracle; /health reports degraded until it connects")
    if settings.oracle2_enabled() and not try_create_pool("secondary", settings):
        logger.warning("Middleware started without the second Oracle; that key returns 503 until it connects")
    logger.info(
        "Middleware started env=%s port=%s oracles=%s",
        settings.app_env,
        settings.api_port,
        ",".join(settings.oracle_names()),
    )
    try:
        yield
    finally:
        close_pool()
        logger.info("Middleware stopped")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.include_router(router)

    @app.middleware("http")
    async def select_oracle(request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        api_key = request.headers.get("x-api-key") or ""
        name = connection_for_api_key(api_key, get_settings())
        if name is None:
            configured = bool((get_settings().api_key or "").strip() or (get_settings().api_key_2 or "").strip())
            status = 401 if configured else 503
            detail = "Invalid API key" if configured else "API key is not configured"
            return JSONResponse(status_code=status, content={"detail": detail})
        if name == "secondary" and not get_settings().oracle2_enabled():
            return JSONResponse(
                status_code=503,
                content={"detail": "Second Oracle connection is not configured"},
            )
        token = use_connection(name)
        try:
            return await call_next(request)
        finally:
            reset_connection(token)

    @app.exception_handler(OracleUnavailable)
    async def oracle_unavailable(_: Request, exc: OracleUnavailable):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    return app


app = create_app()
