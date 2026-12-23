import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.database.models import Department, Document, Employee, Feedback, Tenant
from app.database.session import (
    DbSecurityContext,
    create_engine_and_sessionmaker,
    get_scoped_session,
)
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


@pytest_asyncio.fixture
async def feedback_client(monkeypatch: pytest.MonkeyPatch):
    """Provide an HTTPX AsyncClient and temporary Asteron docs cleaned up after each test."""
    settings = get_settings()
    monkeypatch.setattr(settings, "platform_admin_password", TEST_PLATFORM_PASSWORD)

    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)

    app.state.db_engine = app_engine
    app.state.db_session_factory = app_factory
    app.state.redis_client = redis_client

    created_feedback_ids: list[uuid.UUID] = []
    created_doc_ids: list[uuid.UUID] = []

    async with owner_factory() as db, db.begin():
        ast = (await db.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()
        mech = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Mechanical & Product Engineering",
                )
            )
        ).scalar_one()
        fin = (
            await db.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Finance & Accounts",
                )
            )
        ).scalar_one()
        ast_mgr = (
            await db.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id,
                    Employee.employee_code == "AST_MGR",
                )
            )
        ).scalar_one()
        ast_cad = (
            await db.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id,
                    Employee.employee_code == "AST_CAD",
                )
            )
        ).scalar_one()

        drawing_id = uuid.uuid4()
        spec_id = uuid.uuid4()
        budget_id = uuid.uuid4()
        created_doc_ids.extend([drawing_id, spec_id, budget_id])

        db.add_all(
            [
                Document(
                    id=drawing_id,
                    tenant_id=ast.id,
                    department_id=mech.id,
                    title="Phase11 Test Drawing",
                    doc_type="drawing",
                    scope_key="project:press-x200",
                    status="approved",
                    uploaded_by=ast_mgr.id,
                ),
                Document(
                    id=spec_id,
                    tenant_id=ast.id,
                    department_id=mech.id,
                    title="Phase11 Scoped Spec",
                    doc_type="specification",
                    scope_key="project:press-x200",
                    status="approved",
                    uploaded_by=ast_mgr.id,
                ),
                Document(
                    id=budget_id,
                    tenant_id=ast.id,
                    department_id=mech.id,
                    title="Phase11 Internal Cost Sheet",
                    doc_type="report",
                    status="approved",
                    uploaded_by=ast_mgr.id,
                ),
            ]
        )

    entities = {
        "ast_id": ast.id,
        "mech_id": mech.id,
        "fin_id": fin.id,
        "ast_cad_id": ast_cad.id,
        "drawing_id": drawing_id,
        "spec_id": spec_id,
        "budget_id": budget_id,
    }

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, owner_factory, app_factory, entities, created_feedback_ids
    finally:
        async with owner_factory() as db, db.begin():
            for fid in created_feedback_ids:
                await db.execute(
                    text(
                        "DELETE FROM knowledge_admin_schema.approval_records "
                        "WHERE target_type = 'feedback' AND target_id = :id"
                    ),
                    {"id": fid},
                )
                await db.execute(
                    text("DELETE FROM knowledge_admin_schema.feedback WHERE id = :id"),
                    {"id": fid},
                )
            for did in created_doc_ids:
                await db.execute(
                    text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                    {"id": did},
                )
        await redis_client.aclose()
        await app_engine.dispose()
        await owner_engine.dispose()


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
async def test_feedback_lifecycle_moderation_stats_and_audit(feedback_client) -> None:
    """Employee submits private feedback; Content Admin approves/denies/deletes; Platform blocked."""
    client, _, _, ent, created_fb_ids = feedback_client
    settings = get_settings()

    cad = await _login(client, "COMP003", "AST_CAD")
    mgr = await _login(client, "COMP003", "AST_MGR")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )

    # 1. Platform Operator is blocked from every feedback route
    for method, path, body in (
        ("POST", "/api/feedback", {"content": "Blocked note", "department_id": str(ent["mech_id"])}),
        ("GET", "/api/feedback", None),
        ("GET", "/api/feedback/stats", None),
    ):
        res = await client.request(method, path, headers=_headers(platform_admin["access_token"]), json=body)
        assert res.status_code == 403

    # 2. CAD Engineer submits pending feedback tied to home-department drawing
    create_res = await client.post(
        "/api/feedback",
        headers=_headers(cad["access_token"]),
        json={
            "content": "Flange torque label should note 420 Nm after thermal soak.",
            "feedback_type": "correction",
            "document_id": str(ent["drawing_id"]),
        },
    )
    assert create_res.status_code == 201, create_res.text
    fb1 = create_res.json()
    fb1_id = uuid.UUID(fb1["id"])
    created_fb_ids.append(fb1_id)
    assert fb1["status"] == "pending"
    assert fb1["has_attachment"] is False
    assert fb1["is_expired"] is False
    assert fb1["document_title"] == "Phase11 Test Drawing"
    assert fb1["submitted_by_code"] == "AST_CAD"

    # 3. Same-tenant coworker and other-tenant user get uniform 404 and cannot list fb1
    for token in (mgr["access_token"], kova_lead["access_token"]):
        assert (
            await client.get(f"/api/feedback/{fb1_id}", headers=_headers(token))
        ).status_code == 404
        items = (await client.get("/api/feedback", headers=_headers(token))).json()
        assert all(row["id"] != str(fb1_id) for row in items)

    # 4. Employee cannot self-approve or delete feedback (403)
    assert (
        await client.patch(
            f"/api/feedback/{fb1_id}/review",
            headers=_headers(cad["access_token"]),
            json={"decision": "approved"},
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/feedback/{fb1_id}", headers=_headers(cad["access_token"]))
    ).status_code == 403

    # 5. Content Admin approves fb1; repeat review returns 409
    approve_res = await client.patch(
        f"/api/feedback/{fb1_id}/review",
        headers=_headers(cadmin["access_token"]),
        json={"decision": "approved", "review_notes": "Confirmed by lab bench test."},
    )
    assert approve_res.status_code == 200, approve_res.text
    assert approve_res.json()["status"] == "approved"
    assert approve_res.json()["reviewed_by_code"] == "AST_CADMIN"

    assert (
        await client.patch(
            f"/api/feedback/{fb1_id}/review",
            headers=_headers(cadmin["access_token"]),
            json={"decision": "denied", "review_notes": "Too late"},
        )
    ).status_code == 409

    # 6. Second note: denying without review_notes fails 422; denying with reason succeeds
    fb2_res = await client.post(
        "/api/feedback",
        headers=_headers(cad["access_token"]),
        json={
            "content": "Outdated revision reference on cover sheet.",
            "feedback_type": "outdated_doc",
        },
    )
    assert fb2_res.status_code == 201, fb2_res.text
    fb2_id = uuid.UUID(fb2_res.json()["id"])
    created_fb_ids.append(fb2_id)

    bad_deny = await client.patch(
        f"/api/feedback/{fb2_id}/review",
        headers=_headers(cadmin["access_token"]),
        json={"decision": "denied"},
    )
    assert bad_deny.status_code == 422

    deny_res = await client.patch(
        f"/api/feedback/{fb2_id}/review",
        headers=_headers(cadmin["access_token"]),
        json={"decision": "denied", "review_notes": "Cover sheet matches rev 3 release."},
    )
    assert deny_res.status_code == 200, deny_res.text
    assert deny_res.json()["status"] == "denied"

    # 7. Stats reflect submitter's approved + denied counts
    stats_res = await client.get("/api/feedback/stats", headers=_headers(cad["access_token"]))
    assert stats_res.status_code == 200, stats_res.text
    assert stats_res.json()["approved"] >= 1
    assert stats_res.json()["denied"] >= 1

    # 8. Content Admin deletes own feedback entry and sees audit log trail
    fb3_res = await client.post(
        "/api/feedback",
        headers=_headers(cadmin["access_token"]),
        json={
            "content": "Admin moderation note for cleanup check.",
            "feedback_type": "general",
            "department_id": str(ent["mech_id"]),
        },
    )
    assert fb3_res.status_code == 201, fb3_res.text
    fb3_id = uuid.UUID(fb3_res.json()["id"])
    created_fb_ids.append(fb3_id)

    assert (
        await client.delete(f"/api/feedback/{fb3_id}", headers=_headers(cadmin["access_token"]))
    ).status_code == 204
    created_fb_ids.remove(fb3_id)

    logs = (
        await client.get("/api/org/audit-logs?limit=25", headers=_headers(cadmin["access_token"]))
    ).json()
    actions = {entry["action"] for entry in logs}
    assert {"feedback.submitted", "feedback.approved", "feedback.denied", "feedback.deleted"} <= actions


@pytest.mark.asyncio
async def test_cross_dept_scoped_feedback_expiry_and_rls_pending_guard(feedback_client) -> None:
    """Validates cross-dept/scoped grants, expiry filter, and RLS blocking approved inserts."""
    client, owner_factory, app_factory, ent, created_fb_ids = feedback_client

    qdir = await _login(client, "COMP003", "AST_QDIR")
    maint = await _login(client, "COMP003", "AST_MAINT")
    fin = await _login(client, "COMP003", "AST_FIN")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")

    # 1. Quality Director accesses Mech drawing (allowed) but not Mech report (uniform 404)
    qdir_ok = await client.post(
        "/api/feedback",
        headers=_headers(qdir["access_token"]),
        json={
            "content": "ISO tolerance note missing on drawing sheet.",
            "document_id": str(ent["drawing_id"]),
        },
    )
    assert qdir_ok.status_code == 201, qdir_ok.text
    created_fb_ids.append(uuid.UUID(qdir_ok.json()["id"]))

    qdir_denied = await client.post(
        "/api/feedback",
        headers=_headers(qdir["access_token"]),
        json={
            "content": "Trying to attach feedback to restricted report.",
            "document_id": str(ent["budget_id"]),
        },
    )
    assert qdir_denied.status_code == 404

    # 2. Maintenance Manager submits feedback on project:press-x200 spec via scoped grant
    maint_ok = await client.post(
        "/api/feedback",
        headers=_headers(maint["access_token"]),
        json={
            "content": "Clarify bolt lubrication step in X200 spec.",
            "document_id": str(ent["spec_id"]),
        },
    )
    assert maint_ok.status_code == 201, maint_ok.text
    created_fb_ids.append(uuid.UUID(maint_ok.json()["id"]))

    # 3. Finance gets 404 on Mech document and 403 on Mech department directly
    assert (
        await client.post(
            "/api/feedback",
            headers=_headers(fin["access_token"]),
            json={"content": "Unauthorized doc note", "document_id": str(ent["drawing_id"])},
        )
    ).status_code == 404
    assert (
        await client.post(
            "/api/feedback",
            headers=_headers(fin["access_token"]),
            json={"content": "Unauthorized dept note", "department_id": str(ent["mech_id"])},
        )
    ).status_code == 403

    # 4. Expired pending feedback hidden by default, visible with include_expired=true
    exp_fb_id = uuid.uuid4()
    created_fb_ids.append(exp_fb_id)
    async with owner_factory() as db, db.begin():
        db.add(
            Feedback(
                id=exp_fb_id,
                tenant_id=ent["ast_id"],
                department_id=ent["mech_id"],
                submitted_by=ent["ast_cad_id"],
                content="Expired pending observation.",
                status="pending",
                expires_at=datetime.now(UTC) - timedelta(days=1),
            )
        )

    active_list = (
        await client.get("/api/feedback", headers=_headers(cadmin["access_token"]))
    ).json()
    assert all(row["id"] != str(exp_fb_id) for row in active_list)

    all_list = (
        await client.get(
            "/api/feedback?include_expired=true",
            headers=_headers(cadmin["access_token"]),
        )
    ).json()
    exp_match = next(row for row in all_list if row["id"] == str(exp_fb_id))
    assert exp_match["is_expired"] is True

    stats = (await client.get("/api/feedback/stats", headers=_headers(cadmin["access_token"]))).json()
    assert stats["expired_pending"] >= 1

    # 5. Direct SQL insert with status='approved' is rejected by migration 0018 RLS
    cad_ctx = DbSecurityContext(
        tenant_id=ent["ast_id"],
        employee_id=ent["ast_cad_id"],
        role_type="employee",
        active_department_id=ent["mech_id"],
        authorized_department_ids=[ent["mech_id"]],
    )
    with pytest.raises(DBAPIError):
        async for db in get_scoped_session(app_factory, cad_ctx):
            db.add(
                Feedback(
                    tenant_id=ent["ast_id"],
                    department_id=ent["mech_id"],
                    submitted_by=ent["ast_cad_id"],
                    content="Bypass moderation attempt.",
                    status="approved",
                    expires_at=datetime.now(UTC) + timedelta(days=10),
                )
            )
            await db.flush()