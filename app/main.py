import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request, status
from nicegui import ui
from sqlalchemy import text

from app.api.agent import router as agent_router
from app.api.auth import router as auth_router
from app.api.documents import router as documents_router
from app.api.drawings import router as drawings_router
from app.api.feedback import router as feedback_router
from app.api.org_admin import router as org_admin_router
from app.api.platform import router as platform_router
from app.config import get_settings
from app.database.session import create_engine_and_sessionmaker
from app.logging_config import configure_logging
from app.services.feedback_service import purge_expired_pending_feedback
from app.ui.api_client import configure_api_client
from app.ui.pages.content_admin import register_content_admin_page
from app.ui.pages.login import register_login_page
from app.ui.pages.super_admin import register_super_admin_page
from app.ui.pages.workspace import register_workspace_page

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)

_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60  # once every 24 hours


async def _feedback_cleanup_loop(session_factory) -> None:
    """Periodically purge pending feedback rows past their 30-day expiry."""
    while True:
        try:
            async with session_factory() as db:
                deleted = await purge_expired_pending_feedback(db)
                await db.commit()
                if deleted:
                    logger.info("Purged %d expired pending feedback row(s).", deleted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Expired feedback cleanup failed.")
        await asyncio.sleep(_CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncGenerator[None]:
    """Manage startup and shutdown of PostgreSQL, Redis, and local object storage."""
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    engine, session_factory = create_engine_and_sessionmaker()
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)

    fastapi_app.state.db_engine = engine
    fastapi_app.state.db_session_factory = session_factory
    fastapi_app.state.redis_client = redis_client
    logger.info("Connected to PostgreSQL, Redis, and storage root %s.", settings.storage_root)

    cleanup_task = asyncio.create_task(_feedback_cleanup_loop(session_factory))

    try:
        yield
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task
        await redis_client.aclose()
        await engine.dispose()
        logger.info("Closed PostgreSQL and Redis connection pools.")


app = FastAPI(
    title=settings.app_name,
    version="0.5.0",
    lifespan=lifespan,
)

app.include_router(auth_router)
app.include_router(org_admin_router)
app.include_router(documents_router)
app.include_router(drawings_router)
app.include_router(feedback_router)
app.include_router(agent_router)
app.include_router(platform_router)


@app.get("/health", tags=["System"])
async def health_check(request: Request) -> dict[str, str]:
    """Verify PostgreSQL and Redis availability."""
    try:
        async with request.app.state.db_session_factory() as session:
            await session.execute(text("SELECT 1"))
        await request.app.state.redis_client.ping()
    except Exception as exc:
        logger.exception("Health check failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="One or more backing services are unavailable.",
        ) from exc

    return {"status": "healthy", "environment": settings.app_env}


configure_api_client(app)
register_login_page()
register_super_admin_page()
register_content_admin_page()
register_workspace_page()

ui.run_with(
    app,
    storage_secret=settings.nicegui_storage_secret,
    title="Agentic RAG Platform",
    favicon="🛡️",
)