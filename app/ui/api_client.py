import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_fastapi_app: Any = None
_INTERNAL_BASE_URL = "http://internal"


@dataclass(frozen=True, slots=True)
class ApiResult:
    """Normalized outcome of a backend API call for NiceGUI pages."""

    ok: bool
    status_code: int
    data: Any
    detail: str = ""


def configure_api_client(fastapi_app: Any) -> None:
    """Register the mounted FastAPI app so UI calls stay in-process on any port."""
    global _fastapi_app
    _fastapi_app = fastapi_app


def _extract_error_detail(response: httpx.Response) -> str:
    """Turn FastAPI JSON error responses (string or 422 list) into plain text."""
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return text[:300] if text else f"Request failed (HTTP {response.status_code})."

    if isinstance(payload, dict):
        raw_detail = payload.get("detail")
        if isinstance(raw_detail, str) and raw_detail.strip():
            return raw_detail.strip()
        if isinstance(raw_detail, list):
            parts: list[str] = []
            for err in raw_detail[:3]:
                if isinstance(err, dict):
                    loc = ".".join(str(item) for item in err.get("loc", []) if item != "body")
                    msg = str(err.get("msg", "Invalid value"))
                    parts.append(f"{loc}: {msg}" if loc else msg)
            if parts:
                return "; ".join(parts)

    return f"Request failed (HTTP {response.status_code})."


def _build_client(timeout: float) -> httpx.AsyncClient:
    explicit_base = os.getenv("UI_API_BASE_URL", "").strip()
    if explicit_base:
        return httpx.AsyncClient(base_url=explicit_base, timeout=timeout)
    if _fastapi_app is not None:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_fastapi_app),
            base_url=_INTERNAL_BASE_URL,
            timeout=timeout,
        )
    return httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=timeout)


async def api_request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> ApiResult:
    """Execute an authenticated API call and return a normalized ApiResult."""
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with _build_client(timeout) as client:
            response = await client.request(
                method,
                path,
                headers=headers,
                json=json,
                params=params,
                data=data,
                files=files,
            )
    except httpx.HTTPError as exc:
        logger.warning("UI API call %s %s failed: %s", method, path, exc)
        return ApiResult(
            ok=False,
            status_code=503,
            data=None,
            detail="Could not reach the backend API. Please try again.",
        )

    if 200 <= response.status_code < 300:
        if response.status_code == 204 or not response.content:
            return ApiResult(ok=True, status_code=response.status_code, data=None)
        try:
            return ApiResult(ok=True, status_code=response.status_code, data=response.json())
        except ValueError:
            return ApiResult(ok=True, status_code=response.status_code, data=response.text)

    return ApiResult(
        ok=False,
        status_code=response.status_code,
        data=None,
        detail=_extract_error_detail(response),
    )


async def api_download_bytes(
    path: str,
    *,
    token: str,
    params: dict[str, Any] | None = None,
    timeout: float = 60.0,
) -> ApiResult:
    """Fetch binary file content with Bearer auth for safe browser download via ui.download."""
    try:
        async with _build_client(timeout) as client:
            response = await client.get(
                path,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
    except httpx.HTTPError as exc:
        logger.warning("UI file download %s failed: %s", path, exc)
        return ApiResult(
            ok=False,
            status_code=503,
            data=None,
            detail="Could not download the file from the backend API.",
        )

    if 200 <= response.status_code < 300:
        return ApiResult(ok=True, status_code=response.status_code, data=response.content)

    return ApiResult(
        ok=False,
        status_code=response.status_code,
        data=None,
        detail=_extract_error_detail(response),
    )