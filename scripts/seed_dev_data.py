import asyncio
import logging
import re
from pathlib import Path
from typing import Any

import openpyxl
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.password import hash_password
from app.config import get_settings
from app.database.models import (
    Department,
    Employee,
    Role,
    RoleCrossDepartmentAccess,
    ScopedAccessAssignment,
    Tenant,
)
from app.database.session import create_engine_and_sessionmaker
from app.logging_config import configure_logging

configure_logging("INFO")
logger = logging.getLogger(__name__)

DEV_DEFAULT_PASSWORD = "Password123!"
WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "Company_Role_Permissions.xlsx"

SHEET_TENANT_MAP: dict[str, tuple[str, str]] = {
    "Kova - IT": ("COMP001", "Kova Technologies Pvt. Ltd."),
    "Navjeevan - Health": ("COMP002", "Navjeevan Healthcare Ltd."),
    "Asteron - Mfg": ("COMP003", "Asteron Industrial Systems Ltd."),
}

EXECUTIVE_LEVELS = {"L0", "L1"}
LEAD_LEVELS = {"L2", "L3", "L4", "L5"}

CATEGORY_DOC_TYPE_RULES: list[tuple[tuple[str, ...], str]] = [
    (("drawing", "diagram", "blueprint", "bom", "tolerance"), "drawing"),
    (("sop", "procedure", "runbook", "protocol", "checklist", "lockout", "work instruction"), "sop"),
    (("manual", "guide", "handbook", "formulary", "maintenance instruction"), "manual"),
    (
        (
            "specification",
            "requirement",
            "criteria",
            "interface",
            "capability",
            "handover",
            "handoff",
            "prototype",
            "architecture",
            "feasibility",
            "constraint",
        ),
        "specification",
    ),
    (
        (
            "report",
            "summary",
            "summaries",
            "metric",
            "audit",
            "evidence",
            "record",
            "invoice",
            "billing",
            "payroll",
            "budget",
            "cost",
            "defect",
            "incident",
            "status",
            "alert",
            "certificate",
            "stock",
            "inventory",
            "material",
            "staffing",
            "feedback",
            "order",
        ),
        "report",
    ),
    (("policy", "policies", "compliance", "contract", "guidance", "standard", "safety"), "policy"),
    (("patient", "clinical", "triage", "specimen", "diagnostic", "coding"), "clinical_record"),
]


def _slug_code(label: str, max_len: int = 32) -> str:
    """Convert a human-readable department or designation into an uppercase identifier."""
    cleaned = re.sub(r"[^A-Z0-9]+", "_", label.upper()).strip("_")
    return cleaned[:max_len]


def _map_category_to_doc_types(category_text: str) -> list[str]:
    """Normalize a spreadsheet category phrase into standard document type tokens."""
    lower = category_text.strip().lower()
    matched: set[str] = set()
    for keywords, doc_type in CATEGORY_DOC_TYPE_RULES:
        if any(kw in lower for kw in keywords):
            matched.add(doc_type)
    if not matched:
        matched.add("other")
    return sorted(matched)


def _parse_cross_grants(raw_value: Any) -> list[tuple[str, list[str]]]:
    """Parse 'Dept A: category; Dept B: category' strings into (dept_name, doc_types) pairs."""
    if raw_value is None:
        return []
    text_val = str(raw_value).strip()
    if not text_val:
        return []
    lower = text_val.lower()
    if lower.startswith("no department-wide grant") or lower == "none by default":
        return []

    parsed: list[tuple[str, list[str]]] = []
    for entry in text_val.split(";"):
        part = entry.strip()
        if ":" not in part:
            continue
        dept_name, category = part.split(":", 1)
        clean_dept = dept_name.strip()
        if clean_dept:
            parsed.append((clean_dept, _map_category_to_doc_types(category)))
    return parsed


def _load_workbook_sheets(path: Path) -> dict[str, list[dict[str, str]]]:
    """Read company role permission rows from Company_Role_Permissions.xlsx."""
    if not path.exists():
        raise FileNotFoundError(
            f"Spreadsheet not found at {path}. Place Company_Role_Permissions.xlsx in the project root."
        )

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheets_data: dict[str, list[dict[str, str]]] = {}
        for sheet_name in SHEET_TENANT_MAP:
            if sheet_name not in wb.sheetnames:
                raise ValueError(f"Expected sheet '{sheet_name}' not found in {path.name}.")
            ws = wb[sheet_name]
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            if header_row is None:
                continue
            headers = [str(h).strip() if h is not None else "" for h in header_row]
            records: list[dict[str, str]] = []
            for row in rows_iter:
                if not row or row[0] is None:
                    continue
                record = {
                    headers[idx]: (str(val).strip() if val is not None else "")
                    for idx, val in enumerate(row)
                    if idx < len(headers) and headers[idx]
                }
                records.append(record)
            sheets_data[sheet_name] = records
        return sheets_data
    finally:
        wb.close()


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


async def _get_system_role(
    session: AsyncSession,
    code: str,
    *,
    role_tier: str,
    can_upload: bool,
    can_download: bool,
) -> Role:
    role = (
        await session.execute(select(Role).where(Role.tenant_id.is_(None), Role.code == code))
    ).scalar_one()
    role.role_tier = role_tier
    role.can_upload = can_upload
    role.can_download = can_download
    return role


async def _get_or_create_tenant(session: AsyncSession, code: str, name: str) -> Tenant:
    tenant = (await session.execute(select(Tenant).where(Tenant.code == code))).scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(code=code, name=name)
        session.add(tenant)
        await session.flush()
    else:
        tenant.name = name
    return tenant


async def _get_or_create_department(
    session: AsyncSession, tenant: Tenant, code: str, name: str
) -> Department:
    dept = (
        await session.execute(
            select(Department).where(Department.tenant_id == tenant.id, Department.code == code)
        )
    ).scalar_one_or_none()
    if dept is None:
        dept = Department(tenant_id=tenant.id, code=code, name=name)
        session.add(dept)
        await session.flush()
    else:
        dept.name = name
    return dept


async def _upsert_role(
    session: AsyncSession,
    *,
    tenant: Tenant,
    department: Department | None,
    scope: str,
    code: str,
    name: str,
    description: str,
    role_tier: str,
    can_upload: bool,
    can_download: bool = True,
) -> Role:
    dept_filter = (
        Role.department_id.is_(None)
        if department is None
        else Role.department_id == department.id
    )
    role = (
        await session.execute(
            select(Role).where(
                Role.tenant_id == tenant.id,
                dept_filter,
                Role.scope == scope,
                Role.code == code,
            )
        )
    ).scalar_one_or_none()
    if role is None:
        role = Role(
            tenant_id=tenant.id,
            department_id=department.id if department else None,
            scope=scope,
            code=code,
            name=name,
            description=description,
            role_tier=role_tier,
            can_upload=can_upload,
            can_download=can_download,
            is_system=False,
        )
        session.add(role)
        await session.flush()
    else:
        role.name = name
        role.description = description
        role.role_tier = role_tier
        role.can_upload = can_upload
        role.can_download = can_download
    return role


async def _upsert_employee(
    session: AsyncSession,
    *,
    tenant: Tenant,
    department: Department | None,
    role: Role,
    employee_code: str,
    full_name: str,
    email: str,
) -> Employee:
    emp = (
        await session.execute(
            select(Employee).where(
                Employee.tenant_id == tenant.id, Employee.employee_code == employee_code
            )
        )
    ).scalar_one_or_none()
    if emp is None:
        emp = Employee(
            tenant_id=tenant.id,
            department_id=department.id if department else None,
            role_id=role.id,
            employee_code=employee_code,
            full_name=full_name,
            email=email,
            password_hash=hash_password(DEV_DEFAULT_PASSWORD),
        )
        session.add(emp)
        await session.flush()
    else:
        emp.department_id = department.id if department else None
        emp.role_id = role.id
    return emp


async def _upsert_cross_dept_grant(
    session: AsyncSession,
    *,
    tenant: Tenant,
    source_role: Role,
    grant_type: str,
    target_department: Department,
    allowed_doc_types: list[str],
    can_download: bool = True,
) -> None:
    grant = (
        await session.execute(
            select(RoleCrossDepartmentAccess).where(
                RoleCrossDepartmentAccess.tenant_id == tenant.id,
                RoleCrossDepartmentAccess.source_role_id == source_role.id,
                RoleCrossDepartmentAccess.grant_type == grant_type,
                RoleCrossDepartmentAccess.target_department_id == target_department.id,
            )
        )
    ).scalar_one_or_none()
    if grant is None:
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
    else:
        grant.allowed_doc_types = allowed_doc_types
        grant.can_download = can_download
        grant.can_search_rag = True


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
    """Seed all 370 designations, tiers, upload rights, and cross-grants from Excel."""
    sheets_data = _load_workbook_sheets(WORKBOOK_PATH)
    settings = get_settings()
    engine, session_factory = create_engine_and_sessionmaker(settings.database_migration_url)

    total_roles_seeded = 0
    total_upload_roles = 0
    total_cross_grants = 0

    try:
        async with session_factory() as session, session.begin():
            await _ensure_runtime_db_role(session)
            await session.execute(delete(Tenant).where(Tenant.code.in_(["ABC", "XYZ"])))

            super_admin_role = await _get_system_role(
                session,
                "super_admin",
                role_tier="super_admin",
                can_upload=False,
                can_download=False,
            )
            content_admin_role = await _get_system_role(
                session,
                "content_admin",
                role_tier="content_admin",
                can_upload=True,
                can_download=True,
            )

            tenants: dict[str, Tenant] = {}
            depts_by_tenant: dict[str, dict[str, Department]] = {}
            roles_by_tenant: dict[str, dict[tuple[str | None, str], Role]] = {}

            for sheet_name, (comp_code, comp_name) in SHEET_TENANT_MAP.items():
                rows = sheets_data[sheet_name]
                tenant = await _get_or_create_tenant(session, comp_code, comp_name)
                tenants[comp_code] = tenant
                depts_by_tenant[comp_code] = {}
                roles_by_tenant[comp_code] = {}

                # First pass: create the 12 operational departments per tenant (L2-L9 rows)
                op_dept_names = sorted(
                    {
                        r["Department / function"]
                        for r in rows
                        if r["Level"] not in EXECUTIVE_LEVELS and r["Department / function"]
                    }
                )
                for dept_name in op_dept_names:
                    dept = await _get_or_create_department(
                        session, tenant, _slug_code(dept_name, 32), dept_name
                    )
                    depts_by_tenant[comp_code][dept_name] = dept

                # Second pass: create all roles with exact Excel levels, upload rights, and grants
                for r in rows:
                    level = r["Level"]
                    dept_label = r["Department / function"]
                    desig_name = r["Designation"]
                    upload_rule = r.get("Upload (pending review)", "Denied")
                    scope_note = r.get("Scope / restrictions", "")

                    is_exec = level in EXECUTIVE_LEVELS
                    scope = "tenant" if is_exec else "department"
                    dept_obj = None if is_exec else depts_by_tenant[comp_code][dept_label]

                    if is_exec:
                        role_tier = "executive"
                    elif level in LEAD_LEVELS:
                        role_tier = "lead"
                    else:
                        role_tier = "staff"

                    can_upload = not is_exec and upload_rule.lower().startswith("allowed")
                    description = f"[{level}] {scope_note}".strip()

                    role = await _upsert_role(
                        session,
                        tenant=tenant,
                        department=dept_obj,
                        scope=scope,
                        code=_slug_code(desig_name, 64),
                        name=desig_name,
                        description=description,
                        role_tier=role_tier,
                        can_upload=can_upload,
                        can_download=True,
                    )
                    key = (None if is_exec else dept_label, desig_name)
                    roles_by_tenant[comp_code][key] = role
                    total_roles_seeded += 1
                    if can_upload:
                        total_upload_roles += 1

                    # Third pass per row: wire cross-department & executive grants
                    grant_type = "executive_scope" if is_exec else "cross_department"
                    grants = _parse_cross_grants(
                        r.get("Cross-department read grants (department: category)", "")
                    )
                    for target_dept_name, doc_types in grants:
                        target_dept = depts_by_tenant[comp_code].get(target_dept_name)
                        if target_dept is None:
                            continue
                        if dept_obj is not None and target_dept.id == dept_obj.id:
                            continue
                        effective_doc_types = [] if is_exec else doc_types
                        await _upsert_cross_dept_grant(
                            session,
                            tenant=tenant,
                            source_role=role,
                            grant_type=grant_type,
                            target_department=target_dept,
                            allowed_doc_types=effective_doc_types,
                            can_download=True,
                        )
                        total_cross_grants += 1

            # --- COMP001: Kova Technologies Pvt. Ltd. ---
            kova = tenants["COMP001"]
            await _upsert_employee(
                session,
                tenant=kova,
                department=None,
                role=super_admin_role,
                employee_code="KOVA_ADMIN",
                full_name="Anita Desai",
                email="anita@kova.example",
            )
            await _upsert_employee(
                session,
                tenant=kova,
                department=None,
                role=content_admin_role,
                employee_code="KOVA_CADMIN",
                full_name="Vikram Shah",
                email="vikram@kova.example",
            )
            await _upsert_employee(
                session,
                tenant=kova,
                department=None,
                role=roles_by_tenant["COMP001"][(None, "Chief Technology Officer (CTO)")],
                employee_code="KOVA_CTO",
                full_name="Arjun Mehta",
                email="arjun@kova.example",
            )
            await _upsert_employee(
                session,
                tenant=kova,
                department=depts_by_tenant["COMP001"]["Engineering & Software Development"],
                role=roles_by_tenant["COMP001"][
                    ("Engineering & Software Development", "Technical Lead")
                ],
                employee_code="KOVA_LEAD",
                full_name="Rahul Sharma",
                email="rahul@kova.example",
            )
            await _upsert_employee(
                session,
                tenant=kova,
                department=depts_by_tenant["COMP001"]["Engineering & Software Development"],
                role=roles_by_tenant["COMP001"][
                    ("Engineering & Software Development", "Software Engineer")
                ],
                employee_code="KOVA_DEV",
                full_name="Priya Nair",
                email="priya@kova.example",
            )

            # --- COMP002: Navjeevan Healthcare Ltd. ---
            nav = tenants["COMP002"]
            await _upsert_employee(
                session,
                tenant=nav,
                department=None,
                role=super_admin_role,
                employee_code="NAV_ADMIN",
                full_name="Dr. Suresh Rao",
                email="suresh@navjeevan.example",
            )
            await _upsert_employee(
                session,
                tenant=nav,
                department=None,
                role=content_admin_role,
                employee_code="NAV_CADMIN",
                full_name="Kavita Joshi",
                email="kavita@navjeevan.example",
            )
            nav_doc = await _upsert_employee(
                session,
                tenant=nav,
                department=depts_by_tenant["COMP002"]["Medical Services / Clinical Operations"],
                role=roles_by_tenant["COMP002"][
                    ("Medical Services / Clinical Operations", "Senior Consultant")
                ],
                employee_code="NAV_DOC",
                full_name="Dr. Meera Iyer",
                email="meera@navjeevan.example",
            )
            await _upsert_employee(
                session,
                tenant=nav,
                department=depts_by_tenant["COMP002"]["Nursing Services"],
                role=roles_by_tenant["COMP002"][("Nursing Services", "Staff Nurse")],
                employee_code="NAV_NURSE",
                full_name="Sunita Verma",
                email="sunita@navjeevan.example",
            )
            await _ensure_scoped_assignment(
                session,
                tenant=nav,
                scope_key="patient:case-881",
                employee=nav_doc,
            )

            # --- COMP003: Asteron Industrial Systems Ltd. ---
            ast = tenants["COMP003"]
            mech_dept = depts_by_tenant["COMP003"]["Mechanical & Product Engineering"]
            qual_dept = depts_by_tenant["COMP003"]["Quality Control & Quality Assurance"]
            maint_dept = depts_by_tenant["COMP003"]["Maintenance & Utilities"]
            fin_dept = depts_by_tenant["COMP003"]["Finance & Accounts"]

            qual_dir_role = roles_by_tenant["COMP003"][
                ("Quality Control & Quality Assurance", "Quality Director")
            ]
            maint_mgr_role = roles_by_tenant["COMP003"][
                ("Maintenance & Utilities", "Maintenance Manager")
            ]

            await _upsert_employee(
                session,
                tenant=ast,
                department=None,
                role=super_admin_role,
                employee_code="AST_ADMIN",
                full_name="Rajeshwari Menon",
                email="admin@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=None,
                role=content_admin_role,
                employee_code="AST_CADMIN",
                full_name="Deepak Kulkarni",
                email="deepak@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=mech_dept,
                role=roles_by_tenant["COMP003"][
                    ("Mechanical & Product Engineering", "Mechanical Design Manager")
                ],
                employee_code="AST_MGR",
                full_name="Rohan Deshmukh",
                email="rohan@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=mech_dept,
                role=roles_by_tenant["COMP003"][
                    ("Mechanical & Product Engineering", "CAD Engineer")
                ],
                employee_code="AST_CAD",
                full_name="Sneha Patil",
                email="sneha@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=qual_dept,
                role=qual_dir_role,
                employee_code="AST_QDIR",
                full_name="Rajesh Khanna",
                email="rajesh@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=maint_dept,
                role=maint_mgr_role,
                employee_code="AST_MAINT",
                full_name="Karan Singh",
                email="karan@asteron.example",
            )
            await _upsert_employee(
                session,
                tenant=ast,
                department=fin_dept,
                role=roles_by_tenant["COMP003"][("Finance & Accounts", "Junior Accountant")],
                employee_code="AST_FIN",
                full_name="Neha Gupta",
                email="neha@asteron.example",
            )

            await _upsert_cross_dept_grant(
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
            "Seeded 3 tenants, 36 departments, %d Excel designations (%d upload-enabled), "
            "and %d cross-department grants.",
            total_roles_seeded,
            total_upload_roles,
            total_cross_grants,
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())