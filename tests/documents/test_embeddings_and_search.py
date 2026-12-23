import shutil
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app.config import get_settings
from app.database.models import DocumentChunk, KnowledgeMetadata
from app.database.session import create_engine_and_sessionmaker
from app.main import app

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


def _build_pdf_bytes(text_line: str = "") -> bytes:
    """Build a tiny valid PDF with selectable text, or blank content when text_line is empty."""
    stream = (
        f"BT /F1 12 Tf 72 720 Td ({text_line}) Tj ET".encode("latin-1")
        if text_line
        else b""
    )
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
    """Deterministic 384-dim unit vectors grouped by simple topic keywords."""
    del batch_size
    vectors: list[list[float]] = []
    for raw in texts:
        lower = raw.lower()
        vec = [0.0] * 384
        if "valve" in lower or "pressure" in lower:
            vec[0] = 1.0
        elif "flange" in lower or "torque" in lower:
            vec[1] = 1.0
        elif "invoice" in lower or "budget" in lower:
            vec[2] = 1.0
        else:
            vec[3] = 1.0
        vectors.append(vec)
    return vectors


@pytest_asyncio.fixture
async def vector_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """HTTPX AsyncClient with temp storage, deterministic fake embeddings, and live DB/Redis."""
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
            yield client, owner_factory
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
async def test_index_permissions_idempotency_and_scanned_pdf(vector_client) -> None:
    """Enforces Content Admin indexing, 409 on pending docs, idempotency, and blank PDF skipping."""
    client, owner_factory = vector_client
    settings = get_settings()

    mgr = await _login(client, "COMP003", "AST_MGR")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    created_doc_ids: list[uuid.UUID] = []

    try:
        pending_res = await client.post(
            "/api/documents/upload",
            headers=_headers(mgr["access_token"]),
            data={"title": "Draft Pressure SOP", "doc_type": "sop"},
            files={
                "file": (
                    "draft_sop.pdf",
                    _build_pdf_bytes("Draft relief valve pressure check at 235 bar."),
                    "application/pdf",
                )
            },
        )
        assert pending_res.status_code == 201, pending_res.text
        pending_id = uuid.UUID(pending_res.json()["document"]["id"])
        created_doc_ids.append(pending_id)

        assert (
            await client.post(
                f"/api/documents/{pending_id}/index",
                headers=_headers(mgr["access_token"]),
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/documents/{pending_id}/index",
                headers=_headers(platform_admin["access_token"]),
            )
        ).status_code == 403
        assert (
            await client.post(
                f"/api/documents/{pending_id}/index",
                headers=_headers(cadmin["access_token"]),
            )
        ).status_code == 409

        mech_dept_id = mgr["session"]["department_id"]
        approved_res = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={
                "title": "Approved Valve SOP",
                "doc_type": "sop",
                "department_id": mech_dept_id,
            },
            files={
                "file": (
                    "valve_sop.pdf",
                    _build_pdf_bytes("Approved relief valve pressure limit is 240 bar."),
                    "application/pdf",
                )
            },
        )
        assert approved_res.status_code == 201, approved_res.text
        approved_id = uuid.UUID(approved_res.json()["document"]["id"])
        ver_id = uuid.UUID(approved_res.json()["version"]["id"])
        created_doc_ids.append(approved_id)

        first_idx = await client.post(
            f"/api/documents/{approved_id}/index",
            headers=_headers(cadmin["access_token"]),
        )
        assert first_idx.status_code == 200, first_idx.text
        assert first_idx.json()["status"] == "indexed"
        assert first_idx.json()["indexed_chunks"] == 1

        second_idx = await client.post(
            f"/api/documents/{approved_id}/index",
            headers=_headers(cadmin["access_token"]),
        )
        assert second_idx.status_code == 200, second_idx.text
        assert second_idx.json()["indexed_chunks"] == 1

        async with owner_factory() as session:
            chunk_count = (
                await session.execute(
                    select(func.count(DocumentChunk.id)).where(
                        DocumentChunk.document_version_id == ver_id
                    )
                )
            ).scalar_one()
            meta_count = (
                await session.execute(
                    select(func.count(KnowledgeMetadata.id)).where(
                        KnowledgeMetadata.document_version_id == ver_id
                    )
                )
            ).scalar_one()
        assert chunk_count == 1
        assert meta_count == 1

        blank_res = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={
                "title": "Scanned Fire Guidelines",
                "doc_type": "policy",
                "department_id": mech_dept_id,
            },
            files={"file": ("scanned.pdf", _build_pdf_bytes(""), "application/pdf")},
        )
        assert blank_res.status_code == 201, blank_res.text
        blank_id = uuid.UUID(blank_res.json()["document"]["id"])
        created_doc_ids.append(blank_id)

        blank_idx = await client.post(
            f"/api/documents/{blank_id}/index",
            headers=_headers(cadmin["access_token"]),
        )
        assert blank_idx.status_code == 200, blank_idx.text
        assert blank_idx.json()["status"] == "skipped_no_text"
        assert blank_idx.json()["indexed_chunks"] == 0
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )


@pytest.mark.asyncio
async def test_semantic_search_ranking_and_rls_isolation(vector_client) -> None:
    """Hybrid search ranks matching chunks first and strictly enforces 4-tier RLS."""
    client, owner_factory = vector_client
    settings = get_settings()

    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    qdir = await _login(client, "COMP003", "AST_QDIR")
    maint = await _login(client, "COMP003", "AST_MAINT")
    fin = await _login(client, "COMP003", "AST_FIN")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")

    mech_dept_id = mgr["session"]["department_id"]
    fin_dept_id = fin["session"]["department_id"]
    created_doc_ids: list[uuid.UUID] = []

    async def upload_and_index(
        title: str,
        doc_type: str,
        dept_id: str,
        text_line: str,
        scope_key: str | None = None,
    ) -> str:
        form = {"title": title, "doc_type": doc_type, "department_id": dept_id}
        if scope_key:
            form["scope_key"] = scope_key
        up = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data=form,
            files={
                "file": (
                    f"{uuid.uuid4().hex[:8]}.pdf",
                    _build_pdf_bytes(text_line),
                    "application/pdf",
                )
            },
        )
        assert up.status_code == 201, up.text
        doc_id = up.json()["document"]["id"]
        created_doc_ids.append(uuid.UUID(doc_id))
        idx = await client.post(
            f"/api/documents/{doc_id}/index",
            headers=_headers(cadmin["access_token"]),
        )
        assert idx.status_code == 200, idx.text
        return doc_id

    try:
        valve_doc_id = await upload_and_index(
            "Valve Pressure SOP",
            "sop",
            mech_dept_id,
            "Inspect relief valve pressure at 240 bar daily.",
        )
        flange_doc_id = await upload_and_index(
            "Press X200 Flange Policy",
            "policy",
            mech_dept_id,
            "Tighten flange torque bolts to 420 Nm.",
            scope_key="project:press-x200",
        )
        fin_doc_id = await upload_and_index(
            "Vendor Invoice Budget",
            "report",
            fin_dept_id,
            "Quarterly vendor invoice budget review.",
        )

        cad_res = await client.post(
            "/api/documents/search",
            headers=_headers(cad["access_token"]),
            json={"query": "valve pressure limit", "top_k": 5},
        )
        assert cad_res.status_code == 200, cad_res.text
        assert cad_res.json()["search_mode"] == "hybrid"
        cad_hits = cad_res.json()["hits"]
        cad_ids = [h["document_id"] for h in cad_hits]
        assert cad_hits[0]["document_id"] == valve_doc_id
        assert cad_hits[0]["similarity_score"] == 1.0
        assert cad_hits[0]["match_source"] == "hybrid"
        assert fin_doc_id not in cad_ids

        qdir_res = await client.post(
            "/api/documents/search",
            headers=_headers(qdir["access_token"]),
            json={"query": "valve pressure", "top_k": 5},
        )
        assert qdir_res.status_code == 200
        qdir_ids = {h["document_id"] for h in qdir_res.json()["hits"]}
        assert valve_doc_id in qdir_ids
        assert flange_doc_id not in qdir_ids
        assert fin_doc_id not in qdir_ids

        maint_res = await client.post(
            "/api/documents/search",
            headers=_headers(maint["access_token"]),
            json={"query": "flange torque", "top_k": 5},
        )
        assert maint_res.status_code == 200
        maint_ids = {h["document_id"] for h in maint_res.json()["hits"]}
        assert flange_doc_id in maint_ids
        assert fin_doc_id not in maint_ids

        kova_res = await client.post(
            "/api/documents/search",
            headers=_headers(kova_lead["access_token"]),
            json={"query": "valve pressure torque budget", "top_k": 5},
        )
        assert kova_res.status_code == 200
        kova_hits = kova_res.json()["hits"]
        kova_ids = {h["document_id"] for h in kova_hits}
        assert {valve_doc_id, flange_doc_id, fin_doc_id}.isdisjoint(kova_ids)
        assert all(h["department_id"] not in {mech_dept_id, fin_dept_id} for h in kova_hits)

        assert (
            await client.post(
                "/api/documents/search",
                headers=_headers(platform_admin["access_token"]),
                json={"query": "valve pressure", "top_k": 5},
            )
        ).status_code == 403
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )


@pytest.mark.asyncio
async def test_hybrid_rrf_keyword_exact_code_and_rls(vector_client) -> None:
    """Verifies exact-code keyword recall, RRF boosting, empty queries, and RLS in keyword mode."""
    client, owner_factory = vector_client

    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    fin = await _login(client, "COMP003", "AST_FIN")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    kova_lead = await _login(client, "COMP001", "KOVA_LEAD")

    mech_dept_id = mgr["session"]["department_id"]
    created_doc_ids: list[uuid.UUID] = []

    async def upload_and_index(title: str, text_line: str) -> str:
        up = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={"title": title, "doc_type": "sop", "department_id": mech_dept_id},
            files={
                "file": (
                    f"{uuid.uuid4().hex[:8]}.pdf",
                    _build_pdf_bytes(text_line),
                    "application/pdf",
                )
            },
        )
        assert up.status_code == 201, up.text
        doc_id = up.json()["document"]["id"]
        created_doc_ids.append(uuid.UUID(doc_id))
        idx = await client.post(
            f"/api/documents/{doc_id}/index",
            headers=_headers(cadmin["access_token"]),
        )
        assert idx.status_code == 200, idx.text
        return doc_id

    try:
        vec_only_id = await upload_and_index(
            "General Valve Standard",
            "Valve pressure calibration standard procedure.",
        )
        both_id = await upload_and_index(
            "Coupling XR-9942 Valve Guide",
            "Valve specification for coupling XR-9942 maintenance.",
        )
        code_only_id = await upload_and_index(
            "Gasket Replacement Log",
            "Replace gasket assembly XR-9942 during annual shutdown.",
        )

        # 1. Keyword-only mode locates exact part code and excludes unrelated docs
        kw_res = await client.post(
            "/api/documents/search",
            headers=_headers(cad["access_token"]),
            json={"query": "XR-9942", "search_mode": "keyword", "top_k": 5},
        )
        assert kw_res.status_code == 200, kw_res.text
        kw_hits = kw_res.json()["hits"]
        kw_ids = {h["document_id"] for h in kw_hits}
        assert {both_id, code_only_id}.issubset(kw_ids)
        assert vec_only_id not in kw_ids
        assert all(h["match_source"] == "keyword" and h["keyword_score"] > 0 for h in kw_hits)

        # 2. Semantic-only mode returns zero lexical/RRF scores
        sem_res = await client.post(
            "/api/documents/search",
            headers=_headers(cad["access_token"]),
            json={"query": "valve XR-9942", "search_mode": "semantic", "top_k": 5},
        )
        assert sem_res.status_code == 200
        sem_hits = sem_res.json()["hits"]
        assert all(
            h["match_source"] == "semantic" and h["keyword_score"] == 0.0 and h["rrf_score"] == 0.0
            for h in sem_hits
        )

        # 3. Hybrid RRF boosts the document matching BOTH vector and exact code to #1
        hyb_res = await client.post(
            "/api/documents/search",
            headers=_headers(cad["access_token"]),
            json={"query": "valve XR-9942", "search_mode": "hybrid", "top_k": 5},
        )
        assert hyb_res.status_code == 200
        hyb_hits = hyb_res.json()["hits"]
        assert hyb_hits[0]["document_id"] == both_id
        assert hyb_hits[0]["match_source"] == "hybrid"
        assert hyb_hits[0]["rrf_score"] > 0.0
        assert hyb_hits[0]["keyword_score"] > 0.0

        # 4. Stop-word-only and punctuation-only queries return 0 hits cleanly (no SQL errors)
        for edge_query in ("what is the", "??? !!!"):
            edge_res = await client.post(
                "/api/documents/search",
                headers=_headers(cad["access_token"]),
                json={"query": edge_query, "search_mode": "keyword", "top_k": 5},
            )
            assert edge_res.status_code == 200
            assert edge_res.json()["total_hits"] == 0

        # 5. Cross-department and cross-tenant RLS hold identically in keyword and hybrid modes
        for unauthorized in (fin, kova_lead):
            for mode in ("keyword", "hybrid"):
                res = await client.post(
                    "/api/documents/search",
                    headers=_headers(unauthorized["access_token"]),
                    json={"query": "XR-9942", "search_mode": mode, "top_k": 5},
                )
                assert res.status_code == 200
                leak_ids = {h["document_id"] for h in res.json()["hits"]}
                assert {vec_only_id, both_id, code_only_id}.isdisjoint(leak_ids)
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )