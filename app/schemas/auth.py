import uuid
from typing import Literal

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    """Single-step login payload using Tenant Code, Employee ID, and password."""

    tenant_code: str = Field(min_length=2, max_length=32)
    employee_code: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=128)


class SwitchDepartmentRequest(BaseModel):
    """Request to change the server-validated active department."""

    department_id: uuid.UUID


class DepartmentMembershipInfo(BaseModel):
    """Authorized department membership and its department-specific role."""

    department_id: uuid.UUID
    department_code: str
    department_name: str
    role_id: uuid.UUID
    role_code: str
    role_name: str
    is_primary: bool
    permissions: list[str]


class CrossDepartmentGrantInfo(BaseModel):
    """Standing EXECUTIVE_SCOPE_READ or CROSS_DEPARTMENT_READ grant on a role."""

    grant_type: Literal["executive_scope", "cross_department"]
    target_department_id: uuid.UUID
    target_department_code: str
    target_department_name: str
    allowed_doc_types: list[str]
    can_download: bool
    can_search_rag: bool


class AuthSessionResponse(BaseModel):
    """Current authenticated user context and effective permissions."""

    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    employee_id: uuid.UUID
    employee_code: str
    full_name: str
    role_type: Literal["super_admin", "content_admin", "employee"]
    active_department_id: uuid.UUID | None
    departments: list[DepartmentMembershipInfo]
    cross_department_grants: list[CrossDepartmentGrantInfo]
    authorized_scope_keys: list[str]
    effective_permissions: list[str]
    workspace_route: str


class TokenResponse(BaseModel):
    """JWT access token paired with initial server-validated session state."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in_seconds: int
    session: AuthSessionResponse