import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
)

# Pre-computed dummy hash so failed user lookups still spend Argon2id CPU time.
_DUMMY_HASH = _HASHER.hash("dummy-timing-protection-password")

# Excludes ambiguous characters (0, O, 1, I) for clean human transcription.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _HASHER.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    try:
        return _HASHER.verify(password_hash, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(plain_password: str) -> None:
    """Run a dummy Argon2id check to prevent username/employee enumeration via timing."""
    verify_password(plain_password, _DUMMY_HASH)


def _normalize_one_time_code(raw_code: str) -> str:
    """Strip dashes and spaces and uppercase so 'k7x9-m2p4' and 'K7X9M2P4' match."""
    return raw_code.strip().upper().replace("-", "").replace(" ", "")


def generate_one_time_code() -> str:
    """Generate a cryptographically random 8-character code formatted as XXXX-XXXX."""
    chars = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def hash_one_time_code(plain_code: str) -> str:
    """Hash a normalized one-time activation or reset code using Argon2id."""
    return _HASHER.hash(_normalize_one_time_code(plain_code))


def verify_one_time_code(plain_code: str, code_hash: str) -> bool:
    """Verify a user-supplied activation or reset code against its Argon2id hash."""
    normalized = _normalize_one_time_code(plain_code)
    if not normalized:
        return False
    return verify_password(normalized, code_hash)