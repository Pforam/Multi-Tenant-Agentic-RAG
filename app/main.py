import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from nicegui import ui
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.auth import router as auth_router
from app.config import get_settings
from app.database.session import create_engine_and_sessionmaker
from app.logging_config import configure_logging

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize and cleanly close shared infrastructure clients."""
    logger.info("Starting %s in %s mode", settings.app_name, settings.app_env)
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    app.state.db_engine = engine
    app.state.db_session_factory = session_factory
    app.state.redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.qdrant_client = AsyncQdrantClient(url=settings.qdrant_url, timeout=5.0)
    try:
        yield
    finally:
        logger.info("Shutting down infrastructure clients")
        await app.state.db_engine.dispose()
        await app.state.redis_client.aclose()
        await app.state.qdrant_client.close()


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(auth_router)


async def _check_postgres(engine: AsyncEngine) -> dict[str, Any]:
    """Verify PostgreSQL accepts connections and executes a basic query."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return {"status": "ok"}
    except (SQLAlchemyError, OSError) as exc:
        logger.error("PostgreSQL health check failed: %s", exc)
        return {"status": "error", "detail": str(exc)}


async def _check_redis(client: aioredis.Redis) -> dict[str, Any]:
    """Verify Redis responds to PING."""
    try:
        pong = await client.ping()
        return {"status": "ok" if pong else "error"}
    except (RedisError, OSError) as exc:
        logger.error("Redis health check failed: %s", exc)
        return {"status": "error", "detail": str(exc)}


async def _check_qdrant(client: AsyncQdrantClient) -> dict[str, Any]:
    """Verify Qdrant API is reachable."""
    try:
        await client.get_collections()
        return {"status": "ok"}
    except (UnexpectedResponse, ResponseHandlingException, httpx.HTTPError, OSError) as exc:
        logger.error("Qdrant health check failed: %s", exc)
        return {"status": "error", "detail": str(exc)}


def _check_storage(storage_root: Path) -> dict[str, Any]:
    """Verify STORAGE_ROOT exists and is writable by the backend."""
    probe = storage_root / ".healthcheck"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return {"status": "ok", "path": str(storage_root)}
    except OSError as exc:
        logger.error("Storage health check failed: %s", exc)
        return {"status": "error", "detail": str(exc)}


async def run_health_checks() -> dict[str, Any]:
    """Run connectivity checks across all infrastructure services."""
    checks = {
        "postgres": await _check_postgres(app.state.db_engine),
        "redis": await _check_redis(app.state.redis_client),
        "qdrant": await _check_qdrant(app.state.qdrant_client),
        "storage": _check_storage(settings.storage_root),
    }
    overall = "ok" if all(item["status"] == "ok" for item in checks.values()) else "degraded"
    return {"status": overall, "environment": settings.app_env, "services": checks}


@app.get("/api/health")
async def health_endpoint() -> JSONResponse:
    """Return HTTP 200 when all infrastructure services are reachable, else 503."""
    result = await run_health_checks()
    http_code = (
        status.HTTP_200_OK
        if result["status"] == "ok"
        else status.HTTP_503_SERVICE_UNAVAILABLE
    )
    return JSONResponse(content=result, status_code=http_code)


@ui.page("/")
async def index_page() -> None:
    """Infrastructure verification page."""
    result = await run_health_checks()
    with ui.column().classes("w-full max-w-2xl mx-auto p-8 gap-4"):
        ui.label(settings.app_name).classes("text-2xl font-bold")
        ui.label(f"Environment: {result['environment']} | Overall: {result['status'].upper()}")
        ui.separator()
        for name, info in result["services"].items():
            color = "text-green-600" if info["status"] == "ok" else "text-red-600"
            with ui.row().classes("w-full justify-between items-center border-b py-2"):
                ui.label(name.capitalize()).classes("font-medium")
                ui.label(info["status"].upper()).classes(f"font-bold {color}")


ui.run_with(
    app,
    title=settings.app_name,
    storage_secret=settings.nicegui_storage_secret,
)