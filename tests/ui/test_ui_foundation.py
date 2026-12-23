import pytest
from fastapi import FastAPI, HTTPException, Response, status
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from app.config import get_settings
from app.main import app
from app.ui.api_client import api_request, configure_api_client
from app.ui.pages.workspace_helpers import (
    build_feedback_department_options,
    build_interactive_svg_content,
    compute_thread_tokens,
    safe_hex_color,
)


class _DemoPayload(BaseModel):
    code: str


@pytest.mark.asyncio
async def test_api_client_normalizes_json_validation_empty_and_text_errors() -> None:
    """api_request handles 200 JSON, 204 empty, 409 string detail, 422 list, and plain 500."""
    mini = FastAPI()

    @mini.get("/ok")
    async def ok_route() -> dict[str, bool]:
        return {"ok": True}

    @mini.delete("/empty", status_code=status.HTTP_204_NO_CONTENT)
    async def empty_route() -> Response:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @mini.get("/conflict")
    async def conflict_route() -> None:
        raise HTTPException(status_code=409, detail="Already exists.")

    @mini.post("/validate")
    async def validate_route(payload: _DemoPayload) -> dict[str, str]:
        return {"code": payload.code}

    @mini.get("/raw-error")
    async def raw_error_route() -> Response:
        return Response(content="upstream boom", status_code=500, media_type="text/plain")

    configure_api_client(mini)
    try:
        res_ok = await api_request("GET", "/ok")
        assert res_ok.ok is True and res_ok.data == {"ok": True}

        res_204 = await api_request("DELETE", "/empty")
        assert res_204.ok is True and res_204.status_code == 204 and res_204.data is None

        res_409 = await api_request("GET", "/conflict")
        assert res_409.ok is False and res_409.status_code == 409
        assert res_409.detail == "Already exists."

        res_422 = await api_request("POST", "/validate", json={})
        assert res_422.ok is False and res_422.status_code == 422
        assert "code" in res_422.detail

        res_500 = await api_request("GET", "/raw-error")
        assert res_500.ok is False and res_500.status_code == 500
        assert res_500.detail == "upstream boom"
    finally:
        configure_api_client(app)


@pytest.mark.asyncio
async def test_ui_routes_redirect_and_render_without_passwords() -> None:
    """Runs app/NiceGUI lifespan so @ui.page routes redirect when logged out and render /."""
    settings = get_settings()
    transport = ASGITransport(app=app)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        for route in ("/super-admin", "/content-admin", "/workspace"):
            res = await client.get(route, follow_redirects=False)
            assert res.status_code == 303
            assert res.headers["location"] == "/"

        login_res = await client.get("/")
        assert login_res.status_code == 200
        assert "Password123!" not in login_res.text
        if settings.platform_admin_password:
            assert settings.platform_admin_password not in login_res.text


def test_workspace_helpers_escape_svg_and_aggregate_tokens() -> None:
    """Checks XSS escaping in canvas SVG, safe hex colors, exec feedback depts, and token sums."""
    assert safe_hex_color("#0f766e") == "#0F766E"
    assert safe_hex_color("javascript:alert(1)") == "#E11D48"

    svg = build_interactive_svg_content(
        [
            {
                "annotation_type": "pin",
                "label": "<script>alert(1)</script>",
                "color": "#2563EB",
                "status": "open",
                "coordinates": {"x": 0.25, "y": 0.75},
            }
        ],
        1000,
        800,
        pending_point=(0.5, 0.5),
        suggestions=[{"label": "Seal <check>", "x": 0.6, "y": 0.4}],
    )
    assert "<script>" not in svg
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg
    assert "Seal &lt;check&gt;" in svg

    assert compute_thread_tokens(
        [
            {"input_tokens": 120, "output_tokens": 40},
            {"input_tokens": 300, "output_tokens": 60},
        ]
    ) == (420, 100)

    exec_depts = build_feedback_department_options(
        {
            "department_id": None,
            "cross_department_grants": [
                {"target_department_id": "d-1", "target_department_name": "Engineering"},
                {"target_department_id": "d-1", "target_department_name": "Engineering"},
                {"target_department_id": "d-2", "target_department_name": "DevOps"},
            ],
        }
    )
    assert list(exec_depts.keys()) == ["d-1", "d-2"]