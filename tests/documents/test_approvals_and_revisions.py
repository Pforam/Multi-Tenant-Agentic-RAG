import shutil
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app.config import get_settings
from app.database.models import DocumentChunk
from app.database.session import create_engine_and_sessionmaker
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


def _build_pdf_bytes(text_line: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text_line}) Tj ET".encode("latin-1")
    parts = [
        b"%PDF-1.4\n",
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        (
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        ),
        (
            f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii")
            + stream
            + b"\nendstream endobj\n"
        ),
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(parts[0])
    offsets = [0]
    for part in parts[1:]:
        offsets.append(len(out))
        out.extend(part)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


async def _fake_embed_texts(texts: list[str], *, batch_size: int = 32) -> list[list[float]]:
    del batch_size
    vectors: list[list[float]] = []
    for raw in texts:
        lower = raw.lower()
        vec = [0.0] * 384
        if "turbine" in lower or "alpha" in lower:
            vec[0] = 1.0
        elif "beta" in lower:
            vec[1] = 1.0
        else:
            vec[2] = 1.0
        vectors.append(vec)
    return vectors


@pytest_asyncio.fixture
async def rev_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr("app.services.document_service.embed_texts", _fake_embed_texts)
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
async def test_full_approval_revision_supersede_restore_and_duplicate_flow(rev_client) -> None:
    """Covers pending queue, approve, reject, coworker 404, supersede, restore, and SHA-256 409."""
    client, owner_factory, storage_root = rev_client
    settings = get_settings()
    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )

    created_doc_ids: list[uuid.UUID] = []
    tracked_version_ids: list[uuid.UUID] = []

    rev1_bytes = _build_pdf_bytes("Turbine alpha rev1 limit is 180 bar.")
    rev2_bytes = _build_pdf_bytes("Turbine alpha rev2 draft limit is 195 bar.")
    rev3_bytes = _build_pdf_bytes("Turbine alpha rev3 approved limit is 210 bar.")
    rev4_bytes = _build_pdf_bytes("Turbine alpha rev4 restored branch limit is 215 bar.")
    rejected_doc_bytes = _build_pdf_bytes("Rejected standalone draft beta.")

    try:
        # 1. Lead uploads rev1 -> pending; appears in Content Admin queue; blocked for others
        up1 = await client.post(
            "/api/documents/upload",
            headers=_headers(mgr["access_token"]),
            data={"title": "Turbine Alpha Pressure SOP", "doc_type": "sop"},
            files={"file": ("alpha_rev1.pdf", rev1_bytes, "application/pdf")},
        )
        assert up1.status_code == 201, up1.text
        doc_id = uuid.UUID(up1.json()["document"]["id"])
        rev1_id = uuid.UUID(up1.json()["version"]["id"])
        created_doc_ids.append(doc_id)
        tracked_version_ids.append(rev1_id)

        assert (
            await client.get("/api/documents/pending", headers=_headers(mgr["access_token"]))
        ).status_code == 403
        assert (
            await client.get(
                "/api/documents/pending", headers=_headers(platform_admin["access_token"])
            )
        ).status_code == 403

        pending_list = (
            await client.get("/api/documents/pending", headers=_headers(cadmin["access_token"]))
        ).json()
        assert any(item["version_id"] == str(rev1_id) for item in pending_list)

        # 2. Duplicate SHA-256 upload in same tenant -> 409 and no extra file left on disk
        files_before = {p.relative_to(storage_root) for p in storage_root.rglob("*") if p.is_file()}
        dup_res = await client.post(
            "/api/documents/upload",
            headers=_headers(cad["access_token"]),  # blocked 403 for read-only
            data={"title": "Blocked", "doc_type": "sop"},
            files={"file": ("dup.pdf", rev1_bytes, "application/pdf")},
        )
        assert dup_res.status_code == 403
        dup_mgr = await client.post(
            "/api/documents/upload",
            headers=_headers(mgr["access_token"]),
            data={"title": "Duplicate Copy Attempt", "doc_type": "sop"},
            files={"file": ("alpha_dup.pdf", rev1_bytes, "application/pdf")},
        )
        assert dup_mgr.status_code == 409
        files_after = {p.relative_to(storage_root) for p in storage_root.rglob("*") if p.is_file()}
        assert files_after == files_before

        # 3. Lead cannot self-approve; Content Admin approves rev1 -> live & auto-indexed
        assert (
            await client.post(
                f"/api/documents/{doc_id}/versions/{rev1_id}/approve",
                headers=_headers(mgr["access_token"]),
            )
        ).status_code == 403

        approve1 = await client.post(
            f"/api/documents/{doc_id}/versions/{rev1_id}/approve",
            headers=_headers(cadmin["access_token"]),
            json={"reason": "Verified against test bench"},
        )
        assert approve1.status_code == 200, approve1.text
        assert approve1.json()["document"]["status"] == "approved"
        assert approve1.json()["index_status"] == "indexed"
        assert approve1.json()["indexed_chunks"] == 1

        # 4. Lead uploads rev2 -> stays pending; rev1 remains active; coworker gets 404 on rev2
        up2 = await client.post(
            f"/api/documents/{doc_id}/revisions",
            headers=_headers(mgr["access_token"]),
            data={"change_notes": "Proposed 195 bar update"},
            files={"file": ("alpha_rev2.pdf", rev2_bytes, "application/pdf")},
        )
        assert up2.status_code == 201, up2.text
        rev2_id = uuid.UUID(up2.json()["version"]["id"])
        tracked_version_ids.append(rev2_id)
        assert up2.json()["document"]["current_revision_number"] == 1
        assert up2.json()["version"]["approval_status"] == "pending"

        assert (
            await client.get(
                f"/api/documents/{doc_id}/download?version_id={rev2_id}",
                headers=_headers(cad["access_token"]),
            )
        ).status_code == 404

        cad_detail = (
            await client.get(f"/api/documents/{doc_id}", headers=_headers(cad["access_token"]))
        ).json()
        assert [v["revision_number"] for v in cad_detail["versions"]] == [1]

        # 5. Content Admin rejects rev2 -> rev1 stays live and searchable
        rej2 = await client.post(
            f"/api/documents/{doc_id}/versions/{rev2_id}/reject",
            headers=_headers(cadmin["access_token"]),
            json={"reason": "Missing thermal safety margin proof"},
        )
        assert rej2.status_code == 200, rej2.text
        assert rej2.json()["document"]["status"] == "approved"
        assert rej2.json()["document"]["current_revision_number"] == 1
        assert rej2.json()["version"]["approval_status"] == "rejected"

        # 6. Content Admin uploads rev3 directly -> rev1 superseded, rev1 chunks purged, rev3 live
        up3 = await client.post(
            f"/api/documents/{doc_id}/revisions",
            headers=_headers(cadmin["access_token"]),
            data={"change_notes": "Official 210 bar release"},
            files={"file": ("alpha_rev3.pdf", rev3_bytes, "application/pdf")},
        )
        assert up3.status_code == 201, up3.text
        rev3_id = uuid.UUID(up3.json()["version"]["id"])
        tracked_version_ids.append(rev3_id)
        assert up3.json()["version"]["revision_number"] == 3
        assert str(rev1_id) in up3.json()["superseded_version_ids"]
        assert up3.json()["index_status"] == "indexed"

        async with owner_factory() as session:
            rev1_chunks = (
                await session.execute(
                    select(func.count(DocumentChunk.id)).where(
                        DocumentChunk.document_version_id == rev1_id
                    )
                )
            ).scalar_one()
        assert rev1_chunks == 0

        search_v3 = (
            await client.post(
                "/api/documents/search",
                headers=_headers(cad["access_token"]),
                json={"query": "turbine alpha limit", "top_k": 5},
            )
        ).json()
        assert search_v3["hits"][0]["revision_number"] == 3
        assert "210 bar" in search_v3["hits"][0]["content"]

        # 7. Restore rev1 -> rev3 superseded, rev1 re-indexed, next upload gets revision 4
        rest1 = await client.post(
            f"/api/documents/{doc_id}/versions/{rev1_id}/restore",
            headers=_headers(cadmin["access_token"]),
            json={"reason": "Rollback after field vibration alert"},
        )
        assert rest1.status_code == 200, rest1.text
        assert rest1.json()["document"]["current_revision_number"] == 1
        assert str(rev3_id) in rest1.json()["superseded_version_ids"]

        search_restored = (
            await client.post(
                "/api/documents/search",
                headers=_headers(cad["access_token"]),
                json={"query": "turbine alpha limit", "top_k": 5},
            )
        ).json()
        assert search_restored["hits"][0]["revision_number"] == 1
        assert "180 bar" in search_restored["hits"][0]["content"]

        up4 = await client.post(
            f"/api/documents/{doc_id}/revisions",
            headers=_headers(cadmin["access_token"]),
            data={"change_notes": "Forward fix after rollback"},
            files={"file": ("alpha_rev4.pdf", rev4_bytes, "application/pdf")},
        )
        assert up4.status_code == 201, up4.text
        tracked_version_ids.append(uuid.UUID(up4.json()["version"]["id"]))
        assert up4.json()["version"]["revision_number"] == 4

        # 8. Rejecting a brand-new rev1 sets parent document status to 'rejected'
        rej_doc = await client.post(
            "/api/documents/upload",
            headers=_headers(mgr["access_token"]),
            data={"title": "Unapproved Beta Draft", "doc_type": "sop"},
            files={"file": ("beta_draft.pdf", rejected_doc_bytes, "application/pdf")},
        )
        assert rej_doc.status_code == 201
        beta_id = uuid.UUID(rej_doc.json()["document"]["id"])
        beta_ver_id = uuid.UUID(rej_doc.json()["version"]["id"])
        created_doc_ids.append(beta_id)
        tracked_version_ids.append(beta_ver_id)

        rej_beta = await client.post(
            f"/api/documents/{beta_id}/versions/{beta_ver_id}/reject",
            headers=_headers(cadmin["access_token"]),
            json={"reason": "Outdated template"},
        )
        assert rej_beta.status_code == 200
        assert rej_beta.json()["document"]["status"] == "rejected"
    finally:
        async with owner_factory() as session, session.begin():
            for vid in tracked_version_ids:
                await session.execute(
                    text("DELETE FROM knowledge_admin_schema.approval_records WHERE target_id = :id"),
                    {"id": vid},
                )
            for did in created_doc_ids:
                await session.execute(
                    text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                    {"id": did},
                )


@pytest.mark.asyncio
async def test_pending_revision_queue_cap_applies_to_existing_approved_docs(
    rev_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standard uploader cannot bypass max_pending_uploads_per_user by uploading rev2+."""
    client, owner_factory, _ = rev_client
    settings = get_settings()
    monkeypatch.setattr(settings, "max_pending_uploads_per_user", 1)

    mgr = await _login(client, "COMP003", "AST_MGR")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    created_doc_ids: list[uuid.UUID] = []
    tracked_version_ids: list[uuid.UUID] = []

    try:
        base_up = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={
                "title": "Queue Cap Base SOP",
                "doc_type": "sop",
                "department_id": mgr["session"]["department_id"],
            },
            files={"file": ("cap_base.pdf", _build_pdf_bytes("Cap base v1."), "application/pdf")},
        )
        assert base_up.status_code == 201
        doc_id = uuid.UUID(base_up.json()["document"]["id"])
        created_doc_ids.append(doc_id)
        tracked_version_ids.append(uuid.UUID(base_up.json()["version"]["id"]))

        first_pending = await client.post(
            f"/api/documents/{doc_id}/revisions",
            headers=_headers(mgr["access_token"]),
            files={"file": ("cap_v2.pdf", _build_pdf_bytes("Cap pending v2."), "application/pdf")},
        )
        assert first_pending.status_code == 201
        tracked_version_ids.append(uuid.UUID(first_pending.json()["version"]["id"]))

        second_pending = await client.post(
            f"/api/documents/{doc_id}/revisions",
            headers=_headers(mgr["access_token"]),
            files={"file": ("cap_v3.pdf", _build_pdf_bytes("Cap blocked v3."), "application/pdf")},
        )
        assert second_pending.status_code == 429
    finally:
        async with owner_factory() as session, session.begin():
            for vid in tracked_version_ids:
                await session.execute(
                    text("DELETE FROM knowledge_admin_schema.approval_records WHERE target_id = :id"),
                    {"id": vid},
                )
            for did in created_doc_ids:
                await session.execute(
                    text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                    {"id": did},
                )