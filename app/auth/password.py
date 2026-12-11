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