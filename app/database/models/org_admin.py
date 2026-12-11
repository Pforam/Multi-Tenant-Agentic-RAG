import uuid
from datetime import datetime
from typing import ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ORG_SCHEMA = "org_admin_schema"


class Tenant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Represents an isolated client organization."""

    __tablename__ = "tenants"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Department(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Department within a single tenant."""

    __tablename__ = "departments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_departments_tenant_code"),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Employee(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Single employee account within a tenant."""

    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("tenant_id", "employee_code", name="uq_employees_tenant_emp_code"),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    employee_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Role(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Tenant-wide or department-specific designation."""

    __tablename__ = "roles"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.departments.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    scope: Mapped[str] = mapped_column(String(24), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class Permission(UUIDPrimaryKeyMixin, Base):
    """Catalogue of atomic action-level permissions."""

    __tablename__ = "permissions"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)


class RolePermission(Base):
    """Maps a role to its explicit allowed action permissions."""

    __tablename__ = "role_permissions"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    permission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.permissions.id", ondelete="CASCADE"),
        primary_key=True,
    )


class RoleCrossDepartmentAccess(UUIDPrimaryKeyMixin, Base):
    """Standing EXECUTIVE_SCOPE_READ or CROSS_DEPARTMENT_READ rule bound to a role."""

    __tablename__ = "role_cross_department_access"
    __table_args__ = (
        UniqueConstraint(
            "source_role_id",
            "grant_type",
            "target_department_id",
            name="uq_role_cross_dept_grant",
        ),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.roles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    grant_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_department_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.departments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    allowed_doc_types: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), nullable=False, default=list
    )
    can_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_search_rag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class ScopedAccessAssignment(UUIDPrimaryKeyMixin, Base):
    """CASE_OR_PROJECT_READ grant tied to a specific project, patient, matter, audit, or plant."""

    __tablename__ = "scoped_access_assignments"
    __table_args__ = (
        CheckConstraint(
            "(employee_id IS NOT NULL OR role_id IS NOT NULL)",
            name="ck_scoped_access_subject",
        ),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    scope_key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    employee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.employees.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.roles.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    target_department_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.departments.id", ondelete="CASCADE"),
        nullable=True,
    )
    can_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_search_rag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class TenantRoleAssignment(UUIDPrimaryKeyMixin, Base):
    """Assigns a tenant-wide role (super_admin, content_admin, or CXO) to an employee."""

    __tablename__ = "tenant_role_assignments"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "employee_id",
            "role_id",
            name="uq_tenant_role_assignments_emp_role",
        ),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.employees.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.roles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class EmployeeDepartment(UUIDPrimaryKeyMixin, Base):
    """Links an employee to a department with a department-specific role."""

    __tablename__ = "employee_departments"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "employee_id",
            "department_id",
            name="uq_employee_departments_emp_dept",
        ),
        {"schema": ORG_SCHEMA},
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.employees.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.departments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.roles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class TenantApiKey(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Stores a tenant's encrypted Anthropic API key (Super Admin managed)."""

    __tablename__ = "tenant_api_keys"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    encrypted_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    key_hint: Mapped[str] = mapped_column(String(24), nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.employees.id", ondelete="SET NULL"),
        nullable=True,
    )


class DepartmentQuota(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Token consumption limits configured per department by the Super Admin."""

    __tablename__ = "department_quotas"
    __table_args__: ClassVar[dict[str, str]] = {"schema": ORG_SCHEMA}

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.departments.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    daily_token_limit: Mapped[int] = mapped_column(BigInteger, nullable=False, default=500_000)
    monthly_token_limit: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=10_000_000
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(f"{ORG_SCHEMA}.employees.id", ondelete="SET NULL"),
        nullable=True,
    )