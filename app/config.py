from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Centralized application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Industrial Agentic RAG Platform"
    app_env: Literal["development", "staging", "production"] = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    log_level: str = "INFO"

    # PostgreSQL owner credentials (used only by Alembic migrations)
    postgres_db: str = "agentic_rag"
    postgres_user: str = "rag_user"
    postgres_password: str = "rag_dev_password"
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432

    # PostgreSQL runtime application role (non-superuser, subject to RLS)
    app_db_user: str = "rag_app_user"
    app_db_password: str = "rag_app_dev_password"

    # pgvector embedding dimension size
    embedding_dimensions: int = 1536

    # Redis
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0

    # JWT & NiceGUI Session Authentication
    jwt_secret_key: str = Field(
        default="dev-insecure-jwt-secret-key-change-before-production-32b",
        min_length=32,
    )
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 480
    nicegui_storage_secret: str = Field(
        default="dev-insecure-nicegui-storage-secret-32b",
        min_length=16,
    )

    # Local Filesystem Object Storage
    storage_root: Path = Field(default=Path("./data/storage"))
    max_upload_size_mb: int = 50

    # Tenant BYOK Encryption
    master_encryption_key: str = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        """Async SQLAlchemy URL for runtime application traffic (RLS enforced)."""
        return (
            f"postgresql+asyncpg://{self.app_db_user}:{self.app_db_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_migration_url(self) -> str:
        """Async SQLAlchemy URL for Alembic schema migrations (table owner)."""
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def redis_url(self) -> str:
        """Redis connection URL."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()