import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database.models import (
    Department,
    DepartmentQuota,
    Employee,
    EmployeeDepartment,
    Role,
    Tenant,
    TenantRoleAssignment,
)
from app.database.session import create_engine_and_sessionmaker
from app.logging_config import configure_logging

configure_logging("INFO")
logger = logging.getLogger(__name__)

# Temporary placeholder hash; Phase 3 replaces this with live Argon2id password hashing.
DEV_PLACEHOLDER_HASH = "$argon2id$v=19$m=65536,t=3,p=4$cGxhY2Vob2xkZXJzYWx0$placeholderhashvalue"


async def _get_system_role(session: AsyncSession, code: str) -> Role:
    result = await session.execute(
        select(Role).where(Role.tenant_id.is_(None), Role.code == code)
    )
    return result.scalar_one()


async def _get_or_create_tenant(session: AsyncSession, code: str, name: str) -> Tenant:
    result = await session.execute(select(Tenant).where(Tenant.code == code))
    tenant = result.scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(code=code, name=name)
        session.add(tenant)
        await session.flush()
    return tenant


async def _get_or_create_department(
    session: AsyncSession, tenant: Tenant, code: str, name: str
) -> Department:
    result = await session.execute(
        select(Department).where(Department.tenant_id == tenant.id, Department.code == code)
    )
    dept = result.scalar_one_or_none()
    if dept is None:
        dept = Department(tenant_id=tenant.id, code=code, name=name)
        session.add(dept)
        await session.flush()
        session.add(DepartmentQuota(tenant_id=tenant.id, department_id=dept.id))
    return dept


async def _get_or_create_employee(
    session: AsyncSession,
    tenant: Tenant,
    employee_code: str,
    full_name: str,
    email: str,
) -> Employee:
    result = await session.execute(
        select(Employee).where(
            Employee.tenant_id == tenant.id, Employee.employee_code == employee_code
        )
    )
    emp = result.scalar_one_or_none()
    if emp is None:
        emp = Employee(
            tenant_id=tenant.id,
            employee_code=employee_code,
            full_name=full_name,
            email=email,
            password_hash=DEV_PLACEHOLDER_HASH,
        )
        session.add(emp)
        await session.flush()
    return emp


async def seed() -> None:
    """Seed two isolated tenants with Super Admin, Content Admin, and Employees."""
    settings = get_settings()
    engine, session_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    try:
        async with session_factory() as session, session.begin():
            super_admin_role = await _get_system_role(session, "super_admin")
            content_admin_role = await _get_system_role(session, "content_admin")
            dept_lead_role = await _get_system_role(session, "department_lead")
            junior_eng_role = await _get_system_role(session, "junior_engineer")

            # Tenant A: ABC Manufacturing (MAINT created without Rahul membership for isolation tests)
            abc = await _get_or_create_tenant(session, "ABC", "ABC Manufacturing")
            prod = await _get_or_create_department(session, abc, "PROD", "Production")
            qual = await _get_or_create_department(session, abc, "QUAL", "Quality Assurance")
            await _get_or_create_department(session, abc, "MAINT", "Maintenance")

            abc_super = await _get_or_create_employee(
                session, abc, "ADMIN01", "Anita Desai", "anita@abc-mfg.example"
            )
            abc_content = await _get_or_create_employee(
                session, abc, "CADMIN01", "Vikram Shah", "vikram@abc-mfg.example"
            )
            rahul = await _get_or_create_employee(
                session, abc, "EMP001", "Rahul Sharma", "rahul@abc-mfg.example"
            )

            for emp, role in [
                (abc_super, super_admin_role),
                (abc_content, content_admin_role),
            ]:
                exists = await session.execute(
                    select(TenantRoleAssignment).where(
                        TenantRoleAssignment.tenant_id == abc.id,
                        TenantRoleAssignment.employee_id == emp.id,
                        TenantRoleAssignment.role_id == role.id,
                    )
                )
                if exists.scalar_one_or_none() is None:
                    session.add(
                        TenantRoleAssignment(
                            tenant_id=abc.id, employee_id=emp.id, role_id=role.id
                        )
                    )

            # Rahul is Department Lead in Production and Junior Engineer in Quality
            for dept, role, primary in [
                (prod, dept_lead_role, True),
                (qual, junior_eng_role, False),
            ]:
                exists = await session.execute(
                    select(EmployeeDepartment).where(
                        EmployeeDepartment.tenant_id == abc.id,
                        EmployeeDepartment.employee_id == rahul.id,
                        EmployeeDepartment.department_id == dept.id,
                    )
                )
                if exists.scalar_one_or_none() is None:
                    session.add(
                        EmployeeDepartment(
                            tenant_id=abc.id,
                            employee_id=rahul.id,
                            department_id=dept.id,
                            role_id=role.id,
                            is_primary=primary,
                        )
                    )

            # Tenant B: XYZ Industries (strictly isolated)
            xyz = await _get_or_create_tenant(session, "XYZ", "XYZ Industries")
            xyz_eng = await _get_or_create_department(session, xyz, "ENG", "Engineering")
            xyz_emp = await _get_or_create_employee(
                session, xyz, "EMP101", "Meera Nair", "meera@xyz-ind.example"
            )
            exists_xyz = await session.execute(
                select(EmployeeDepartment).where(
                    EmployeeDepartment.tenant_id == xyz.id,
                    EmployeeDepartment.employee_id == xyz_emp.id,
                    EmployeeDepartment.department_id == xyz_eng.id,
                )
            )
            if exists_xyz.scalar_one_or_none() is None:
                session.add(
                    EmployeeDepartment(
                        tenant_id=xyz.id,
                        employee_id=xyz_emp.id,
                        department_id=xyz_eng.id,
                        role_id=dept_lead_role.id,
                        is_primary=True,
                    )
                )

        logger.info("Seeded ABC Manufacturing (Prod/Qual/Maint) and XYZ Industries successfully.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())