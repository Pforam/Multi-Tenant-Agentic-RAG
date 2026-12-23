from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import app as nicegui_app
from nicegui import ui

from app.ui.api_client import api_request

USER_TOKEN_KEY = "rag_access_token"
USER_SESSION_KEY = "rag_session"


def save_ui_session(access_token: str, session_data: dict[str, Any]) -> None:
    """Persist only the JWT and non-sensitive session profile in signed browser storage."""
    nicegui_app.storage.user[USER_TOKEN_KEY] = access_token
    nicegui_app.storage.user[USER_SESSION_KEY] = session_data


def clear_ui_session() -> None:
    """Remove authentication state from NiceGUI browser storage."""
    nicegui_app.storage.user.pop(USER_TOKEN_KEY, None)
    nicegui_app.storage.user.pop(USER_SESSION_KEY, None)


def get_ui_token() -> str | None:
    """Return the stored JWT access token if present."""
    raw = nicegui_app.storage.user.get(USER_TOKEN_KEY)
    return str(raw) if raw else None


async def fetch_live_session() -> dict[str, Any] | None:
    """Validate the stored JWT with GET /api/auth/me; clear storage if invalid/revoked."""
    token = get_ui_token()
    if not token:
        return None
    result = await api_request("GET", "/api/auth/me", token=token)
    if result.ok and isinstance(result.data, dict):
        nicegui_app.storage.user[USER_SESSION_KEY] = result.data
        return result.data
    clear_ui_session()
    return None


async def require_portal_session(expected_route: str) -> dict[str, Any] | RedirectResponse:
    """Guard a NiceGUI page route using live backend session validation."""
    live = await fetch_live_session()
    if live is None:
        return RedirectResponse("/", status_code=303)
    target_route = str(live.get("workspace_route") or "/")
    if target_route != expected_route:
        return RedirectResponse(target_route, status_code=303)
    return live


async def logout_and_redirect() -> None:
    """Revoke the active Redis session on the backend, clear storage, and return to /."""
    token = get_ui_token()
    if token:
        await api_request("POST", "/api/auth/logout", token=token)
    clear_ui_session()
    ui.navigate.to("/")