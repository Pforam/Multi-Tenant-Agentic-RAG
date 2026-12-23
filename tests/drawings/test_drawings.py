import shutil
import struct
import uuid
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.api.agent import get_anthropic_client_factory
from app.config import get_settings
from app.database.models import Department, DrawingAnnotation, Employee, Tenant
from app.database.session import (
    DbSecurityContext,
    create_engine_and_sessionmaker,
    get_scoped_session,
)
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


def _make_test_png(width: int = 64, height: int = 48) -> bytes:
    """Generate a minimal valid RGB PNG in memory using only stdlib struct + zlib."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_usage(inp: int = 180, out: int = 65) -> SimpleNamespace:
    return SimpleNamespace(
        input_tokens=inp,
        output_tokens=out,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )


class _FakeMessages:
    def __init__(self, script: list[SimpleNamespace]):
        self._script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self._script:
            raise AssertionError("FakeAnthropic received more calls than scripted.")
        return self._script.pop(0)


class _FakeAnthropicClient:
    def __init__(self, script: list[SimpleNamespace]):
        self.messages = _FakeMessages(script)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest_asyncio.fixture
async def drawing_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """HTTPX AsyncClient backed by isolated temporary storage and live PostgreSQL/Redis."""
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "platform_admin_password", TEST_PLATFORM_PASSWORD)
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-ant-mock-drawing-key-123456")

    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)

    app.state.db_engine = app_engine
    app.state.db_session_factory = app_factory
    app.state.redis_client = redis_client

    created_doc_ids: list[uuid.UUID] = []
    tracked_version_ids: list[uuid.UUID] = []

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, owner_factory, app_factory, created_doc_ids, tracked_version_ids
    finally:
        app.dependency_overrides.pop(get_anthropic_client_factory, None)
        async with owner_factory() as db, db.begin():
            for vid in tracked_version_ids:
                await db.execute(
                    text("DELETE FROM knowledge_admin_schema.approval_records WHERE target_id = :id"),
                    {"id": vid},
                )
            for did in created_doc_ids:
                await db.execute(
                    text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                    {"id": did},
                )
        await redis_client.aclose()
        await app_engine.dispose()
        await owner_engine.dispose()
        shutil.rmtree(tmp_path, ignore_errors=True)


async def _login(
    client: AsyncClient,
    tenant_code: str | None,
    employee_code: str,
    password: str = "Password123!",
) -> dict:
    payload: dict[str, str] = {"employee_code": employee_code, "password": password}
    if tenant_code is not None:
        payload["tenant_code"] = tenant_code
    res = await client.post("/api/auth/login", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_drawing_assets_annotation_crud_svg_and_permissions(drawing_client) -> None:
    """Covers asset dims, CRUD, ownership 403, cross-dept 404, SVG escaping, and PLATFORM 403."""
    client, _owner_factory, _app_factory, created_doc_ids, tracked_ver_ids = drawing_client
    settings = get_settings()

    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    qdir = await _login(client, "COMP003", "AST_QDIR")
    fin = await _login(client, "COMP003", "AST_FIN")
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )

    mech_dept_id = mgr["session"]["department_id"]
    up_res = await client.post(
        "/api/documents/upload",
        headers=_headers(cadmin["access_token"]),
        data={
            "title": "Press X200 Hydraulic Schematic",
            "doc_type": "drawing",
            "department_id": mech_dept_id,
        },
        files={"file": ("press_x200.png", _make_test_png(64, 48), "image/png")},
    )
    assert up_res.status_code == 201, up_res.text
    doc_id = uuid.UUID(up_res.json()["document"]["id"])
    ver_id = uuid.UUID(up_res.json()["version"]["id"])
    created_doc_ids.append(doc_id)
    tracked_ver_ids.append(ver_id)

    # 1. Platform Operator blocked across all drawing routes (403)
    assert (
        await client.get("/api/drawings/assets", headers=_headers(platform_admin["access_token"]))
    ).status_code == 403
    assert (
        await client.get(
            f"/api/drawings/versions/{ver_id}/asset",
            headers=_headers(platform_admin["access_token"]),
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/drawings/versions/{ver_id}/annotations",
            headers=_headers(platform_admin["access_token"]),
            json={
                "label": "Blocked",
                "coordinates": {"x": 0.2, "y": 0.3},
            },
        )
    ).status_code == 403

    # 2. Asset listing and detail report PNG dimensions accurately
    assets_res = await client.get(
        "/api/drawings/assets?only_images=true",
        headers=_headers(mgr["access_token"]),
    )
    assert assets_res.status_code == 200, assets_res.text
    asset = next(a for a in assets_res.json() if a["document_version_id"] == str(ver_id))
    assert asset["is_image"] is True
    assert asset["image_width"] == 64
    assert asset["image_height"] == 48
    assert asset["annotation_count"] == 0

    # 3. Manager creates annotation; CAD reads (can_edit=False) but cannot edit/delete (403)
    ann_res = await client.post(
        f"/api/drawings/versions/{ver_id}/annotations",
        headers=_headers(mgr["access_token"]),
        json={
            "annotation_type": "box",
            "label": "Valve <script>alert(1)</script>",
            "note": "Check flange bolt torque 420 Nm.",
            "color": "#2563eb",
            "coordinates": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.25, "page_number": 1},
            "tags": ["Valve", "safety", "VALVE"],
        },
    )
    assert ann_res.status_code == 201, ann_res.text
    ann = ann_res.json()
    ann_id = uuid.UUID(ann["id"])
    assert ann["tags"] == ["valve", "safety"]
    assert ann["color"] == "#2563EB"
    assert ann["can_edit"] is True

    cad_list = (
        await client.get(
            f"/api/drawings/versions/{ver_id}/annotations",
            headers=_headers(cad["access_token"]),
        )
    ).json()
    assert len(cad_list) == 1 and cad_list[0]["can_edit"] is False
    assert (
        await client.patch(
            f"/api/drawings/annotations/{ann_id}",
            headers=_headers(cad["access_token"]),
            json={"status": "resolved"},
        )
    ).status_code == 403
    assert (
        await client.delete(
            f"/api/drawings/annotations/{ann_id}",
            headers=_headers(cad["access_token"]),
        )
    ).status_code == 403

    # 4. Creator updates annotation; Quality Director (cross-dept drawing grant) adds own pin
    upd_res = await client.patch(
        f"/api/drawings/annotations/{ann_id}",
        headers=_headers(mgr["access_token"]),
        json={"status": "resolved", "note": "Verified after re-torque."},
    )
    assert upd_res.status_code == 200, upd_res.text
    assert upd_res.json()["status"] == "resolved"

    qdir_ann_res = await client.post(
        f"/api/drawings/versions/{ver_id}/annotations",
        headers=_headers(qdir["access_token"]),
        json={
            "annotation_type": "pin",
            "label": "QA Seal Check",
            "note": "Stamp QA inspection tag here.",
            "coordinates": {"x": 0.75, "y": 0.4, "page_number": 1},
        },
    )
    assert qdir_ann_res.status_code == 201, qdir_ann_res.text
    qdir_ann_id = uuid.UUID(qdir_ann_res.json()["id"])

    # 5. Finance and other tenant get uniform 404 across asset, list, single, SVG, suggest
    for token in (fin["access_token"], kova_lead["access_token"]):
        assert (
            await client.get(f"/api/drawings/versions/{ver_id}/asset", headers=_headers(token))
        ).status_code == 404
        assert (
            await client.get(
                f"/api/drawings/versions/{ver_id}/annotations", headers=_headers(token)
            )
        ).status_code == 404
        assert (
            await client.get(f"/api/drawings/annotations/{ann_id}", headers=_headers(token))
        ).status_code == 404
        assert (
            await client.get(
                f"/api/drawings/versions/{ver_id}/overlay.svg", headers=_headers(token)
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/drawings/versions/{ver_id}/suggest-notes", headers=_headers(token)
            )
        ).status_code == 404

    # 6. SVG overlay escapes user text and sends nosniff + attachment headers
    svg_res = await client.get(
        f"/api/drawings/versions/{ver_id}/overlay.svg?page_number=1",
        headers=_headers(mgr["access_token"]),
    )
    assert svg_res.status_code == 200, svg_res.text
    assert svg_res.headers["content-type"].startswith("image/svg+xml")
    assert svg_res.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in svg_res.headers["content-disposition"]
    assert "<script>" not in svg_res.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in svg_res.text

    # 7. Content Admin deletes annotations and audit logs record full lifecycle
    assert (
        await client.delete(
            f"/api/drawings/annotations/{qdir_ann_id}",
            headers=_headers(cadmin["access_token"]),
        )
    ).status_code == 204
    assert (
        await client.delete(
            f"/api/drawings/annotations/{ann_id}",
            headers=_headers(cadmin["access_token"]),
        )
    ).status_code == 204

    logs = (
        await client.get("/api/org/audit-logs?limit=25", headers=_headers(cadmin["access_token"]))
    ).json()
    actions = {entry["action"] for entry in logs}
    assert {
        "drawing_annotation.created",
        "drawing_annotation.updated",
        "drawing_annotation.deleted",
    } <= actions


@pytest.mark.asyncio
async def test_rls_blocks_unauthorized_reads_pending_inserts_and_ai_suggest(
    drawing_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves migration 0019 RLS blocks unauthorized SQL reads/inserts and tests BYOK vision."""
    client, owner_factory, app_factory, created_doc_ids, tracked_ver_ids = drawing_client
    settings = get_settings()

    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    mgr = await _login(client, "COMP003", "AST_MGR")
    mech_dept_id = mgr["session"]["department_id"]

    # Approved image uploaded by Content Admin
    approved_up = await client.post(
        "/api/documents/upload",
        headers=_headers(cadmin["access_token"]),
        data={
            "title": "Approved Pump Diagram",
            "doc_type": "drawing",
            "department_id": mech_dept_id,
        },
        files={"file": ("pump.png", _make_test_png(32, 24), "image/png")},
    )
    assert approved_up.status_code == 201, approved_up.text
    approved_doc_id = uuid.UUID(approved_up.json()["document"]["id"])
    approved_ver_id = uuid.UUID(approved_up.json()["version"]["id"])
    created_doc_ids.append(approved_doc_id)
    tracked_ver_ids.append(approved_ver_id)

    # Pending revision uploaded by Manager (CAD must not be able to annotate it)
    pending_up = await client.post(
        "/api/documents/upload",
        headers=_headers(mgr["access_token"]),
        data={"title": "Pending Valve Sketch", "doc_type": "drawing"},
        files={"file": ("pending_sketch.png", _make_test_png(20, 20), "image/png")},
    )
    assert pending_up.status_code == 201, pending_up.text
    pending_doc_id = uuid.UUID(pending_up.json()["document"]["id"])
    pending_ver_id = uuid.UUID(pending_up.json()["version"]["id"])
    created_doc_ids.append(pending_doc_id)
    tracked_ver_ids.append(pending_ver_id)

    # Manager adds annotation on approved diagram
    ann_res = await client.post(
        f"/api/drawings/versions/{approved_ver_id}/annotations",
        headers=_headers(mgr["access_token"]),
        json={"label": "Check Gasket", "coordinates": {"x": 0.4, "y": 0.6}},
    )
    assert ann_res.status_code == 201
    ann_id = uuid.UUID(ann_res.json()["id"])

    # Invalid box exceeding canvas bounds -> 422
    bad_box = await client.post(
        f"/api/drawings/versions/{approved_ver_id}/annotations",
        headers=_headers(mgr["access_token"]),
        json={
            "annotation_type": "box",
            "label": "Out of bounds",
            "coordinates": {"x": 0.8, "y": 0.2, "width": 0.5, "height": 0.2},
        },
    )
    assert bad_box.status_code == 422

    # Direct SQL RLS check: Finance gets 0 rows on Mechanical annotation
    async with owner_factory() as db:
        ast = (await db.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()
        mech = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Mechanical & Product Engineering",
                )
            )
        ).scalar_one()
        fin_dept = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Finance & Accounts",
                )
            )
        ).scalar_one()
        ast_fin = (
            await db.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_FIN"
                )
            )
        ).scalar_one()
        ast_cad = (
            await db.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_CAD"
                )
            )
        ).scalar_one()

    fin_ctx = DbSecurityContext(
        tenant_id=ast.id,
        employee_id=ast_fin.id,
        role_type="employee",
        active_department_id=fin_dept.id,
        authorized_department_ids=[fin_dept.id],
    )
    async for db in get_scoped_session(app_factory, fin_ctx):
        rows = (await db.execute(select(DrawingAnnotation))).scalars().all()
        assert all(r.id != ann_id for r in rows)

    # Direct SQL RLS check: CAD cannot insert annotation onto Manager's pending upload
    cad_ctx = DbSecurityContext(
        tenant_id=ast.id,
        employee_id=ast_cad.id,
        role_type="employee",
        active_department_id=mech.id,
        authorized_department_ids=[mech.id],
    )
    with pytest.raises(DBAPIError):
        async for db in get_scoped_session(app_factory, cad_ctx):
            db.add(
                DrawingAnnotation(
                    tenant_id=ast.id,
                    department_id=mech.id,
                    document_version_id=pending_ver_id,
                    created_by=ast_cad.id,
                    annotation_data={"label": "Blocked pending insert"},
                )
            )
            await db.flush()

    # BYOK Claude vision suggest-notes (preview only, clamped coordinates, malformed -> 502)
    clients_queue: list[_FakeAnthropicClient] = [
        _FakeAnthropicClient(
            [
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            type="text",
                            text=(
                                '[{"annotation_type":"callout","label":"Inlet Flange",'
                                '"note":"Verify gasket compression bolts.",'
                                '"x":1.4,"y":-0.2,"confidence":"high"}]'
                            ),
                        )
                    ],
                    usage=_make_usage(210, 55),
                )
            ]
        ),
        _FakeAnthropicClient(
            [
                SimpleNamespace(
                    content=[SimpleNamespace(type="text", text="Not valid JSON at all.")],
                    usage=_make_usage(120, 12),
                )
            ]
        ),
    ]

    def _factory_override():
        def _build(_api_key: str) -> _FakeAnthropicClient:
            return clients_queue.pop(0)

        return _build

    app.dependency_overrides[get_anthropic_client_factory] = _factory_override

    suggest_res = await client.post(
        f"/api/drawings/versions/{approved_ver_id}/suggest-notes",
        headers=_headers(mgr["access_token"]),
        json={"prompt": "Highlight seal inspection points", "max_suggestions": 3},
    )
    assert suggest_res.status_code == 200, suggest_res.text
    sbody = suggest_res.json()
    assert sbody["analysis_mode"] == "vision"
    assert sbody["saved"] is False
    assert len(sbody["suggestions"]) == 1
    assert sbody["suggestions"][0]["x"] == 1.0
    assert sbody["suggestions"][0]["y"] == 0.0

    bad_ai_res = await client.post(
        f"/api/drawings/versions/{approved_ver_id}/suggest-notes",
        headers=_headers(mgr["access_token"]),
    )
    assert bad_ai_res.status_code == 502

    monkeypatch.setattr(settings, "anthropic_api_key", "")
    no_key_res = await client.post(
        f"/api/drawings/versions/{approved_ver_id}/suggest-notes",
        headers=_headers(mgr["access_token"]),
    )
    assert no_key_res.status_code == 503