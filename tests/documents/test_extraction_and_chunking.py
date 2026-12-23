import io
import shutil
import uuid
from pathlib import Path

import docx
import openpyxl
import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import get_settings
from app.database.session import create_engine_and_sessionmaker
from app.main import app
from app.services.chunking_service import extract_and_chunk_file

TEST_PLATFORM_PASSWORD = "TestPlatformPass#2026"


@pytest_asyncio.fixture
async def chunk_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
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


def _build_sample_pdf_bytes(
    line: str = "Verify relief valve calibration at 240 bar prior to shift startup.",
) -> bytes:
    """Build a tiny valid single-page PDF containing selectable text."""
    stream = f"BT /F1 12 Tf 72 720 Td ({line}) Tj ET".encode("latin-1")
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


def _build_sample_docx_bytes() -> bytes:
    document = docx.Document()
    document.add_heading("Hydraulic Safety Protocol", level=1)
    document.add_paragraph(
        "Verify relief valve calibration at 240 bar prior to shift startup. "
        "Record gauge readings in the maintenance logbook."
    )
    document.add_heading("Torque Specifications", level=2)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Component"
    table.cell(0, 1).text = "Torque (Nm)"
    table.cell(1, 0).text = "Main Manifold Bolt"
    table.cell(1, 1).text = "420"

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def _build_sample_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "CalibrationLimits"
    ws.append(["SensorID", "MaxPressureBar", "Tolerance"])
    ws.append(["PT-101", 240, "+/- 2 bar"])
    ws.append(["PT-102", 180, "+/- 1.5 bar"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_multi_format_extraction_overlap_and_metadata_stamping(tmp_path: Path) -> None:
    """Extracts PDF, DOCX, XLSX, CSV, Markdown, and image assets with citation metadata."""
    tenant_id = uuid.uuid4()
    dept_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()

    # 1. PDF with page citation
    pdf_path = tmp_path / "sop.pdf"
    pdf_path.write_bytes(_build_sample_pdf_bytes())
    pdf_chunks = await extract_and_chunk_file(
        file_path=pdf_path,
        mime_type="application/pdf",
        tenant_id=tenant_id,
        tenant_code="COMP003",
        department_id=dept_id,
        department_code="MECH",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=1,
        title="Relief Valve SOP",
        doc_type="sop",
    )
    assert len(pdf_chunks) == 1
    assert pdf_chunks[0].metadata["page_number"] == 1
    assert "240 bar" in pdf_chunks[0].content

    # 2. DOCX with headings and table
    docx_path = tmp_path / "protocol.docx"
    docx_path.write_bytes(_build_sample_docx_bytes())
    docx_chunks = await extract_and_chunk_file(
        file_path=docx_path,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        tenant_id=tenant_id,
        tenant_code="COMP003",
        department_id=dept_id,
        department_code="MECH",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=1,
        title="Hydraulic Safety Protocol",
        doc_type="sop",
        scope_key="project:press-x200",
    )
    assert len(docx_chunks) >= 2
    assert docx_chunks[0].metadata["tenant_code"] == "COMP003"
    assert docx_chunks[0].metadata["scope_key"] == "project:press-x200"
    assert docx_chunks[0].metadata["section_title"] == "Hydraulic Safety Protocol"
    assert any("Main Manifold Bolt | 420" in c.content for c in docx_chunks)

    # 3. XLSX with sheet_name and row_range
    xlsx_path = tmp_path / "limits.xlsx"
    xlsx_path.write_bytes(_build_sample_xlsx_bytes())
    xlsx_chunks = await extract_and_chunk_file(
        file_path=xlsx_path,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        tenant_id=tenant_id,
        tenant_code="COMP003",
        department_id=dept_id,
        department_code="MECH",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=1,
        title="Calibration Limits",
        doc_type="specification",
    )
    assert len(xlsx_chunks) == 1
    assert xlsx_chunks[0].metadata["sheet_name"] == "CalibrationLimits"
    assert xlsx_chunks[0].metadata["row_range"] == "2-3"
    assert "PT-101 | 240 | +/- 2 bar" in xlsx_chunks[0].content

    # 4. CSV with UTF-8 BOM stripped cleanly
    csv_path = tmp_path / "sensors.csv"
    csv_path.write_text("\ufeffSensor,Limit\nPT-101,240\nPT-102,180\n", encoding="utf-8")
    csv_chunks = await extract_and_chunk_file(
        file_path=csv_path,
        mime_type="text/csv",
        tenant_id=tenant_id,
        tenant_code="COMP003",
        department_id=dept_id,
        department_code="MECH",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=1,
        title="Sensor List",
        doc_type="specification",
    )
    assert len(csv_chunks) == 1
    assert not csv_chunks[0].content.startswith("\ufeff")
    assert csv_chunks[0].metadata["row_range"] == "2-3"

    # 5. Long Markdown split respects sentence boundaries and explicit zero overlap
    md_path = tmp_path / "runbook.md"
    long_body = "# Incident Runbook\n\n" + ("Step verification line for turbine telemetry. " * 40)
    md_path.write_text(long_body, encoding="utf-8")
    md_chunks = await extract_and_chunk_file(
        file_path=md_path,
        mime_type="text/markdown",
        tenant_id=tenant_id,
        tenant_code="COMP001",
        department_id=dept_id,
        department_code="ENG",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=2,
        title="Incident Runbook",
        doc_type="sop",
        chunk_size_chars=400,
        chunk_overlap_chars=80,
    )
    assert len(md_chunks) >= 3
    assert md_chunks[0].metadata["section_title"] == "Incident Runbook"
    assert md_chunks[0].metadata["revision_number"] == 2
    assert md_chunks[0].content.endswith(".")

    md_no_overlap = await extract_and_chunk_file(
        file_path=md_path,
        mime_type="text/markdown",
        tenant_id=tenant_id,
        tenant_code="COMP001",
        department_id=dept_id,
        department_code="ENG",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=2,
        title="Incident Runbook",
        doc_type="sop",
        chunk_size_chars=400,
        chunk_overlap_chars=0,
    )
    assert len(md_no_overlap) < len(md_chunks)

    # 6. Image asset produces lightweight metadata note
    img_path = tmp_path / "diagram.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    img_chunks = await extract_and_chunk_file(
        file_path=img_path,
        mime_type="image/png",
        tenant_id=tenant_id,
        tenant_code="COMP003",
        department_id=dept_id,
        department_code="MECH",
        document_id=doc_id,
        document_version_id=ver_id,
        revision_number=1,
        title="Planetary Gearbox Drawing",
        doc_type="drawing",
        change_notes="Exploded view",
    )
    assert len(img_chunks) == 1
    assert img_chunks[0].metadata["section_title"] == "Image Asset"
    assert "Exploded view" in img_chunks[0].content


@pytest.mark.asyncio
async def test_chunk_preview_endpoint_enforces_rls_and_uniform_404(chunk_client) -> None:
    """Authorized readers preview chunks; unauthorized get 404; Platform Operator gets 403."""
    client, owner_factory, _ = chunk_client
    settings = get_settings()

    mgr = await _login(client, "COMP003", "AST_MGR")
    cad = await _login(client, "COMP003", "AST_CAD")
    fin = await _login(client, "COMP003", "AST_FIN")
    cadmin = await _login(client, "COMP003", "AST_CADMIN")
    platform_admin = await _login(
        client, None, settings.platform_admin_code, settings.platform_admin_password
    )

    created_doc_ids: list[uuid.UUID] = []
    docx_bytes = _build_sample_docx_bytes()

    try:
        mech_dept_id = mgr["session"]["department_id"]
        upload_res = await client.post(
            "/api/documents/upload",
            headers=_headers(cadmin["access_token"]),
            data={
                "title": "Press X200 Hydraulic SOP",
                "doc_type": "sop",
                "department_id": mech_dept_id,
                "scope_key": "project:press-x200",
            },
            files={
                "file": (
                    "press_x200_sop.docx",
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
        assert upload_res.status_code == 201, upload_res.text
        doc_id = uuid.UUID(upload_res.json()["document"]["id"])
        created_doc_ids.append(doc_id)

        # CAD Engineer in same department previews extracted chunks -> 200
        preview_res = await client.get(
            f"/api/documents/{doc_id}/chunks/preview",
            headers=_headers(cad["access_token"]),
        )
        assert preview_res.status_code == 200, preview_res.text
        body = preview_res.json()
        assert body["total_chunks"] >= 2
        assert body["scope_key"] == "project:press-x200"
        assert body["chunks"][0]["metadata"]["section_title"] == "Hydraulic Safety Protocol"

        # Finance employee in another department gets uniform 404; Platform Operator gets 403
        fin_res = await client.get(
            f"/api/documents/{doc_id}/chunks/preview",
            headers=_headers(fin["access_token"]),
        )
        assert fin_res.status_code == 404

        admin_res = await client.get(
            f"/api/documents/{doc_id}/chunks/preview",
            headers=_headers(platform_admin["access_token"]),
        )
        assert admin_res.status_code == 403
    finally:
        if created_doc_ids:
            async with owner_factory() as session, session.begin():
                for did in created_doc_ids:
                    await session.execute(
                        text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                        {"id": did},
                    )