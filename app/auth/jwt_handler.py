import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from jwt import InvalidTokenError

from app.config import get_settings


class AuthenticationError(Exception):
    """Raised when a JWT is missing, expired, malformed, or tampered with."""


@dataclass(frozen=True)
class TokenClaims:
    """Validated claims extracted from a signed JWT."""

    jti: str
    tenant_id: uuid.UUID
    employee_id: uuid.UUID
    role_type: str
    issued_at: datetime
    expires_at: datetime


def create_access_token(
    *,
    tenant_id: uuid.UUID,
    employee_id: uuid.UUID,
    role_type: str,
    jti: str | None = None,
) -> tuple[str, str, int]:
    """Create a signed JWT and return (encoded_token, jti, expires_in_seconds)."""
    settings = get_settings()
    now = datetime.now(UTC)
    expires_delta = timedelta(minutes=settings.jwt_access_token_expire_minutes)
    expires_at = now + expires_delta
    token_id = jti or str(uuid.uuid4())

    payload = {
        "jti": token_id,
        "sub": str(employee_id),
        "tenant_id": str(tenant_id),
        "role_type": role_type,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    encoded = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return encoded, token_id, int(expires_delta.total_seconds())


def decode_access_token(token: str) -> TokenClaims:
    """Decode and verify a JWT signature and expiration."""
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["jti", "sub", "tenant_id", "role_type", "iat", "exp"]},
        )
        return TokenClaims(
            jti=str(payload["jti"]),
            tenant_id=uuid.UUID(str(payload["tenant_id"])),
            employee_id=uuid.UUID(str(payload["sub"])),
            role_type=str(payload["role_type"]),
            issued_at=datetime.fromtimestamp(int(payload["iat"]), tz=UTC),
            expires_at=datetime.fromtimestamp(int(payload["exp"]), tz=UTC),
        )
    except (InvalidTokenError, ValueError, KeyError) as exc:
        raise AuthenticationError("Invalid or expired authentication token.") from exc