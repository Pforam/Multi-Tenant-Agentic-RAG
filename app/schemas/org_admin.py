import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

AllowedDocType = Literal[
    "sop",
    "drawing",
    "manual",
    "specification",
    "report",
    "clinical_record",
    "policy",
    "other",
]
CustomRoleTier = Literal["executive", "lead", "staff"]


class DepartmentCreateRequest(BaseModel):
    """Payload for creating a new department within the Super Admin's tenant."""

    code: str = Field(min_length=2, max_length=32, pattern=r"^[A-Z0-9_]+$")
    name: str = Field(min_length=2, max_length=150)


class DepartmentUpdateRequest(BaseModel):
    """Payload for renaming or activating/deactivating a department."""

    name: str | None = Field(default=None, min_length=2, max_length=150)
    is_active: bool | None = None


class DepartmentResponse(BaseModel):
    """Serialized department record."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    code: str
    name: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class RoleCreateRequest(BaseModel):
    """Payload for creating a custom tenant-wide executive or department role."""

    scope: Literal["tenant", "department"]
    department_id: uuid.UUID | None = None
    code: str = Field(min_length=2, max_length=64, pattern=r"^[A-Z0-9_]+$")
    name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    role_tier: str = Field(default="staff", min_length=3, max_length=32)
    can_upload: bool = False
    can_download: bool = True


class RoleUpdateRequest(BaseModel):
    """Updates title, tier, or upload/download capability flags on a custom role."""

    name: str | None = Field(default=None, min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    role_tier: str | None = Field(default=None, min_length=3, max_length=32)
    can_upload: bool | None = None
    can_download: bool | None = None


class RoleResponse(BaseModel):
    """Serialized role with its condition-based tier and capability flags."""

    id: uuid.UUID
    tenant_id: uuid.UUID | None
    department_id: uuid.UUID | None
    scope: str
    code: str
    name: str
    description: str | None
    role_tier: str
    can_upload: bool
    can_download: bool
    is_system: bool


class CrossDepartmentGrantRequest(BaseModel):
    """Binds a standing executive or cross-department read rule to a role."""

    source_role_id: uuid.UUID
    grant_type: Literal["executive_scope", "cross_department"]
    target_department_id: uuid.UUID
    allowed_doc_types: list[AllowedDocType] = Field(default_factory=list)
    can_download: bool = True
    can_search_rag: bool = True


class CrossDepartmentGrantResponse(BaseModel):
    """Serialized standing role cross-department access rule."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    source_role_id: uuid.UUID
    grant_type: str
    target_department_id: uuid.UUID
    allowed_doc_types: list[str]
    can_download: bool
    can_search_rag: bool
    created_at: datetime


class ScopedGrantCreateRequest(BaseModel):
    """Binds a CASE_OR_PROJECT_READ grant (scope_key) to a role."""

    role_id: uuid.UUID
    scope_key: str = Field(min_length=3, max_length=120, pattern=r"^[a-z0-9:_-]+$")
    target_department_id: uuid.UUID | None = None
    can_download: bool = True
    can_search_rag: bool = True


class ScopedGrantResponse(BaseModel):
    """Serialized role-bound scoped access assignment."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    role_id: uuid.UUID | None
    employee_id: uuid.UUID | None
    scope_key: str
    target_department_id: uuid.UUID | None
    can_download: bool
    can_search_rag: bool
    created_at: datetime


class EmployeeCreateRequest(BaseModel):
    """Payload for onboarding an employee without setting their password."""

    employee_code: str = Field(min_length=2, max_length=64, pattern=r"^[A-Z0-9_-]+$")
    full_name: str = Field(min_length=2, max_length=200)
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    role_id: uuid.UUID
    department_id: uuid.UUID | None = None
    access_expires_at: datetime | None = None
    activation_ttl_hours: int = Field(default=48, ge=1, le=168)


class EmployeeUpdateRequest(BaseModel):
    """Updates an employee's active status, role, home department, or access expiry."""

    full_name: str | None = Field(default=None, min_length=2, max_length=200)
    email: str | None = None
    is_active: bool | None = None
    role_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    clear_department: bool = False
    access_expires_at: datetime | None = None
    clear_access_expiry: bool = False


class EmployeeResponse(BaseModel):
    """Serialized single-row employee roster record."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    employee_code: str
    full_name: str
    email: str
    is_active: bool
    is_activated: bool
    access_expires_at: datetime | None
    department_id: uuid.UUID | None
    department_code: str | None
    department_name: str | None
    role_id: uuid.UUID
    role_code: str
    role_name: str
    role_tier: str
    created_at: datetime


class EmployeeOnboardingResponse(EmployeeResponse):
    """Returned once upon onboarding or reset-code issuance with the single-use code."""

    activation_code: str
    activation_expires_at: datetime


class ResetCodeRequest(BaseModel):
    """Optional TTL override when issuing a one-time password reset code."""

    activation_ttl_hours: int = Field(default=24, ge=1, le=168)


class TenantQuotaUpdateRequest(BaseModel):
    """Updates tenant-wide daily and monthly AI token limits."""

    daily_token_limit: int = Field(ge=1_000, le=500_000_000)
    monthly_token_limit: int = Field(ge=10_000, le=10_000_000_000)


class TenantQuotaResponse(BaseModel):
    """Serialized tenant-level daily and monthly AI token limits."""

    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    daily_token_limit: int
    monthly_token_limit: int
    updated_at: datetime


class AuditLogResponse(BaseModel):
    """Serialized tamper-evident organization governance audit log entry."""

    id: uuid.UUID
    tenant_id: uuid.UUID | None
    actor_employee_id: uuid.UUID | None
    actor_role: str | None
    action: str
    resource_type: str
    resource_id: str | None
    details: dict[str, Any]
    prev_hash: str
    entry_hash: str
    created_at: datetime