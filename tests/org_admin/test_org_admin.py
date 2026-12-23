import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.database.session import create_engine_and_sessionmaker
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


@pytest_asyncio.fixture
async def api_client(monkeypatch: pytest.MonkeyPatch):
    """Provide an HTTPX AsyncClient wired to live PostgreSQL and Redis state."""
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_admin_password", TEST_PLATFORM_PASSWORD)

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
    client: AsyncClient,
    tenant_code: str | None,
    employee_code: str,
    password: str = "Password123!",
) -> str:
    payload: dict[str, str] = {
        "employee_code": employee_code,
        "password": password,
    }
    if tenant_code is not None:
        payload["tenant_code"] = tenant_code
    res = await client.post("/api/auth/login", json=payload)
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_content_admin_department_tenant_quota_and_audit_lifecycle(api_client) -> None:
    """Content Admin creates a department, updates token quota, and checks audit logs."""
    client, owner_factory = api_client
    token = await _login(client, "COMP003", "AST_CADMIN")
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
async def test_content_admin_role_tiers_cross_dept_and_scoped_grants(api_client) -> None:
    """Content Admin creates custom lead roles and grants; blocks admin-tier escalation."""
    client, owner_factory = api_client
    token = await _login(client, "COMP003", "AST_CADMIN")
    headers = _auth_headers(token)

    depts_res = await client.get("/api/org/departments", headers=headers)
    assert depts_res.status_code == 200
    depts_by_name = {d["name"]: d for d in depts_res.json()}
    mech_dept = depts_by_name["Mechanical & Product Engineering"]
    qual_dept = depts_by_name["Quality Control & Quality Assurance"]

    role_code = f"MECH_LEAD_{uuid.uuid4().hex[:6].upper()}"
    role_id: str | None = None

    try:
        for disallowed_tier in ("super_admin", "content_admin"):
            bad_role = await client.post(
                "/api/org/roles",
                headers=headers,
                json={
                    "scope": "department",
                    "department_id": mech_dept["id"],
                    "code": role_code,
                    "name": f"Escalated {disallowed_tier}",
                    "role_tier": disallowed_tier,
                },
            )
            assert bad_role.status_code == 403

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
async def test_passwordless_onboarding_activation_reset_and_session_purge(api_client) -> None:
    """Content Admin onboards without a password; user activates, resets, and loses stale tokens."""
    client, owner_factory = api_client
    admin_token = await _login(client, "COMP001", "KOVA_CADMIN")
    headers = _auth_headers(admin_token)

    depts = (await client.get("/api/org/departments", headers=headers)).json()
    eng_dept = next(d for d in depts if d["name"] == "Engineering & Software Development")
    roles = (await client.get("/api/org/roles", headers=headers)).json()
    tech_lead_role = next(
        r for r in roles if r["department_id"] == eng_dept["id"] and r["name"] == "Technical Lead"
    )
    sw_eng_role = next(
        r for r in roles if r["department_id"] == eng_dept["id"] and r["name"] == "Software Engineer"
    )

    emp_code = f"KOVA_NEW_{uuid.uuid4().hex[:5].upper()}"
    emp_id: str | None = None

    try:
        # 1. Content Admin creates employee without password -> receives one-time activation code
        emp_res = await client.post(
            "/api/org/employees",
            headers=headers,
            json={
                "employee_code": emp_code,
                "full_name": "Meera Kulkarni",
                "email": f"{emp_code.lower()}@kova.example",
                "role_id": tech_lead_role["id"],
                "department_id": eng_dept["id"],
            },
        )
        assert emp_res.status_code == 201, emp_res.text
        body = emp_res.json()
        emp_id = body["id"]
        activation_code = body["activation_code"]
        assert body["is_activated"] is False
        assert len(activation_code) == 9

        # 2. Direct login before activation fails with 401
        pre_login = await client.post(
            "/api/auth/login",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "password": "MyPrivatePass#2026",
            },
        )
        assert pre_login.status_code == 401

        # 3. Employee sets their own private password using Employee ID + one-time code
        act_res = await client.post(
            "/api/auth/activate",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "activation_code": activation_code,
                "new_password": "MyPrivatePass#2026",
            },
        )
        assert act_res.status_code == 200, act_res.text
        first_token = act_res.json()["access_token"]
        assert "documents:upload" in act_res.json()["session"]["effective_permissions"]

        # 4. Reusing the same activation code is rejected
        reuse_res = await client.post(
            "/api/auth/activate",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "activation_code": activation_code,
                "new_password": "AnotherPassword#2026",
            },
        )
        assert reuse_res.status_code == 401

        # 5. Content Admin demotes employee from Lead to Staff -> stale session revoked immediately
        demote_res = await client.patch(
            f"/api/org/employees/{emp_id}",
            headers=headers,
            json={"role_id": sw_eng_role["id"]},
        )
        assert demote_res.status_code == 200
        assert (
            await client.get("/api/auth/me", headers=_auth_headers(first_token))
        ).status_code == 401

        # 6. Employee logs back in with Employee ID and has updated Staff permissions (no upload)
        relogin_res = await client.post(
            "/api/auth/login",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "password": "MyPrivatePass#2026",
            },
        )
        assert relogin_res.status_code == 200
        second_token = relogin_res.json()["access_token"]
        assert "documents:upload" not in relogin_res.json()["session"]["effective_permissions"]

        # 7. Forgotten password: Content Admin issues reset code -> old password & session revoked
        reset_res = await client.post(
            f"/api/org/employees/{emp_id}/reset-code",
            headers=headers,
        )
        assert reset_res.status_code == 200
        reset_code = reset_res.json()["activation_code"]
        assert (
            await client.get("/api/auth/me", headers=_auth_headers(second_token))
        ).status_code == 401

        # 8. Employee activates new password with reset code
        reactivate_res = await client.post(
            "/api/auth/activate",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "activation_code": reset_code,
                "new_password": "BrandNewPass#2026",
            },
        )
        assert reactivate_res.status_code == 200

        # 9. Expired contractor access_expires_at blocks login automatically
        expired_time = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        exp_res = await client.patch(
            f"/api/org/employees/{emp_id}",
            headers=headers,
            json={"access_expires_at": expired_time},
        )
        assert exp_res.status_code == 200
        expired_login = await client.post(
            "/api/auth/login",
            json={
                "tenant_code": "COMP001",
                "employee_code": emp_code,
                "password": "BrandNewPass#2026",
            },
        )
        assert expired_login.status_code == 401
    finally:
        if emp_id is not None:
            async with owner_factory() as session, session.begin():
                await session.execute(
                    text("DELETE FROM org_admin_schema.employees WHERE id = :id"),
                    {"id": uuid.UUID(emp_id)},
                )


@pytest.mark.asyncio
async def test_non_content_admin_platform_operator_and_cross_tenant_boundaries(api_client) -> None:
    """Platform Operator stays out of tenant org APIs; Content Admins stay tenant-isolated."""
    client, _ = api_client
    settings = get_settings()

    legacy_res = await client.post(
        "/api/auth/login",
        json={"tenant_code": "COMP001", "employee_code": "KOVA_ADMIN", "password": "Password123!"},
    )
    assert legacy_res.status_code == 401

    platform_token = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    ast_cadmin_token = await _login(client, "COMP003", "AST_CADMIN")
    kova_cadmin_token = await _login(client, "COMP001", "KOVA_CADMIN")
    mgr_token = await _login(client, "COMP003", "AST_MGR")

    # Platform Operator manages tenants/counts only, not org-level records
    assert (
        await client.get("/api/org/departments", headers=_auth_headers(platform_token))
    ).status_code == 403
    assert (
        await client.get("/api/org/employees", headers=_auth_headers(platform_token))
    ).status_code == 403

    tenants_res = await client.get("/api/platform/tenants", headers=_auth_headers(platform_token))
    assert tenants_res.status_code == 200, tenants_res.text
    by_code = {t["code"]: t for t in tenants_res.json()}
    assert {"COMP001", "COMP002", "COMP003"} <= set(by_code)
    for code, min_active in (("COMP001", 4), ("COMP002", 3), ("COMP003", 6)):
        assert by_code[code]["employee_count"] >= by_code[code]["active_employee_count"]
        assert by_code[code]["active_employee_count"] >= min_active

    # Content Admins and Employees cannot access platform tenant endpoints
    assert (
        await client.get("/api/platform/tenants", headers=_auth_headers(ast_cadmin_token))
    ).status_code == 403
    assert (
        await client.get("/api/platform/tenants", headers=_auth_headers(mgr_token))
    ).status_code == 403
    assert (
        await client.get("/api/org/employees", headers=_auth_headers(mgr_token))
    ).status_code == 403

    # Content Admin only sees departments inside their own tenant
    kova_depts = (
        await client.get("/api/org/departments", headers=_auth_headers(kova_cadmin_token))
    ).json()
    kova_names = {d["name"] for d in kova_depts}
    assert "Engineering & Software Development" in kova_names
    assert "Mechanical & Product Engineering" not in kova_names