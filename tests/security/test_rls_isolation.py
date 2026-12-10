import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.database.models import ChatThread, Department, Document, Employee, Tenant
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


async def _load_seed_entities(owner_factory):
    """Fetch seeded Tenant A (ABC) and Tenant B (XYZ) IDs using the owner connection."""
    async with owner_factory() as session:
        abc = (await session.execute(select(Tenant).where(Tenant.code == "ABC"))).scalar_one()
        xyz = (await session.execute(select(Tenant).where(Tenant.code == "XYZ"))).scalar_one()

        prod = (
            await session.execute(
                select(Department).where(Department.tenant_id == abc.id, Department.code == "PROD")
            )
        ).scalar_one()
        maint = (
            await session.execute(
                select(Department).where(Department.tenant_id == abc.id, Department.code == "MAINT")
            )
        ).scalar_one()
        xyz_eng = (
            await session.execute(
                select(Department).where(Department.tenant_id == xyz.id, Department.code == "ENG")
            )
        ).scalar_one()

        abc_super = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == abc.id, Employee.employee_code == "ADMIN01"
                )
            )
        ).scalar_one()
        abc_content = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == abc.id, Employee.employee_code == "CADMIN01"
                )
            )
        ).scalar_one()
        rahul = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == abc.id, Employee.employee_code == "EMP001"
                )
            )
        ).scalar_one()
        meera = (
            await session.execute(
                select(Employee).where(
                    Employee.tenant_id == xyz.id, Employee.employee_code == "EMP101"
                )
            )
        ).scalar_one()

        return {
            "abc": abc,
            "xyz": xyz,
            "prod": prod,
            "maint": maint,
            "xyz_eng": xyz_eng,
            "abc_super": abc_super,
            "abc_content": abc_content,
            "rahul": rahul,
            "meera": meera,
        }


@pytest.mark.asyncio
async def test_super_admin_has_zero_access_to_knowledge_schema(db_sessions) -> None:
    """Super Admin must receive 0 rows on SELECT and be blocked from INSERT on documents."""
    owner_factory, app_factory = db_sessions
    entities = await _load_seed_entities(owner_factory)

    doc_id = uuid.uuid4()
    async with owner_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                tenant_id=entities["abc"].id,
                department_id=entities["prod"].id,
                title="Press Line SOP-01",
                doc_type="sop",
                status="approved",
                uploaded_by=entities["abc_content"].id,
            )
        )

    try:
        super_ctx = DbSecurityContext(
            tenant_id=entities["abc"].id,
            employee_id=entities["abc_super"].id,
            role_type="super_admin",
        )
        async for session in get_scoped_session(app_factory, super_ctx):
            docs = (await session.execute(select(Document))).scalars().all()
            assert docs == []

        with pytest.raises(DBAPIError):
            async for session in get_scoped_session(app_factory, super_ctx):
                session.add(
                    Document(
                        tenant_id=entities["abc"].id,
                        department_id=entities["prod"].id,
                        title="Illegal Super Admin Upload",
                        doc_type="sop",
                        status="pending",
                        uploaded_by=entities["abc_super"].id,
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
async def test_employee_department_upload_and_cross_tenant_isolation(db_sessions) -> None:
    """Employee can view tenant docs and upload to own dept, but not unauthorized depts/tenants."""
    owner_factory, app_factory = db_sessions
    entities = await _load_seed_entities(owner_factory)

    rahul_ctx = DbSecurityContext(
        tenant_id=entities["abc"].id,
        employee_id=entities["rahul"].id,
        role_type="employee",
        active_department_id=entities["prod"].id,
        authorized_department_ids=[entities["prod"].id],
    )

    created_doc_id = uuid.uuid4()
    try:
        async for session in get_scoped_session(app_factory, rahul_ctx):
            session.add(
                Document(
                    id=created_doc_id,
                    tenant_id=entities["abc"].id,
                    department_id=entities["prod"].id,
                    title="Operator Field Note",
                    doc_type="sop",
                    status="pending",
                    uploaded_by=entities["rahul"].id,
                )
            )
            await session.flush()

        with pytest.raises(DBAPIError):
            async for session in get_scoped_session(app_factory, rahul_ctx):
                session.add(
                    Document(
                        tenant_id=entities["abc"].id,
                        department_id=entities["maint"].id,
                        title="Unauthorized Maintenance Upload",
                        doc_type="sop",
                        status="pending",
                        uploaded_by=entities["rahul"].id,
                    )
                )
                await session.flush()

        meera_ctx = DbSecurityContext(
            tenant_id=entities["xyz"].id,
            employee_id=entities["meera"].id,
            role_type="employee",
            active_department_id=entities["xyz_eng"].id,
            authorized_department_ids=[entities["xyz_eng"].id],
        )
        async for session in get_scoped_session(app_factory, meera_ctx):
            visible_docs = (await session.execute(select(Document))).scalars().all()
            assert all(d.tenant_id == entities["xyz"].id for d in visible_docs)
            assert not any(d.id == created_doc_id for d in visible_docs)
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM knowledge_admin_schema.documents WHERE id = :id"),
                {"id": created_doc_id},
            )


@pytest.mark.asyncio
async def test_chat_thread_isolation_between_employees(db_sessions) -> None:
    """Employees cannot read another employee's chat threads even within the same tenant."""
    owner_factory, app_factory = db_sessions
    entities = await _load_seed_entities(owner_factory)

    rahul_ctx = DbSecurityContext(
        tenant_id=entities["abc"].id,
        employee_id=entities["rahul"].id,
        role_type="employee",
        active_department_id=entities["prod"].id,
        authorized_department_ids=[entities["prod"].id],
    )
    content_admin_ctx = DbSecurityContext(
        tenant_id=entities["abc"].id,
        employee_id=entities["abc_content"].id,
        role_type="content_admin",
    )

    thread_id = uuid.uuid4()
    try:
        async for session in get_scoped_session(app_factory, rahul_ctx):
            session.add(
                ChatThread(
                    id=thread_id,
                    tenant_id=entities["abc"].id,
                    department_id=entities["prod"].id,
                    employee_id=entities["rahul"].id,
                    title="Hydraulic Pump Troubleshooting",
                )
            )
            await session.flush()

        async for session in get_scoped_session(app_factory, content_admin_ctx):
            threads = (await session.execute(select(ChatThread))).scalars().all()
            assert not any(t.id == thread_id for t in threads)
    finally:
        async with owner_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM system_schema.chat_threads WHERE id = :id"),
                {"id": thread_id},
            )