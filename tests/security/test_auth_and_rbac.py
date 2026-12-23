import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database.models import Department, Tenant
from app.database.session import create_engine_and_sessionmaker
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


@pytest_asyncio.fixture
async def api_client(monkeypatch: pytest.MonkeyPatch):
    """Provide an AsyncClient wired to FastAPI with live PostgreSQL and Redis state."""
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_admin_password", TEST_PLATFORM_PASSWORD)

    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.db_engine = engine
    app.state.db_session_factory = session_factory
    app.state.redis_client = redis_client

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client

    await redis_client.aclose()
    await engine.dispose()


async def _get_asteron_department_ids() -> dict[str, str]:
    settings = get_settings()
    engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    try:
        async with owner_factory() as session:
            ast = (await session.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()
            depts = (
                await session.execute(
                    select(Department).where(Department.tenant_id == ast.id)
                )
            ).scalars().all()
            return {d.name: str(d.id) for d in depts}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_employee_code_login_and_tenant_isolation(api_client: AsyncClient) -> None:
    """Employees sign in with Employee ID; email login and wrong-tenant logins are rejected."""
    by_code = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP003", "employee_code": "AST_MGR", "password": "Password123!"},
    )
    assert by_code.status_code == 200
    assert by_code.json()["session"]["employee_code"] == "AST_MGR"

    by_email = await api_client.post(
        "/api/auth/login",
        json={
            "tenant_code": "COMP003",
            "employee_code": "rohan@asteron.example",
            "password": "Password123!",
        },
    )
    assert by_email.status_code == 401

    wrong_tenant = await api_client.post(
        "/api/auth/login",
        json={
            "tenant_code": "COMP001",
            "employee_code": "AST_MGR",
            "password": "Password123!",
        },
    )
    assert wrong_tenant.status_code == 401


@pytest.mark.asyncio
async def test_curated_upload_and_cross_department_permissions(api_client: AsyncClient) -> None:
    """Managers/Directors receive standing/scoped grants and upload rights; CAD Engineer is view-only."""
    depts = await _get_asteron_department_ids()

    mgr_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP003", "employee_code": "AST_MGR", "password": "Password123!"},
    )
    assert mgr_res.status_code == 200
    mgr_body = mgr_res.json()
    mgr_perms = set(mgr_body["session"]["effective_permissions"])
    assert "documents:home_department_read" in mgr_perms
    assert "documents:upload" in mgr_perms
    assert "feedback:submit" in mgr_perms
    assert (
        await api_client.get(
            "/api/auth/check/document-upload",
            headers={"Authorization": f"Bearer {mgr_body['access_token']}"},
        )
    ).status_code == 200

    switch_denied = await api_client.post(
        "/api/auth/active-department",
        headers={"Authorization": f"Bearer {mgr_body['access_token']}"},
        json={"department_id": depts["Finance & Accounts"]},
    )
    assert switch_denied.status_code == 403

    cad_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP003", "employee_code": "AST_CAD", "password": "Password123!"},
    )
    assert cad_res.status_code == 200
    cad_body = cad_res.json()
    cad_perms = set(cad_body["session"]["effective_permissions"])
    assert "documents:home_department_read" in cad_perms
    assert "feedback:submit" in cad_perms
    assert "documents:upload" not in cad_perms
    assert (
        await api_client.get(
            "/api/auth/check/document-upload",
            headers={"Authorization": f"Bearer {cad_body['access_token']}"},
        )
    ).status_code == 403

    qdir_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP003", "employee_code": "AST_QDIR", "password": "Password123!"},
    )
    assert qdir_res.status_code == 200
    qdir_session = qdir_res.json()["session"]
    assert "documents:cross_department_read" in qdir_session["effective_permissions"]
    assert "feedback:submit" in qdir_session["effective_permissions"]
    assert any(
        g["target_department_id"] == depts["Mechanical & Product Engineering"]
        and g["allowed_doc_types"] == ["drawing", "sop"]
        for g in qdir_session["cross_department_grants"]
    )

    maint_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP003", "employee_code": "AST_MAINT", "password": "Password123!"},
    )
    assert maint_res.status_code == 200
    maint_session = maint_res.json()["session"]
    assert "documents:case_or_project_read" in maint_session["effective_permissions"]
    assert "project:press-x200" in maint_session["authorized_scope_keys"]


@pytest.mark.asyncio
async def test_executive_scope_and_platform_operator_boundaries(api_client: AsyncClient) -> None:
    """Kova CTO gets executive read; Platform Operator manages tenants; Content Admin owns org."""
    settings = get_settings()

    cto_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP001", "employee_code": "KOVA_CTO", "password": "Password123!"},
    )
    assert cto_res.status_code == 200
    cto_session = cto_res.json()["session"]
    assert cto_session["role_type"] == "employee"
    assert cto_session["workspace_route"] == "/workspace"
    assert "documents:executive_scope_read" in cto_session["effective_permissions"]
    assert "feedback:submit" in cto_session["effective_permissions"]
    assert len(cto_session["cross_department_grants"]) == 4

    legacy_admin_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP001", "employee_code": "KOVA_ADMIN", "password": "Password123!"},
    )
    assert legacy_admin_res.status_code == 401

    platform_res = await api_client.post(
        "/api/auth/login",
        json={
            "employee_code": settings.platform_admin_code,
            "password": settings.platform_admin_password,
        },
    )
    assert platform_res.status_code == 200
    platform_body = platform_res.json()
    platform_headers = {"Authorization": f"Bearer {platform_body['access_token']}"}
    assert platform_body["session"]["tenant_code"] == "PLATFORM"
    assert platform_body["session"]["workspace_route"] == "/super-admin"
    assert set(platform_body["session"]["effective_permissions"]) == {"platform:manage_tenants"}
    assert "feedback:submit" not in platform_body["session"]["effective_permissions"]
    assert (
        await api_client.get("/api/platform/tenants", headers=platform_headers)
    ).status_code == 200
    assert (
        await api_client.get("/api/auth/check/org-admin", headers=platform_headers)
    ).status_code == 403
    assert (
        await api_client.get("/api/auth/check/document-upload", headers=platform_headers)
    ).status_code == 403

    cadmin_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP001", "employee_code": "KOVA_CADMIN", "password": "Password123!"},
    )
    assert cadmin_res.status_code == 200
    cadmin_body = cadmin_res.json()
    cadmin_headers = {"Authorization": f"Bearer {cadmin_body['access_token']}"}
    assert cadmin_body["session"]["workspace_route"] == "/content-admin"
    assert (
        await api_client.get("/api/auth/check/org-admin", headers=cadmin_headers)
    ).status_code == 200
    assert (
        await api_client.get("/api/platform/tenants", headers=cadmin_headers)
    ).status_code == 403


@pytest.mark.asyncio
async def test_healthcare_scoped_patient_access_and_logout_revocation(api_client: AsyncClient) -> None:
    """Navjeevan Senior Consultant gets patient:case-881 scope; logout revokes JWT immediately."""
    doc_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP002", "employee_code": "NAV_DOC", "password": "Password123!"},
    )
    assert doc_res.status_code == 200
    doc_session = doc_res.json()["session"]
    assert "documents:case_or_project_read" in doc_session["effective_permissions"]
    assert "patient:case-881" in doc_session["authorized_scope_keys"]

    cadmin_res = await api_client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP002", "employee_code": "NAV_CADMIN", "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {cadmin_res.json()['access_token']}"}
    assert (await api_client.get("/api/auth/me", headers=headers)).status_code == 200
    assert (await api_client.post("/api/auth/logout", headers=headers)).status_code == 204
    assert (await api_client.get("/api/auth/me", headers=headers)).status_code == 401