import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, status
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.session_store import AuthSessionData
from app.config import get_settings
from app.database.models import AuditLog, Tenant
from app.schemas.agent import TenantApiKeyStatusResponse

MIN_MASTER_KEY_LEN = 16
MIN_API_KEY_LEN = 16
GENESIS_AUDIT_HASH = "0" * 64


def _build_fernet(master_key: str | None = None) -> Fernet:
    """Derive a valid 32-byte Fernet cipher from MASTER_ENCRYPTION_KEY."""
    raw_key = master_key if master_key is not None else get_settings().master_encryption_key
    cleaned = raw_key.strip()
    if len(cleaned) < MIN_MASTER_KEY_LEN:
        raise ValueError(
            "MASTER_ENCRYPTION_KEY must be set to at least 16 characters to encrypt or decrypt "
            "tenant BYOK API keys."
        )
    digest = hashlib.sha256(cleaned.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_api_key(plaintext_key: str, *, master_key: str | None = None) -> str:
    """Encrypt a tenant API key using authenticated Fernet encryption."""
    cleaned = plaintext_key.strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    cipher = _build_fernet(master_key)
    return cipher.encrypt(cleaned.encode("utf-8")).decode("ascii")


def decrypt_api_key(encrypted_key: str, *, master_key: str | None = None) -> str:
    """Decrypt a stored Fernet-encrypted tenant API key."""
    cleaned = encrypted_key.strip()
    if not cleaned:
        raise ValueError("Encrypted API key cannot be empty.")
    cipher = _build_fernet(master_key)
    try:
        return cipher.decrypt(cleaned.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise ValueError(
            "Failed to decrypt tenant API key (wrong master key or corrupted)."
        ) from exc


def mask_api_key(plaintext_key: str) -> str:
    """Return a non-sensitive preview of an API key for logs or admin screens."""
    cleaned = plaintext_key.strip()
    if len(cleaned) <= 8:
        return "****"
    return f"{cleaned[:6]}...{cleaned[-4:]}"


def resolve_claude_api_key(
    encrypted_tenant_key: str | None = None,
    *,
    allow_env_fallback: bool = True,
) -> str:
    """Return the tenant BYOK Claude key, optional dev .env fallback, or raise HTTP 503."""
    if encrypted_tenant_key and encrypted_tenant_key.strip():
        try:
            return decrypt_api_key(encrypted_tenant_key)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Tenant Claude API key could not be decrypted. Ask your admin to reset it.",
            ) from exc

    if allow_env_fallback:
        env_key = get_settings().anthropic_api_key.strip()
        if env_key:
            return env_key

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "Claude API key is not configured yet. Set a tenant BYOK key or add "
            "ANTHROPIC_API_KEY to your .env file."
        ),
    )


async def _append_byok_audit_log(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    action: str,
    details: dict[str, Any],
) -> None:
    """Record a hash-chained audit entry without ever storing plaintext or encrypted keys."""
    prev_hash = (
        await db.execute(
            text("SELECT system_schema.get_latest_audit_hash(:tenant_id)"),
            {"tenant_id": session.tenant_id},
        )
    ).scalar_one_or_none() or GENESIS_AUDIT_HASH

    canonical = json.dumps(
        {
            "prev_hash": prev_hash,
            "tenant_id": str(session.tenant_id),
            "actor_employee_id": str(session.employee_id),
            "actor_role": session.role_type,
            "action": action,
            "resource_type": "tenant",
            "resource_id": str(session.tenant_id),
            "details": details,
        },
        sort_keys=True,
        default=str,
    )
    entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    await db.execute(
        insert(AuditLog).values(
            tenant_id=session.tenant_id,
            actor_employee_id=session.employee_id,
            actor_role=session.role_type,
            action=action,
            resource_type="tenant",
            resource_id=str(session.tenant_id),
            details=details,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
    )


def _to_status_response(tenant: Tenant) -> TenantApiKeyStatusResponse:
    settings = get_settings()
    configured = bool(tenant.anthropic_api_key_encrypted)
    env_fallback = (not configured) and bool(settings.anthropic_api_key.strip())
    return TenantApiKeyStatusResponse(
        configured=configured,
        key_hint=tenant.anthropic_api_key_hint if configured else None,
        updated_at=tenant.anthropic_api_key_updated_at if configured else None,
        using_env_fallback=env_fallback,
        sonnet_model=settings.anthropic_sonnet_model,
        haiku_model=settings.anthropic_haiku_model,
    )


async def get_tenant_encrypted_key(db: AsyncSession, tenant_id: uuid.UUID) -> str | None:
    """Fetch the caller tenant's encrypted BYOK Claude key under PostgreSQL RLS."""
    return (
        await db.execute(
            select(Tenant.anthropic_api_key_encrypted).where(Tenant.id == tenant_id)
        )
    ).scalar_one_or_none()


async def get_tenant_api_key_status(
    db: AsyncSession,
    session: AuthSessionData,
) -> TenantApiKeyStatusResponse:
    """Return masked BYOK configuration status for the authenticated Super Admin's tenant."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == session.tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")
    return _to_status_response(tenant)


async def set_tenant_api_key(
    db: AsyncSession,
    session: AuthSessionData,
    raw_api_key: str,
) -> TenantApiKeyStatusResponse:
    """Validate, encrypt, store, and audit a tenant's BYOK Claude API key."""
    cleaned = raw_api_key.strip()
    if len(cleaned) < MIN_API_KEY_LEN or any(ch.isspace() for ch in cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API key must be at least 16 characters with no spaces.",
        )

    try:
        encrypted = encrypt_api_key(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == session.tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    hint = mask_api_key(cleaned)
    tenant.anthropic_api_key_encrypted = encrypted
    tenant.anthropic_api_key_hint = hint
    tenant.anthropic_api_key_updated_at = datetime.now(UTC)

    await _append_byok_audit_log(
        db,
        session,
        action="tenant.byok_key_updated",
        details={"key_hint": hint},
    )
    await db.flush()
    await db.refresh(tenant)
    return _to_status_response(tenant)


async def clear_tenant_api_key(
    db: AsyncSession,
    session: AuthSessionData,
) -> TenantApiKeyStatusResponse:
    """Remove a tenant's stored BYOK Claude API key and record an audit event."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == session.tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")

    previous_hint = tenant.anthropic_api_key_hint
    tenant.anthropic_api_key_encrypted = None
    tenant.anthropic_api_key_hint = None
    tenant.anthropic_api_key_updated_at = None

    await _append_byok_audit_log(
        db,
        session,
        action="tenant.byok_key_cleared",
        details={"previous_key_hint": previous_hint},
    )
    await db.flush()
    await db.refresh(tenant)
    return _to_status_response(tenant)