import shutil
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.config import get_settings
from app.database.models import DocumentVersion
from app.database.session import create_engine_and_sessionmaker
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


@pytest_asyncio.fixture
async def doc_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Provide an HTTPX AsyncClient backed by isolated temporary storage and live DB/Redis."""
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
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
            yield client, owner_factory, tmp_path
    finally:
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
    payload: dict[str, str] = {
        "employee_code": employee_code,
        "password": password,
    }
    if tenant_code is not None:
        payload["tenant_code"] = tenant_code
    res = await client.post("/api/auth/login", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_curated_upload_rls_visibility_and_uniform_404(doc_client) -> None:
    """Lead uploads pending doc, Content Admin uploads approved doc, and unauthorized IDs return 404."""
    client, owner_factory, storage_root = doc_client
    settings = get_settings()

    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    fin = await _login(client, "COMP003", "AST_FIN")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")

    created_doc_ids: list[uuid.UUID] = []
    sop_pdf = b"%PDF-1.7\n% Hydraulic Valve SOP\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
    manual_pdf = b"%PDF-1.7\n% Press X200 Manual\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"

    try:
        # 1. Read-only CAD Engineer and Platform Operator cannot upload (403)
        cad_attempt = await client.post(
            "/api/documents/upload",
            headers=_headers(cad["access_token"]),
            data={"title": "Unauthorized CAD Upload", "doc_type": "drawing"},
            files={"file": ("blocked.pdf", sop_pdf, "application/pdf")},
        )
        assert cad_attempt.status_code == 403

        admin_attempt = await client.post(
            "/api/documents/upload",
            headers=_headers(platform_admin["access_token"]),
            data={"title": "Platform Operator Blocked", "doc_type": "policy"},
            files={"file": ("blocked.pdf", sop_pdf, "application/pdf")},
        )
        assert admin_attempt.status_code == 403

        # 2. Mechanical Lead uploads a pending PDF into home department
        lead_upload = await client.post(
            "/api/documents/upload",
            headers=_headers(mgr["access_token"]),
            data={
                "title": "Hydraulic Valve Assembly SOP",
                "doc_type": "sop",
                "scope_key": "project:press-x200",
                "change_notes": "Initial draft for review",
            },
            files={"file": ("valve_sop.pdf", sop_pdf, "application/pdf")},
        )
        assert lead_upload.status_code == 201, lead_upload.text
        lead_body = lead_upload.json()
        pending_doc_id = uuid.UUID(lead_body["document"]["id"])
        created_doc_ids.append(pending_doc_id)

        assert lead_body["document"]["status"] == "pending"
        assert "storage_rel_path" not in lead_body["version"]
        assert len(lead_body["version"]["sha256_checksum"]) == 64

        async with owner_factory() as session:
            rel_path = (
                await session.execute(
                    select(DocumentVersion.storage_rel_path).where(
                        DocumentVersion.document_id == pending_doc_id
                    )
                )
            ).scalar_one()
        assert rel_path.startswith("COMP003/")
        assert (storage_root / rel_path).is_file()

        # 3. Pending doc is visible to uploader & Content Admin, but returns uniform 404 to others
        assert (
            await client.get(
                f"/api/documents/{pending_doc_id}",
                headers=_headers(mgr["access_token"]),
            )
        ).status_code == 200
        assert (
            await client.get(
                f"/api/documents/{pending_doc_id}",
                headers=_headers(cadmin["access_token"]),
            )
        ).status_code == 200
        assert (
            await client.get(
                f"/api/documents/{pending_doc_id}",
                headers=_headers(cad["access_token"]),
            )
        ).status_code == 404
        assert (
            await client.get(
                f"/api/documents/{pending_doc_id}",
                headers=_headers(fin["access_token"]),
            )
        ).status_code == 404
        assert (
            await client.get(
                f"/api/documents/{pending_doc_id}",
                headers=_headers(kova_lead["access_token"]),
            )
        ).status_code == 404

        # 4. Content Admin uploads directly as approved -> readable, downloadable, previewable by CAD
        mech_dept_id = mgr["session"]["department_id"]
        cadmin_upload = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={
                "title": "Approved Press X200 Manual",
                "doc_type": "manual",
                "department_id": mech_dept_id,
            },
            files={"file": ("press_manual.pdf", manual_pdf, "application/pdf")},
        )
        assert cadmin_upload.status_code == 201, cadmin_upload.text
        approved_doc_id = uuid.UUID(cadmin_upload.json()["document"]["id"])
        created_doc_ids.append(approved_doc_id)
        assert cadmin_upload.json()["document"]["status"] == "approved"

        dl_res = await client.get(
            f"/api/documents/{approved_doc_id}/download",
            headers=_headers(cad["access_token"]),
        )
        assert dl_res.status_code == 200
        assert dl_res.content == manual_pdf
        assert "attachment" in dl_res.headers["content-disposition"]

        preview_res = await client.get(
            f"/api/documents/{approved_doc_id}/preview",
            headers=_headers(cad["access_token"]),
        )
        assert preview_res.status_code == 200
        assert preview_res.content == manual_pdf
        assert "inline" in preview_res.headers["content-disposition"]

        assert (
            await client.get(
                f"/api/documents/{approved_doc_id}/download",
                headers=_headers(fin["access_token"]),
            )
        ).status_code == 404
        assert (
            await client.get(
                f"/api/documents/{approved_doc_id}/download",
                headers=_headers(kova_lead["access_token"]),
            )
        ).status_code == 404
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )


@pytest.mark.asyncio
async def test_upload_validation_and_pending_queue_cap(
    doc_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rejects invalid extensions/signatures/sizes and enforces per-user pending queue limits."""
    client, owner_factory, _ = doc_client
    settings = get_settings()
    monkeypatch.setattr(settings, "max_pending_uploads_per_user", 2)

    lead = await _login(client, "COMP001", "KOVA_LEAD")
    headers = _headers(lead["access_token"])
    created_doc_ids: list[uuid.UUID] = []

    try:
        exe_res = await client.post(
            "/api/documents/upload",
            headers=headers,
            data={"title": "Malicious Script", "doc_type": "other"},
            files={"file": ("payload.exe", b"MZ\x90\x00", "application/octet-stream")},
        )
        assert exe_res.status_code == 400

        fake_pdf = await client.post(
            "/api/documents/upload",
            headers=headers,
            data={"title": "Fake PDF", "doc_type": "sop"},
            files={"file": ("fake.pdf", b"NOT-A-PDF-HEADER", "application/pdf")},
        )
        assert fake_pdf.status_code == 400

        for idx in range(2):
            ok_res = await client.post(
                "/api/documents/upload",
                headers=headers,
                data={"title": f"Architecture Note {idx + 1}", "doc_type": "specification"},
                files={
                    "file": (
                        f"note_{idx + 1}.md",
                        f"# Spec {idx + 1}\nValid UTF-8 text.".encode(),
                        "text/markdown",
                    )
                },
            )
            assert ok_res.status_code == 201, ok_res.text
            created_doc_ids.append(uuid.UUID(ok_res.json()["document"]["id"]))

        cap_res = await client.post(
            "/api/documents/upload",
            headers=headers,
            data={"title": "Architecture Note 3", "doc_type": "specification"},
            files={"file": ("note_3.md", b"# Spec 3\nBlocked by queue cap.", "text/markdown")},
        )
        assert cap_res.status_code == 429
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )