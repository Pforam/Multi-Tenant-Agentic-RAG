import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.auth.session_store import PLATFORM_SENTINEL_ID
from app.config import get_settings
from app.database.models import (
    ChatThread,
    Department,
    Document,
    DocumentChunk,
    DocumentVersion,
    Employee,
    Feedback,
    Role,
    Tenant,
)
from app.database.session import (
    DbSecurityContext,
    create_engine_and_sessionmaker,
    get_scoped_session,
)


@pytest_asyncio.fixture
async def db_sessions():
    """Provide both owner (setup/cleanup) and RLS-enforced runtime session factories."""
    settings = get_settings()
    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    try:
        yield owner_factory, app_factory
    finally:
        await app_engine.dispose()
        await owner_engine.dispose()


async def _load_asteron_and_kova_entities(owner_factory):
    """Fetch seeded COMP001 (Kova) and COMP003 (Asteron) records for RLS testing."""
    async with owner_factory() as session:
        kova = (await session.execute(select(Tenant).where(Tenant.code == "COMP001"))).scalar_one()
        ast = (await session.execute(select(Tenant).where(Tenant.code == "COMP003"))).scalar_one()

        mech = (
            await session.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Mechanical & Product Engineering",
                )
            )
        ).scalar_one()
        qual = (
            await session.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Quality Control & Quality Assurance",
                )
            )
        ).scalar_one()
        maint = (
            await session.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Maintenance & Utilities",
                )
            )
        ).scalar_one()
        fin = (
            await session.execute(
                select(Department).where(
                    Department.tenant_id == ast.id,
                    Department.name == "Finance & Accounts",
                )
            )
        ).scalar_one()
        kova_eng = (
            await session.execute(
                select(Department).where(
                    Department.tenant_id == kova.id,
                    Department.name == "Engineering & Software Development",
                )
            )
        ).scalar_one()

        ast_cadmin = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_CADMIN"
                )
            )
        ).scalar_one()
        ast_mgr = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_MGR"
                )
            )
        ).scalar_one()
        ast_qdir = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_QDIR"
                )
            )
        ).scalar_one()
        ast_maint = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_MAINT"
                )
            )
        ).scalar_one()
        ast_fin = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == ast.id, Employee.employee_code == "AST_FIN"
                )
            )
        ).scalar_one()
        kova_cto = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == kova.id, Employee.employee_code == "KOVA_CTO"
                )
            )
        ).scalar_one()

        qual_dir_role = (
            await session.execute(
                select(Role).where(
                    Role.tenant_id == ast.id,
                    Role.department_id == qual.id,
                    Role.name == "Quality Director",
                )
            )
        ).scalar_one()
        maint_mgr_role = (
            await session.execute(
                select(Role).where(
                    Role.tenant_id == ast.id,
                    Role.department_id == maint.id,
                    Role.name == "Maintenance Manager",
                )
            )
        ).scalar_one()
        cto_role = (
            await session.execute(
                select(Role).where(
                    Role.tenant_id == kova.id,
                    Role.department_id.is_(None),
                    Role.name == "Chief Technology Officer (CTO)",
                )
            )
        ).scalar_one()

        return {
            "kova": kova,
            "ast": ast,
            "mech": mech,
            "qual": qual,
            "maint": maint,
            "fin": fin,
            "kova_eng": kova_eng,
            "ast_cadmin": ast_cadmin,
            "ast_mgr": ast_mgr,
            "ast_qdir": ast_qdir,
            "ast_maint": ast_maint,
            "ast_fin": ast_fin,
            "kova_cto": kova_cto,
            "qual_dir_role": qual_dir_role,
            "maint_mgr_role": maint_mgr_role,
            "cto_role": cto_role,
        }


@pytest.mark.asyncio
async def test_citus_and_pgvector_extensions_with_rls_search(db_sessions) -> None:
    """Verify citus and vector extensions are installed and pgvector search obeys RLS."""
    owner_factory, app_factory = db_sessions
    ent = await _load_asteron_and_kova_entities(owner_factory)

    async with owner_factory() as session:
        installed = set(
            (
                await session.execute(
                    text("SELECT extname FROM pg_extension WHERE extname IN ('citus', 'vector')")
                )
            )
            .scalars()
            .all()
        )
        assert installed == {"citus", "vector"}

    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    chunk_id = uuid.uuid4()
    sample_vec = [0.01] * 384

    async with owner_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                tenant_id=ent["ast"].id,
                department_id=ent["mech"].id,
                title="Press X200 Torque Spec",
                doc_type="specification",
                scope_key="project:press-x200",
                status="approved",
                uploaded_by=ent["ast_mgr"].id,
            )
        )
        session.add(
            DocumentVersion(
                id=ver_id,
                tenant_id=ent["ast"].id,
                department_id=ent["mech"].id,
                document_id=doc_id,
                revision_number=1,
                storage_rel_path="COMP003/mech/x200.pdf",
                original_filename="x200.pdf",
                mime_type="application/pdf",
                file_size_bytes=1024,
                sha256_checksum="a" * 64,
                approval_status="approved",
                uploaded_by=ent["ast_mgr"].id,
            )
        )
        session.add(
            DocumentChunk(
                id=chunk_id,
                tenant_id=ent["ast"].id,
                department_id=ent["mech"].id,
                document_id=doc_id,
                document_version_id=ver_id,
                chunk_index=0,
                content="Main hydraulic cylinder bolt torque is 420 Nm.",
                embedding=sample_vec,
            )
        )

    try:
        # Finance may see its own seeded chunks, never the Mechanical project chunk
        fin_ctx = DbSecurityContext(
            tenant_id=ent["ast"].id,
            employee_id=ent["ast_fin"].id,
            role_type="employee",
            active_department_id=ent["fin"].id,
            authorized_department_ids=[ent["fin"].id],
        )
        async for session in get_scoped_session(app_factory, fin_ctx):
            chunks = (
                await session.execute(
                    select(DocumentChunk).order_by(DocumentChunk.embedding.cosine_distance(sample_vec))
                )
            ).scalars().all()
            assert chunk_id not in {c.id for c in chunks}
            assert all(c.department_id == ent["fin"].id for c in chunks)

        # Maintenance Manager sees the Mechanical chunk via project:press-x200 scope
        maint_ctx = DbSecurityContext(
            tenant_id=ent["ast"].id,
            employee_id=ent["ast_maint"].id,
            role_type="employee",
            active_department_id=ent["maint"].id,
            authorized_department_ids=[ent["maint"].id],
            active_role_ids=[ent["maint_mgr_role"].id],
            authorized_scope_keys=["project:press-x200"],
        )
        async for session in get_scoped_session(app_factory, maint_ctx):
            chunks = (
                await session.execute(
                    select(DocumentChunk).order_by(DocumentChunk.embedding.cosine_distance(sample_vec))
                )
            ).scalars().all()
            assert chunk_id in {c.id for c in chunks}
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                {"id": doc_id},
            )


@pytest.mark.asyncio
async def test_super_admin_has_zero_access_to_knowledge_schema(db_sessions) -> None:
    """Platform Operator / super_admin receives 0 rows on SELECT and cannot INSERT documents."""
    owner_factory, app_factory = db_sessions
    ent = await _load_asteron_and_kova_entities(owner_factory)

    doc_id = uuid.uuid4()
    async with owner_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                tenant_id=ent["ast"].id,
                department_id=ent["mech"].id,
                title="Press X200 Assembly Blueprint",
                doc_type="drawing",
                scope_key="project:press-x200",
                status="approved",
                uploaded_by=ent["ast_cadmin"].id,
            )
        )

    try:
        platform_ctx = DbSecurityContext(
            tenant_id=PLATFORM_SENTINEL_ID,
            employee_id=PLATFORM_SENTINEL_ID,
            role_type="super_admin",
        )
        tenant_super_ctx = DbSecurityContext(
            tenant_id=ent["ast"].id,
            employee_id=PLATFORM_SENTINEL_ID,
            role_type="super_admin",
        )
        for ctx in (platform_ctx, tenant_super_ctx):
            async for session in get_scoped_session(app_factory, ctx):
                docs = (await session.execute(select(Document))).scalars().all()
                assert docs == []

            # Use a valid employee UUID for uploaded_by so FK errors cannot mask an RLS bypass.
            with pytest.raises(DBAPIError):
                async for session in get_scoped_session(app_factory, ctx):
                    session.add(
                        Document(
                            tenant_id=ent["ast"].id,
                            department_id=ent["mech"].id,
                            title="Illegal Super Admin Upload",
                            doc_type="sop",
                            status="pending",
                            uploaded_by=ent["ast_cadmin"].id,
                        )
                    )
                    await session.flush()
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                {"id": doc_id},
            )


@pytest.mark.asyncio
async def test_four_read_permission_tiers_and_open_feedback_in_rls(db_sessions) -> None:
    """Verify all 4 read tiers and cross-department feedback submission in PostgreSQL RLS."""
    owner_factory, app_factory = db_sessions
    ent = await _load_asteron_and_kova_entities(owner_factory)

    x200_drawing_id = uuid.uuid4()
    x200_spec_id = uuid.uuid4()
    secret_rd_spec_id = uuid.uuid4()
    mech_budget_id = uuid.uuid4()
    kova_arch_id = uuid.uuid4()
    fb_id = uuid.uuid4()

    async with owner_factory() as session, session.begin():
        session.add_all(
            [
                Document(
                    id=x200_drawing_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    title="Press X200 Hydraulic Blueprint",
                    doc_type="drawing",
                    scope_key="project:press-x200",
                    status="approved",
                    uploaded_by=ent["ast_mgr"].id,
                ),
                Document(
                    id=x200_spec_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    title="Press X200 Commissioning Specification",
                    doc_type="specification",
                    scope_key="project:press-x200",
                    status="approved",
                    uploaded_by=ent["ast_mgr"].id,
                ),
                Document(
                    id=secret_rd_spec_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    title="NextGen Prototype Specification",
                    doc_type="specification",
                    scope_key="project:nextgen-secret",
                    status="approved",
                    uploaded_by=ent["ast_mgr"].id,
                ),
                Document(
                    id=mech_budget_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    title="Mechanical Dept Cost Sheet",
                    doc_type="financial_report",
                    status="approved",
                    uploaded_by=ent["ast_mgr"].id,
                ),
                Document(
                    id=kova_arch_id,
                    tenant_id=ent["kova"].id,
                    department_id=ent["kova_eng"].id,
                    title="Kova Cloud Architecture",
                    doc_type="technical_spec",
                    status="approved",
                    uploaded_by=ent["kova_cto"].id,
                ),
            ]
        )

    try:
        qdir_ctx = DbSecurityContext(
            tenant_id=ent["ast"].id,
            employee_id=ent["ast_qdir"].id,
            role_type="employee",
            active_department_id=ent["qual"].id,
            authorized_department_ids=[ent["qual"].id],
            active_role_ids=[ent["qual_dir_role"].id],
        )
        async for session in get_scoped_session(app_factory, qdir_ctx):
            qdir_docs = {d.id for d in (await session.execute(select(Document))).scalars().all()}
            assert x200_drawing_id in qdir_docs
            assert x200_spec_id not in qdir_docs
            assert mech_budget_id not in qdir_docs

            session.add(
                Feedback(
                    id=fb_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    submitted_by=ent["ast_qdir"].id,
                    document_id=x200_drawing_id,
                    content="Add ISO tolerance note to flange callout.",
                    expires_at=datetime.now(UTC) + timedelta(days=30),
                )
            )
            await session.flush()

        maint_ctx = DbSecurityContext(
            tenant_id=ent["ast"].id,
            employee_id=ent["ast_maint"].id,
            role_type="employee",
            active_department_id=ent["maint"].id,
            authorized_department_ids=[ent["maint"].id],
            active_role_ids=[ent["maint_mgr_role"].id],
            authorized_scope_keys=["project:press-x200"],
        )
        async for session in get_scoped_session(app_factory, maint_ctx):
            maint_docs = {d.id for d in (await session.execute(select(Document))).scalars().all()}
            # Accessible via Excel cross-department grant (Mechanical drawings)
            assert x200_drawing_id in maint_docs
            # Accessible via scoped project grant (project:press-x200)
            assert x200_spec_id in maint_docs
            # Blocked: different project scope and excluded from cross-department drawing grant
            assert secret_rd_spec_id not in maint_docs
            assert mech_budget_id not in maint_docs

        cto_ctx = DbSecurityContext(
            tenant_id=ent["kova"].id,
            employee_id=ent["kova_cto"].id,
            role_type="employee",
            active_role_ids=[ent["cto_role"].id],
        )
        async for session in get_scoped_session(app_factory, cto_ctx):
            cto_docs = {d.id for d in (await session.execute(select(Document))).scalars().all()}
            assert kova_arch_id in cto_docs
            assert x200_drawing_id not in cto_docs
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM knowledge_admin_schema.feedback WHERE id = :id"),
                {"id": fb_id},
            )
            await session.execute(
                text(
                    "DELETE FROM knowledge_admin_schema.documents "
                    "WHERE id IN (:d1, :d2, :d3, :d4, :d5)"
                ),
                {
                    "d1": x200_drawing_id,
                    "d2": x200_spec_id,
                    "d3": secret_rd_spec_id,
                    "d4": mech_budget_id,
                    "d5": kova_arch_id,
                },
            )


@pytest.mark.asyncio
async def test_chat_thread_isolation_between_employees(db_sessions) -> None:
    """Employees cannot read another employee's chat threads even within the same tenant."""
    owner_factory, app_factory = db_sessions
    ent = await _load_asteron_and_kova_entities(owner_factory)

    mgr_ctx = DbSecurityContext(
        tenant_id=ent["ast"].id,
        employee_id=ent["ast_mgr"].id,
        role_type="employee",
        active_department_id=ent["mech"].id,
        authorized_department_ids=[ent["mech"].id],
    )
    cadmin_ctx = DbSecurityContext(
        tenant_id=ent["ast"].id,
        employee_id=ent["ast_cadmin"].id,
        role_type="content_admin",
    )

    thread_id = uuid.uuid4()
    try:
        async for session in get_scoped_session(app_factory, mgr_ctx):
            session.add(
                ChatThread(
                    id=thread_id,
                    tenant_id=ent["ast"].id,
                    department_id=ent["mech"].id,
                    employee_id=ent["ast_mgr"].id,
                    title="Press X200 Tolerance Review",
                )
            )
            await session.flush()

        async for session in get_scoped_session(app_factory, cadmin_ctx):
            threads = (await session.execute(select(ChatThread))).scalars().all()
            assert not any(t.id == thread_id for t in threads)
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM system_schema.chat_threads WHERE id = :id"),
                {"id": thread_id},
            )