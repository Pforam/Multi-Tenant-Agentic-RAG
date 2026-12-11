import asyncio
import logging
import re
from typing import TypedDict

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.password import hash_password
from app.config import get_settings
from app.database.models import (
    Department,
    DepartmentQuota,
    Employee,
    EmployeeDepartment,
    Permission,
    Role,
    RoleCrossDepartmentAccess,
    RolePermission,
    ScopedAccessAssignment,
    Tenant,
    TenantRoleAssignment,
)
from app.database.session import create_engine_and_sessionmaker
from app.logging_config import configure_logging

configure_logging("INFO")
logger = logging.getLogger(__name__)

DEV_DEFAULT_PASSWORD = "Password123!"


class CompanySpec(TypedDict):
    name: str
    executives: list[str]
    departments: dict[str, list[str]]


COMPANY_DATA: dict[str, CompanySpec] = {
    "COMP001": {
        "name": "Kova Technologies Pvt. Ltd.",
        "executives": [
            "Chairperson / Board Members",
            "Chief Executive Officer",
            "Chief Technology Officer (CTO)",
            "Chief Financial Officer (CFO)",
            "Chief Operating Officer (COO)",
            "Chief Human Resources Officer (CHRO)",
            "Chief Product Officer (CPO)",
            "Chief Revenue Officer (CRO)",
        ],
        "departments": {
            "Engineering & Software Development": [
                "VP of Engineering",
                "Director of Engineering",
                "Engineering Manager",
                "Technical Lead",
                "Senior Software Engineer",
                "Software Engineer",
                "Junior Software Engineer",
                "Frontend Developer",
                "Backend Developer",
                "Full Stack Developer",
            ],
            "AI & Data Science": [
                "Director of AI & Data Science",
                "AI Engineering Manager",
                "Data Science Manager",
                "AI Team Lead",
                "Data Science Team Lead",
                "Senior Machine Learning Engineer",
                "Senior Data Scientist",
                "Machine Learning Engineer",
                "AI Engineer",
                "Data Scientist",
                "Data Engineer",
                "Junior AI Engineer",
                "Junior Data Analyst",
            ],
            "DevOps & Cloud Infrastructure": [
                "Director of Infrastructure",
                "DevOps Manager",
                "Cloud Operations Manager",
                "DevOps Team Lead",
                "Senior DevOps Engineer",
                "Senior Cloud Engineer",
                "DevOps Engineer",
                "Cloud Engineer",
                "Site Reliability Engineer",
                "Junior DevOps Engineer",
            ],
            "Quality Assurance & Testing": [
                "QA Director",
                "QA Manager",
                "QA Lead",
                "Senior QA Engineer",
                "Automation Test Lead",
                "QA Engineer",
                "Software Test Engineer",
                "Automation Test Engineer",
                "Junior QA Engineer",
            ],
            "Product Management": [
                "VP of Product",
                "Product Director",
                "Product Manager",
                "Senior Product Owner",
                "Product Owner",
                "Associate Product Manager",
                "Business Analyst",
                "Junior Business Analyst",
            ],
            "UI/UX & Product Design": [
                "Head of Design",
                "Design Manager",
                "UX Lead",
                "UI Lead",
                "Senior UX Designer",
                "Senior UI Designer",
                "UI Designer",
                "UX Researcher",
                "Product Designer",
                "Junior UI/UX Designer",
            ],
            "Human Resources & People Operations": [
                "HR Director",
                "HR Manager",
                "Talent Acquisition Lead",
                "HR Operations Lead",
                "Senior HR Business Partner",
                "Senior Recruiter",
                "HR Executive",
                "Technical Recruiter",
                "Learning & Development Specialist",
                "HR Coordinator",
            ],
            "Finance & Accounting": [
                "Finance Director",
                "Finance Manager",
                "Accounts Manager",
                "Financial Controller",
                "Senior Accountant",
                "Accountant",
                "Accounts Payable Executive",
                "Accounts Receivable Executive",
                "Payroll Specialist",
                "Junior Accountant",
            ],
            "Sales & Business Development": [
                "VP of Sales",
                "Regional Sales Director",
                "Sales Manager",
                "Key Account Manager",
                "Business Development Manager",
                "Account Executive",
                "Business Development Executive",
                "Sales Development Representative",
                "Junior Sales Executive",
            ],
            "Marketing & Communications": [
                "Marketing Director",
                "Marketing Manager",
                "Digital Marketing Lead",
                "Content Marketing Lead",
                "SEO Specialist",
                "Social Media Manager",
                "Content Writer",
                "Graphic Designer",
                "Performance Marketing Executive",
                "Marketing Intern",
            ],
            "Customer Success & Support": [
                "Director of Customer Success",
                "Customer Success Manager",
                "Support Team Lead",
                "Senior Customer Success Manager",
                "Technical Support Lead",
                "Customer Success Executive",
                "Technical Support Engineer",
                "Customer Support Executive",
                "Support Associate",
            ],
            "Legal, Risk & Compliance": [
                "General Counsel",
                "Legal Director",
                "Legal Manager",
                "Compliance Manager",
                "Senior Legal Counsel",
                "Legal Counsel",
                "Compliance Officer",
                "Risk Analyst",
                "Legal Associate",
            ],
        },
    },
    "COMP002": {
        "name": "Navjeevan Healthcare Ltd.",
        "executives": [
            "Chairperson / Board Members",
            "Managing Director / CEO",
            "Chief Medical Officer (CMO)",
            "Chief Operating Officer (COO)",
            "Chief Financial Officer (CFO)",
            "Chief Human Resources Officer (CHRO)",
            "Chief Nursing Officer (CNO)",
            "Chief Information Officer (CIO)",
        ],
        "departments": {
            "Medical Services / Clinical Operations": [
                "Medical Director",
                "Head of Clinical Services",
                "Department Head / Head of Specialty",
                "Senior Consultant",
                "Consultant Physician",
                "Specialist Doctor",
                "Resident Medical Officer",
                "Junior Resident",
                "Medical Intern",
            ],
            "Nursing Services": [
                "Director of Nursing",
                "Nursing Superintendent",
                "Deputy Nursing Superintendent",
                "Nursing Supervisor",
                "Ward In-charge",
                "Senior Staff Nurse",
                "Staff Nurse",
                "Junior Staff Nurse",
                "Nursing Assistant",
            ],
            "Emergency & Critical Care": [
                "Head of Emergency Medicine",
                "Emergency Department Manager",
                "Emergency Consultant",
                "ICU Consultant",
                "Senior Emergency Physician",
                "Emergency Medical Officer",
                "Critical Care Nurse",
                "Paramedic",
                "Emergency Care Technician",
            ],
            "Diagnostics & Laboratory Services": [
                "Director of Laboratory Services",
                "Laboratory Manager",
                "Pathology Department Head",
                "Radiology Department Head",
                "Senior Pathologist",
                "Senior Radiologist",
                "Medical Laboratory Technologist",
                "Radiology Technician",
                "Phlebotomist",
                "Laboratory Assistant",
            ],
            "Pharmacy": [
                "Chief Pharmacist",
                "Pharmacy Manager",
                "Senior Pharmacist",
                "Pharmacy Supervisor",
                "Clinical Pharmacist",
                "Hospital Pharmacist",
                "Pharmacy Assistant",
                "Pharmacy Technician",
            ],
            "Hospital Administration": [
                "Hospital Administrator",
                "Deputy Hospital Administrator",
                "Administration Manager",
                "Front Office Manager",
                "Patient Relations Manager",
                "Hospital Administration Executive",
                "Patient Relations Executive",
                "Receptionist",
                "Administrative Assistant",
            ],
            "Human Resources": [
                "HR Director",
                "HR Manager",
                "Talent Acquisition Manager",
                "Senior HR Executive",
                "HR Executive",
                "Recruitment Specialist",
                "Training Coordinator",
                "HR Assistant",
            ],
            "Finance & Billing": [
                "Finance Director",
                "Finance Manager",
                "Billing Manager",
                "Accounts Manager",
                "Senior Billing Executive",
                "Senior Accountant",
                "Medical Billing Executive",
                "Insurance Claims Executive",
                "Accounts Executive",
                "Billing Assistant",
            ],
            "IT & Hospital Information Systems": [
                "IT Director",
                "IT Manager",
                "Infrastructure Manager",
                "Application Support Manager",
                "Systems Administrator",
                "Network Administrator",
                "IT Support Engineer",
                "HIS Application Specialist",
                "Database Administrator",
                "IT Support Technician",
            ],
            "Quality Assurance & Patient Safety": [
                "Director of Quality",
                "Quality Manager",
                "Patient Safety Manager",
                "Quality Assurance Lead",
                "Quality Executive",
                "Clinical Audit Officer",
                "Infection Control Officer",
                "Quality Assistant",
            ],
            "Facility Management & Maintenance": [
                "Head of Facilities",
                "Facility Manager",
                "Maintenance Manager",
                "Electrical Supervisor",
                "Mechanical Supervisor",
                "Electrician",
                "HVAC Technician",
                "Maintenance Technician",
                "Facility Assistant",
            ],
            "Procurement & Supply Chain": [
                "Supply Chain Director",
                "Procurement Manager",
                "Inventory Manager",
                "Procurement Supervisor",
                "Procurement Executive",
                "Inventory Controller",
                "Storekeeper",
                "Warehouse Assistant",
            ],
        },
    },
    "COMP003": {
        "name": "Asteron Industrial Systems Ltd.",
        "executives": [
            "Chairperson / Board Members",
            "Managing Director / CEO",
            "Chief Operating Officer (COO)",
            "CTO / Engineering Director",
            "Chief Financial Officer (CFO)",
            "Chief Human Resources Officer (CHRO)",
            "Chief Supply Chain Officer",
            "Chief Commercial Officer",
        ],
        "departments": {
            "Production & Manufacturing": [
                "Director of Manufacturing",
                "Production Manager",
                "Plant Manager",
                "Production Supervisor",
                "Shift In-charge",
                "Production Engineer",
                "Machine Operator",
                "Assembly Technician",
                "Fabrication Worker",
                "Production Assistant",
            ],
            "Mechanical & Product Engineering": [
                "Engineering Director",
                "Engineering Manager",
                "Mechanical Design Manager",
                "Product Development Manager",
                "Senior Mechanical Engineer",
                "Design Lead",
                "Mechanical Design Engineer",
                "CAD Engineer",
                "Product Development Engineer",
                "Junior Design Engineer",
                "CAD Technician",
            ],
            "Electrical & Automation Engineering": [
                "Head of Automation",
                "Electrical Engineering Manager",
                "Automation Manager",
                "Senior Electrical Engineer",
                "PLC Programming Lead",
                "Electrical Engineer",
                "PLC Programmer",
                "Control Systems Engineer",
                "Robotics Engineer",
                "Junior Electrical Engineer",
                "Automation Technician",
            ],
            "Quality Control & Quality Assurance": [
                "Quality Director",
                "Quality Manager",
                "Quality Assurance Manager",
                "Quality Control Manager",
                "Quality Supervisor",
                "Senior Quality Engineer",
                "Quality Inspector",
                "Metrology Technician",
                "Quality Engineer",
                "Inspection Technician",
                "Quality Assistant",
            ],
            "Maintenance & Utilities": [
                "Maintenance Director",
                "Maintenance Manager",
                "Mechanical Maintenance Supervisor",
                "Electrical Maintenance Supervisor",
                "Senior Maintenance Engineer",
                "Maintenance Engineer",
                "Electrician",
                "Fitter",
                "HVAC Technician",
                "Maintenance Technician",
                "Maintenance Assistant",
            ],
            "Supply Chain & Logistics": [
                "Supply Chain Director",
                "Supply Chain Manager",
                "Logistics Manager",
                "Warehouse Manager",
                "Procurement Manager",
                "Procurement Specialist",
                "Inventory Controller",
                "Logistics Coordinator",
                "Warehouse Supervisor",
                "Warehouse Associate",
                "Dispatch Executive",
            ],
            "Procurement & Vendor Management": [
                "Procurement Director",
                "Procurement Manager",
                "Strategic Sourcing Manager",
                "Vendor Development Manager",
                "Senior Procurement Officer",
                "Purchase Officer",
                "Vendor Relationship Executive",
                "Sourcing Specialist",
                "Purchase Assistant",
            ],
            "Research & Development": [
                "R&D Director",
                "R&D Manager",
                "Research Team Lead",
                "Product Innovation Manager",
                "Senior R&D Engineer",
                "R&D Engineer",
                "Prototype Engineer",
                "Materials Engineer",
                "Junior Research Engineer",
                "Laboratory Technician",
            ],
            "Health, Safety & Environment": [
                "HSE Director",
                "HSE Manager",
                "Safety Manager",
                "Safety Supervisor",
                "Senior Safety Officer",
                "Environmental Officer",
                "Industrial Hygienist",
                "Safety Officer",
                "HSE Assistant",
            ],
            "Finance & Accounts": [
                "Finance Director",
                "Finance Manager",
                "Cost Accounting Manager",
                "Accounts Manager",
                "Senior Financial Analyst",
                "Cost Accountant",
                "Financial Accountant",
                "Accounts Payable Executive",
                "Accounts Receivable Executive",
                "Junior Accountant",
            ],
            "Sales & Marketing": [
                "Sales Director",
                "Regional Sales Manager",
                "Industrial Sales Manager",
                "Marketing Manager",
                "Key Account Manager",
                "Sales Engineer",
                "Business Development Executive",
                "Marketing Executive",
                "Sales Coordinator",
            ],
            "Human Resources & Administration": [
                "HR Director",
                "HR Manager",
                "Employee Relations Manager",
                "Recruitment Manager",
                "HR Business Partner",
                "HR Executive",
                "Payroll Executive",
                "Training Coordinator",
                "HR Assistant",
                "Administration Assistant",
            ],
        },
    },
}


def _slug_code(label: str, max_len: int = 32) -> str:
    """Convert a human-readable department or designation into an uppercase code."""
    cleaned = re.sub(r"[^A-Z0-9]+", "_", label.upper()).strip("_")
    return cleaned[:max_len]


async def _ensure_runtime_db_role(session: AsyncSession) -> None:
    """Ensure the non-superuser runtime DB role matches APP_DB_USER and APP_DB_PASSWORD."""
    settings = get_settings()
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", settings.app_db_user):
        raise ValueError(f"Invalid APP_DB_USER identifier: {settings.app_db_user}")
    escaped_pwd = settings.app_db_password.replace("'", "''")
    await session.execute(
        text(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{settings.app_db_user}') THEN
                    CREATE ROLE {settings.app_db_user} LOGIN PASSWORD '{escaped_pwd}';
                ELSE
                    ALTER ROLE {settings.app_db_user} WITH LOGIN PASSWORD '{escaped_pwd}';
                END IF;
            END $$;
            """
        )
    )


async def _get_system_role(session: AsyncSession, code: str) -> Role:
    result = await session.execute(
        select(Role).where(Role.tenant_id.is_(None), Role.code == code)
    )
    return result.scalar_one()


async def _get_permission_map(session: AsyncSession) -> dict[str, Permission]:
    rows = (await session.execute(select(Permission))).scalars().all()
    return {p.code: p for p in rows}


async def _grant_role_permissions(
    session: AsyncSession,
    role: Role,
    perm_codes: list[str],
    perm_map: dict[str, Permission],
) -> None:
    for code in perm_codes:
        perm = perm_map[code]
        exists = await session.execute(
            select(RolePermission).where(
                RolePermission.role_id == role.id,
                RolePermission.permission_id == perm.id,
            )
        )
        if exists.scalar_one_or_none() is None:
            session.add(RolePermission(role_id=role.id, permission_id=perm.id))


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


async def _get_or_create_role(
    session: AsyncSession,
    *,
    tenant: Tenant,
    department: Department | None,
    scope: str,
    code: str,
    name: str,
) -> Role:
    dept_filter = (
        Role.department_id.is_(None)
        if department is None
        else Role.department_id == department.id
    )
    result = await session.execute(
        select(Role).where(
            Role.tenant_id == tenant.id,
            dept_filter,
            Role.scope == scope,
            Role.code == code,
        )
    )
    role = result.scalar_one_or_none()
    if role is None:
        role = Role(
            tenant_id=tenant.id,
            department_id=department.id if department else None,
            scope=scope,
            code=code,
            name=name,
            is_system=False,
        )
        session.add(role)
        await session.flush()
    return role


async def _get_or_create_employee(
    session: AsyncSession,
    *,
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
            password_hash=hash_password(DEV_DEFAULT_PASSWORD),
        )
        session.add(emp)
        await session.flush()
    return emp


async def _assign_tenant_role(
    session: AsyncSession, tenant: Tenant, employee: Employee, role: Role
) -> None:
    exists = await session.execute(
        select(TenantRoleAssignment).where(
            TenantRoleAssignment.tenant_id == tenant.id,
            TenantRoleAssignment.employee_id == employee.id,
            TenantRoleAssignment.role_id == role.id,
        )
    )
    if exists.scalar_one_or_none() is None:
        session.add(
            TenantRoleAssignment(
                tenant_id=tenant.id,
                employee_id=employee.id,
                role_id=role.id,
            )
        )


async def _assign_employee_dept(
    session: AsyncSession,
    *,
    tenant: Tenant,
    employee: Employee,
    department: Department,
    role: Role,
    is_primary: bool = True,
) -> None:
    exists = await session.execute(
        select(EmployeeDepartment).where(
            EmployeeDepartment.tenant_id == tenant.id,
            EmployeeDepartment.employee_id == employee.id,
            EmployeeDepartment.department_id == department.id,
        )
    )
    if exists.scalar_one_or_none() is None:
        session.add(
            EmployeeDepartment(
                tenant_id=tenant.id,
                employee_id=employee.id,
                department_id=department.id,
                role_id=role.id,
                is_primary=is_primary,
            )
        )


async def _ensure_cross_dept_grant(
    session: AsyncSession,
    *,
    tenant: Tenant,
    source_role: Role,
    grant_type: str,
    target_department: Department,
    allowed_doc_types: list[str],
    can_download: bool = True,
) -> None:
    exists = await session.execute(
        select(RoleCrossDepartmentAccess).where(
            RoleCrossDepartmentAccess.source_role_id == source_role.id,
            RoleCrossDepartmentAccess.grant_type == grant_type,
            RoleCrossDepartmentAccess.target_department_id == target_department.id,
        )
    )
    if exists.scalar_one_or_none() is None:
        session.add(
            RoleCrossDepartmentAccess(
                tenant_id=tenant.id,
                source_role_id=source_role.id,
                grant_type=grant_type,
                target_department_id=target_department.id,
                allowed_doc_types=allowed_doc_types,
                can_download=can_download,
                can_search_rag=True,
            )
        )


async def _ensure_scoped_assignment(
    session: AsyncSession,
    *,
    tenant: Tenant,
    scope_key: str,
    employee: Employee | None = None,
    role: Role | None = None,
    target_department: Department | None = None,
) -> None:
    emp_filter = (
        ScopedAccessAssignment.employee_id.is_(None)
        if employee is None
        else ScopedAccessAssignment.employee_id == employee.id
    )
    role_filter = (
        ScopedAccessAssignment.role_id.is_(None)
        if role is None
        else ScopedAccessAssignment.role_id == role.id
    )
    exists = await session.execute(
        select(ScopedAccessAssignment).where(
            ScopedAccessAssignment.tenant_id == tenant.id,
            ScopedAccessAssignment.scope_key == scope_key,
            emp_filter,
            role_filter,
        )
    )
    if exists.scalar_one_or_none() is None:
        session.add(
            ScopedAccessAssignment(
                tenant_id=tenant.id,
                scope_key=scope_key,
                employee_id=employee.id if employee else None,
                role_id=role.id if role else None,
                target_department_id=target_department.id if target_department else None,
                can_download=True,
                can_search_rag=True,
            )
        )


async def seed() -> None:
    """Seed COMP001 (Kova), COMP002 (Navjeevan), and COMP003 (Asteron) without hierarchy columns."""
    settings = get_settings()
    engine, session_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    try:
        async with session_factory() as session, session.begin():
            await _ensure_runtime_db_role(session)
            await session.execute(delete(Tenant).where(Tenant.code.in_(["ABC", "XYZ"])))

            super_admin_role = await _get_system_role(session, "super_admin")
            content_admin_role = await _get_system_role(session, "content_admin")
            perm_map = await _get_permission_map(session)

            tenants: dict[str, Tenant] = {}
            depts_by_tenant: dict[str, dict[str, Department]] = {}
            roles_by_tenant: dict[str, dict[tuple[str | None, str], Role]] = {}

            for comp_code, spec in COMPANY_DATA.items():
                tenant = await _get_or_create_tenant(session, comp_code, spec["name"])
                tenants[comp_code] = tenant
                depts_by_tenant[comp_code] = {}
                roles_by_tenant[comp_code] = {}

                for exec_name in spec["executives"]:
                    exec_role = await _get_or_create_role(
                        session,
                        tenant=tenant,
                        department=None,
                        scope="tenant",
                        code=_slug_code(exec_name, 64),
                        name=exec_name,
                    )
                    roles_by_tenant[comp_code][(None, exec_name)] = exec_role

                for dept_name, designations in spec["departments"].items():
                    dept = await _get_or_create_department(
                        session, tenant, _slug_code(dept_name, 32), dept_name
                    )
                    depts_by_tenant[comp_code][dept_name] = dept

                    for desig_name in designations:
                        role = await _get_or_create_role(
                            session,
                            tenant=tenant,
                            department=dept,
                            scope="department",
                            code=_slug_code(desig_name, 64),
                            name=desig_name,
                        )
                        roles_by_tenant[comp_code][(dept_name, desig_name)] = role

            read_only_perms = [
                "documents:home_department_read",
                "documents:download",
                "feedback:submit",
            ]
            lead_upload_perms = [
                "documents:home_department_read",
                "documents:download",
                "documents:upload",
                "feedback:submit",
            ]

            # --- COMP001: Kova Technologies Pvt. Ltd. ---
            kova = tenants["COMP001"]
            kova_admin = await _get_or_create_employee(
                session, tenant=kova, employee_code="KOVA_ADMIN", full_name="Anita Desai", email="anita@kova.example"
            )
            kova_cadmin = await _get_or_create_employee(
                session, tenant=kova, employee_code="KOVA_CADMIN", full_name="Vikram Shah", email="vikram@kova.example"
            )
            kova_cto = await _get_or_create_employee(
                session, tenant=kova, employee_code="KOVA_CTO", full_name="Arjun Mehta", email="arjun@kova.example"
            )
            kova_lead = await _get_or_create_employee(
                session, tenant=kova, employee_code="KOVA_LEAD", full_name="Rahul Sharma", email="rahul@kova.example"
            )
            kova_dev = await _get_or_create_employee(
                session, tenant=kova, employee_code="KOVA_DEV", full_name="Priya Nair", email="priya@kova.example"
            )

            await _assign_tenant_role(session, kova, kova_admin, super_admin_role)
            await _assign_tenant_role(session, kova, kova_cadmin, content_admin_role)

            cto_role = roles_by_tenant["COMP001"][(None, "Chief Technology Officer (CTO)")]
            await _grant_role_permissions(session, cto_role, ["documents:download"], perm_map)
            await _assign_tenant_role(session, kova, kova_cto, cto_role)
            for tech_dept_name in [
                "Engineering & Software Development",
                "AI & Data Science",
                "DevOps & Cloud Infrastructure",
                "Quality Assurance & Testing",
            ]:
                await _ensure_cross_dept_grant(
                    session,
                    tenant=kova,
                    source_role=cto_role,
                    grant_type="executive_scope",
                    target_department=depts_by_tenant["COMP001"][tech_dept_name],
                    allowed_doc_types=[],
                )

            tech_lead_role = roles_by_tenant["COMP001"][
                ("Engineering & Software Development", "Technical Lead")
            ]
            sw_eng_role = roles_by_tenant["COMP001"][
                ("Engineering & Software Development", "Software Engineer")
            ]
            await _grant_role_permissions(session, tech_lead_role, lead_upload_perms, perm_map)
            await _grant_role_permissions(session, sw_eng_role, read_only_perms, perm_map)

            eng_dept = depts_by_tenant["COMP001"]["Engineering & Software Development"]
            await _assign_employee_dept(
                session, tenant=kova, employee=kova_lead, department=eng_dept, role=tech_lead_role
            )
            await _assign_employee_dept(
                session, tenant=kova, employee=kova_dev, department=eng_dept, role=sw_eng_role
            )

            # --- COMP002: Navjeevan Healthcare Ltd. ---
            nav = tenants["COMP002"]
            nav_admin = await _get_or_create_employee(
                session, tenant=nav, employee_code="NAV_ADMIN", full_name="Dr. Suresh Rao", email="suresh@navjeevan.example"
            )
            nav_cadmin = await _get_or_create_employee(
                session, tenant=nav, employee_code="NAV_CADMIN", full_name="Kavita Joshi", email="kavita@navjeevan.example"
            )
            nav_doc = await _get_or_create_employee(
                session, tenant=nav, employee_code="NAV_DOC", full_name="Dr. Meera Iyer", email="meera@navjeevan.example"
            )
            nav_nurse = await _get_or_create_employee(
                session, tenant=nav, employee_code="NAV_NURSE", full_name="Sunita Verma", email="sunita@navjeevan.example"
            )

            await _assign_tenant_role(session, nav, nav_admin, super_admin_role)
            await _assign_tenant_role(session, nav, nav_cadmin, content_admin_role)

            consultant_role = roles_by_tenant["COMP002"][
                ("Medical Services / Clinical Operations", "Senior Consultant")
            ]
            nurse_role = roles_by_tenant["COMP002"][("Nursing Services", "Staff Nurse")]
            await _grant_role_permissions(session, consultant_role, read_only_perms, perm_map)
            await _grant_role_permissions(session, nurse_role, read_only_perms, perm_map)

            await _assign_employee_dept(
                session,
                tenant=nav,
                employee=nav_doc,
                department=depts_by_tenant["COMP002"]["Medical Services / Clinical Operations"],
                role=consultant_role,
            )
            await _assign_employee_dept(
                session,
                tenant=nav,
                employee=nav_nurse,
                department=depts_by_tenant["COMP002"]["Nursing Services"],
                role=nurse_role,
            )
            await _ensure_scoped_assignment(
                session,
                tenant=nav,
                scope_key="patient:case-881",
                employee=nav_doc,
            )

            # --- COMP003: Asteron Industrial Systems Ltd. ---
            ast = tenants["COMP003"]
            ast_admin = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_ADMIN", full_name="Rajeshwari Menon", email="admin@asteron.example"
            )
            ast_cadmin = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_CADMIN", full_name="Deepak Kulkarni", email="deepak@asteron.example"
            )
            ast_mgr = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_MGR", full_name="Rohan Deshmukh", email="rohan@asteron.example"
            )
            ast_cad = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_CAD", full_name="Sneha Patil", email="sneha@asteron.example"
            )
            ast_qdir = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_QDIR", full_name="Rajesh Khanna", email="rajesh@asteron.example"
            )
            ast_maint = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_MAINT", full_name="Karan Singh", email="karan@asteron.example"
            )
            ast_fin = await _get_or_create_employee(
                session, tenant=ast, employee_code="AST_FIN", full_name="Neha Gupta", email="neha@asteron.example"
            )

            await _assign_tenant_role(session, ast, ast_admin, super_admin_role)
            await _assign_tenant_role(session, ast, ast_cadmin, content_admin_role)

            mech_mgr_role = roles_by_tenant["COMP003"][
                ("Mechanical & Product Engineering", "Mechanical Design Manager")
            ]
            cad_eng_role = roles_by_tenant["COMP003"][
                ("Mechanical & Product Engineering", "CAD Engineer")
            ]
            qual_dir_role = roles_by_tenant["COMP003"][
                ("Quality Control & Quality Assurance", "Quality Director")
            ]
            maint_mgr_role = roles_by_tenant["COMP003"][
                ("Maintenance & Utilities", "Maintenance Manager")
            ]
            jr_acc_role = roles_by_tenant["COMP003"][
                ("Finance & Accounts", "Junior Accountant")
            ]

            await _grant_role_permissions(session, mech_mgr_role, lead_upload_perms, perm_map)
            await _grant_role_permissions(session, cad_eng_role, read_only_perms, perm_map)
            await _grant_role_permissions(session, qual_dir_role, lead_upload_perms, perm_map)
            await _grant_role_permissions(session, maint_mgr_role, lead_upload_perms, perm_map)
            await _grant_role_permissions(session, jr_acc_role, read_only_perms, perm_map)

            mech_dept = depts_by_tenant["COMP003"]["Mechanical & Product Engineering"]
            qual_dept = depts_by_tenant["COMP003"]["Quality Control & Quality Assurance"]
            maint_dept = depts_by_tenant["COMP003"]["Maintenance & Utilities"]
            fin_dept = depts_by_tenant["COMP003"]["Finance & Accounts"]

            await _assign_employee_dept(
                session, tenant=ast, employee=ast_mgr, department=mech_dept, role=mech_mgr_role
            )
            await _assign_employee_dept(
                session, tenant=ast, employee=ast_cad, department=mech_dept, role=cad_eng_role
            )
            await _assign_employee_dept(
                session, tenant=ast, employee=ast_qdir, department=qual_dept, role=qual_dir_role
            )
            await _assign_employee_dept(
                session, tenant=ast, employee=ast_maint, department=maint_dept, role=maint_mgr_role
            )
            await _assign_employee_dept(
                session, tenant=ast, employee=ast_fin, department=fin_dept, role=jr_acc_role
            )

            await _ensure_cross_dept_grant(
                session,
                tenant=ast,
                source_role=qual_dir_role,
                grant_type="cross_department",
                target_department=mech_dept,
                allowed_doc_types=["drawing", "sop"],
            )
            await _ensure_scoped_assignment(
                session,
                tenant=ast,
                scope_key="project:press-x200",
                role=maint_mgr_role,
            )

        logger.info(
            "Seeded Kova Technologies (COMP001), Navjeevan Healthcare (COMP002), "
            "and Asteron Industrial Systems (COMP003) successfully."
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())