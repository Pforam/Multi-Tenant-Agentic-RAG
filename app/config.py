from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Multi-Tenant Agentic RAG Platform"
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    nicegui_storage_secret: str = Field(min_length=16)

    database_url: str
    database_migration_url: str
    redis_url: str
    qdrant_url: str
    storage_root: Path = Path("./storage_data")

    @field_validator("storage_root", mode="after")
    @classmethod
    def resolve_and_create_storage_root(cls, value: Path) -> Path:
        """Resolve STORAGE_ROOT to an absolute path and ensure it exists."""
        resolved = value.resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()