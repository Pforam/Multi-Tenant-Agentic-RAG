import uuid

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.database.session import create_engine_and_sessionmaker
from app.main import app


@pytest_asyncio.fixture
async def api_client():
    """Provide an HTTPX AsyncClient wired to live PostgreSQL and Redis state."""
    settings = get_settings()
    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)

    app.state.db_engine = app_engine
    app.state.db_session_factory = app_factory
    app.state.redis_client = redis_client

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, owner_factory
    finally:
        await redis_client.aclose()
        await app_engine.dispose()
        await owner_engine.dispose()


async def _login(
    client: AsyncClient, tenant_code: str, employee_code: str, password: str = "Password123!"
) -> str:
    res = await client.post(
        "/api/auth/login",
        json={
            "tenant_code": tenant_code,
            "employee_code": employee_code,
            "password": password,
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_super_admin_department_tenant_quota_and_audit_lifecycle(api_client) -> None:
    """Super Admin creates a department, updates tenant token quota, and verifies hash-chained audit logs."""
    client, owner_factory = api_client
    token = await _login(client, "COMP003", "AST_ADMIN")
    headers = _auth_headers(token)
    dept_code = f"ROB_{uuid.uuid4().hex[:6].upper()}"

    initial_quota = (await client.get("/api/org/quota", headers=headers)).json()

    try:
        create_res = await client.post(
            "/api/org/departments",
            headers=headers,
            json={"code": dept_code, "name": "Robotics & Vision Systems"},
        )
        assert create_res.status_code == 201, create_res.text
        dept = create_res.json()
        assert dept["code"] == dept_code
        assert dept["is_active"] is True

        quota_res = await client.put(
            "/api/org/quota",
            headers=headers,
            json={"daily_token_limit": 1_500_000, "monthly_token_limit": 30_000_000},
        )
        assert quota_res.status_code == 200, quota_res.text
        assert quota_res.json()["daily_token_limit"] == 1_500_000
        assert quota_res.json()["monthly_token_limit"] == 30_000_000

        logs_res = await client.get("/api/org/audit-logs?limit=10", headers=headers)
        assert logs_res.status_code == 200, logs_res.text
        logs = logs_res.json()
        actions = {entry["action"] for entry in logs}
        assert "department.created" in actions
        assert "tenant_quota.updated" in actions
        assert len(logs[0]["entry_hash"]) == 64
    finally:
        await client.put(
            "/api/org/quota",
            headers=headers,
            json={
                "daily_token_limit": initial_quota["daily_token_limit"],
                "monthly_token_limit": initial_quota["monthly_token_limit"],
            },
        )
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM org_admin_schema.departments WHERE code = :code"),
                {"code": dept_code},
            )


@pytest.mark.asyncio
async def test_super_admin_role_tiers_cross_dept_and_scoped_grants(api_client) -> None:
    """Super Admin creates a custom lead role with boolean capability flags and role-bound grants."""
    client, owner_factory = api_client
    token = await _login(client, "COMP003", "AST_ADMIN")
    headers = _auth_headers(token)

    depts_res = await client.get("/api/org/departments", headers=headers)
    assert depts_res.status_code == 200
    depts_by_name = {d["name"]: d for d in depts_res.json()}
    mech_dept = depts_by_name["Mechanical & Product Engineering"]
    qual_dept = depts_by_name["Quality Control & Quality Assurance"]

    role_code = f"MECH_LEAD_{uuid.uuid4().hex[:6].upper()}"
    role_id: str | None = None

    try:
        # Attempt to create a role with reserved super_admin tier -> 403 Forbidden
        bad_role = await client.post(
            "/api/org/roles",
            headers=headers,
            json={
                "scope": "department",
                "department_id": mech_dept["id"],
                "code": role_code,
                "name": "Escalated Lead",
                "role_tier": "super_admin",
            },
        )
        assert bad_role.status_code == 403

        # Create valid custom department lead role
        role_res = await client.post(
            "/api/org/roles",
            headers=headers,
            json={
                "scope": "department",
                "department_id": mech_dept["id"],
                "code": role_code,
                "name": "Cell Lead Engineer",
                "role_tier": "lead",
                "can_upload": True,
                "can_download": True,
            },
        )
        assert role_res.status_code == 201, role_res.text
        role_id = role_res.json()["id"]
        assert role_res.json()["can_upload"] is True

        # Attach role-bound cross-department grant (Quality SOPs only)
        cross_res = await client.post(
            "/api/org/cross-department-grants",
            headers=headers,
            json={
                "source_role_id": role_id,
                "grant_type": "cross_department",
                "target_department_id": qual_dept["id"],
                "allowed_doc_types": ["sop"],
                "can_download": True,
                "can_search_rag": True,
            },
        )
        assert cross_res.status_code == 201, cross_res.text
        grant_id = cross_res.json()["id"]
        assert cross_res.json()["allowed_doc_types"] == ["sop"]

        # Attach role-bound CASE_OR_PROJECT_READ grant
        scoped_res = await client.post(
            "/api/org/scoped-grants",
            headers=headers,
            json={
                "role_id": role_id,
                "scope_key": "project:cell-automation-09",
                "target_department_id": qual_dept["id"],
            },
        )
        assert scoped_res.status_code == 201, scoped_res.text
        scoped_id = scoped_res.json()["id"]

        assert (
            await client.delete(f"/api/org/cross-department-grants/{grant_id}", headers=headers)
        ).status_code == 204
        assert (
            await client.delete(f"/api/org/scoped-grants/{scoped_id}", headers=headers)
        ).status_code == 204
    finally:
        if role_id is not None:
            async with owner_factory() as session, session.begin():
                await session.execute(
                    text("DELETE FROM org_admin_schema.roles WHERE id = :id"),
                    {"id": uuid.UUID(role_id)},
                )


@pytest.mark.asyncio
async def test_employee_onboarding_and_login_session(api_client) -> None:
    """Onboarded employee receives single role + department and condition-derived permissions on login."""
    client, owner_factory = api_client
    admin_token = await _login(client, "COMP001", "KOVA_ADMIN")
    headers = _auth_headers(admin_token)

    depts = (await client.get("/api/org/departments", headers=headers)).json()
    eng_dept = next(d for d in depts if d["name"] == "Engineering & Software Development")
    roles = (await client.get("/api/org/roles", headers=headers)).json()
    tech_lead_role = next(
        r for r in roles if r["department_id"] == eng_dept["id"] and r["name"] == "Technical Lead"
    )

    emp_code = f"KOVA_NEW_{uuid.uuid4().hex[:5].upper()}"
    emp_id: str | None = None

    try:
        emp_res = await client.post(
            "/api/org/employees",
            headers=headers,
            json={
                "employee_code": emp_code,
                "full_name": "Meera Kulkarni",
                "email": f"{emp_code.lower()}@kova.example",
                "initial_password": "StrongPassword#2026",
                "role_id": tech_lead_role["id"],
                "department_id": eng_dept["id"],
            },
        )
        assert emp_res.status_code == 201, emp_res.text
        emp_id = emp_res.json()["id"]
        assert emp_res.json()["department_id"] == eng_dept["id"]
        assert emp_res.json()["role_id"] == tech_lead_role["id"]

        login_res = await client.post(
            "/api/auth/login",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "password": "StrongPassword#2026",
            },
        )
        assert login_res.status_code == 200, login_res.text
        perms = set(login_res.json()["session"]["effective_permissions"])
        assert "documents:upload" in perms
        assert "feedback:submit" in perms
    finally:
        if emp_id is not None:
            async with owner_factory() as session, session.begin():
                await session.execute(
                    text("DELETE FROM org_admin_schema.employees WHERE id = :id"),
                    {"id": uuid.UUID(emp_id)},
                )


@pytest.mark.asyncio
async def test_non_super_admin_and_cross_tenant_boundaries(api_client) -> None:
    """Content Admins and Employees receive 403; Super Admins cannot view other tenants."""
    client, _ = api_client

    cadmin_token = await _login(client, "COMP003", "AST_CADMIN")
    mgr_token = await _login(client, "COMP003", "AST_MGR")
    kova_admin_token = await _login(client, "COMP001", "KOVA_ADMIN")

    assert (
        await client.get("/api/org/departments", headers=_auth_headers(cadmin_token))
    ).status_code == 403
    assert (
        await client.get("/api/org/employees", headers=_auth_headers(mgr_token))
    ).status_code == 403

    kova_depts = (
        await client.get("/api/org/departments", headers=_auth_headers(kova_admin_token))
    ).json()
    kova_names = {d["name"] for d in kova_depts}
    assert "Engineering & Software Development" in kova_names
    assert "Mechanical & Product Engineering" not in kova_names