import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator

RoleType = Literal["super_admin", "content_admin", "employee"]
RoleTier = Literal["super_admin", "content_admin", "executive", "lead", "staff"]


class LoginRequest(BaseModel):
    """Single-step login payload; omit tenant_code for the Platform Operator."""

    tenant_code: str | None = Field(default=None, min_length=2, max_length=32)
    employee_code: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("tenant_code", mode="before")
    @classmethod
    def normalize_tenant_code(cls, value: object) -> object:
        """Treat blank tenant codes as omitted so platform login works cleanly in Swagger UI."""
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class ActivatePasswordRequest(BaseModel):
    """Self-service first-time activation or password reset using a one-time admin code."""

    tenant_code: str = Field(min_length=2, max_length=32)
    employee_code: str = Field(min_length=2, max_length=64)
    activation_code: str = Field(min_length=6, max_length=32)
    new_password: str = Field(min_length=8, max_length=128)


class SwitchDepartmentRequest(BaseModel):
    """Request to change the server-validated active department."""

    department_id: uuid.UUID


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
    """Current authenticated user context and condition-derived permissions."""

    tenant_id: uuid.UUID
    tenant_code: str
    tenant_name: str
    employee_id: uuid.UUID
    employee_code: str
    full_name: str
    role_type: RoleType
    role_tier: RoleTier
    role_id: uuid.UUID
    role_code: str
    role_name: str
    department_id: uuid.UUID | None
    department_code: str | None
    department_name: str | None
    active_department_id: uuid.UUID | None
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