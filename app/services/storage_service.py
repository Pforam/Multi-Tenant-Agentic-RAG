import asyncio
import hashlib
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, UploadFile, status

from app.config import get_settings

ALLOWED_EXTENSION_MIMES: dict[str, set[str]] = {
    ".pdf": {"application/pdf"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
    ".xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/octet-stream",
    },
    ".csv": {"text/csv", "text/plain", "application/csv", "application/vnd.ms-excel"},
    ".txt": {"text/plain"},
    ".md": {"text/markdown", "text/plain", "text/x-markdown"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".webp": {"image/webp"},
}

CANONICAL_MIME_BY_EXTENSION: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

INLINE_PREVIEW_MIMES: set[str] = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "text/plain",
    "text/markdown",
    "text/csv",
}

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class StoredFileMetadata:
    """Result of validating and persisting an uploaded binary to local storage."""

    storage_rel_path: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    sha256_checksum: str


def sanitize_filename(raw_filename: str | None) -> str:
    """Strip directory components and unsafe characters while preserving extension."""
    base = Path(raw_filename or "document.bin").name.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "document.bin"
    return cleaned[:180]


def _validate_file_signature(ext: str, content: bytes) -> None:
    """Verify file header bytes match the declared extension to block disguised binaries."""
    if ext == ".pdf" and not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File content does not match a valid PDF header.",
        )
    if ext == ".png" and not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File content does not match a valid PNG header.",
        )
    if ext in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File content does not match a valid JPEG header.",
        )
    if ext in {".docx", ".xlsx"} and not content.startswith(b"PK\x03\x04"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File content does not match a valid {ext.upper()} archive.",
        )
    if ext in {".txt", ".md", ".csv"}:
        if b"\x00" in content[:4096]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Binary content is not allowed in plain-text or CSV files.",
            )
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Text-based files must be valid UTF-8.",
            ) from exc


def validate_upload_payload(
    *,
    filename: str | None,
    declared_content_type: str | None,
    content: bytes,
    max_size_mb: int,
) -> tuple[str, str]:
    """Validate extension, size, MIME type, and header signature; return (safe_name, mime)."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()
    allowed_mimes = ALLOWED_EXTENSION_MIMES.get(ext)
    if allowed_mimes is None:
        supported = ", ".join(sorted(ALLOWED_EXTENSION_MIMES))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file extension '{ext or 'none'}'. Allowed: {supported}.",
        )

    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty (0 bytes).",
        )

    max_bytes = max_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum allowed size of {max_size_mb} MB.",
        )

    raw_mime = (declared_content_type or "").split(";", 1)[0].strip().lower()
    if raw_mime and raw_mime not in allowed_mimes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"MIME type '{raw_mime}' is not permitted for '{ext}' files.",
        )

    _validate_file_signature(ext, content)
    return safe_name, CANONICAL_MIME_BY_EXTENSION[ext]


def _write_bytes_sync(target_path: Path, content: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(content)


def _unlink_if_exists_sync(target_path: Path) -> None:
    if target_path.exists():
        target_path.unlink()


def resolve_storage_path(storage_rel_path: str, storage_root: Path | None = None) -> Path:
    """Resolve a stored relative path inside STORAGE_ROOT while blocking directory traversal."""
    root = (storage_root or get_settings().storage_root).resolve()
    candidate = (root / Path(storage_rel_path)).resolve()
    if not candidate.is_relative_to(root):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid storage path reference.",
        )
    return candidate


async def save_tenant_file(
    *,
    upload: UploadFile,
    tenant_code: str,
    department_code: str,
    document_id: uuid.UUID,
    revision_number: int = 1,
    storage_root: Path | None = None,
) -> StoredFileMetadata:
    """Validate an uploaded file and write it into tenant-isolated local object storage."""
    settings = get_settings()
    content = await upload.read()
    safe_name, canonical_mime = validate_upload_payload(
        filename=upload.filename,
        declared_content_type=upload.content_type,
        content=content,
        max_size_mb=settings.max_upload_size_mb,
    )

    sha256_hex = hashlib.sha256(content).hexdigest()
    safe_tenant = sanitize_filename(tenant_code)
    safe_dept = sanitize_filename(department_code)
    stored_filename = f"v{revision_number}_{sha256_hex[:12]}_{safe_name}"
    rel_path = f"{safe_tenant}/{safe_dept}/{document_id}/{stored_filename}"

    abs_path = resolve_storage_path(rel_path, storage_root=storage_root)
    await asyncio.to_thread(_write_bytes_sync, abs_path, content)

    return StoredFileMetadata(
        storage_rel_path=rel_path,
        original_filename=safe_name,
        mime_type=canonical_mime,
        file_size_bytes=len(content),
        sha256_checksum=sha256_hex,
    )


async def delete_stored_file(storage_rel_path: str, storage_root: Path | None = None) -> None:
    """Remove a physical file from storage (used for rollback on failed DB commits)."""
    abs_path = resolve_storage_path(storage_rel_path, storage_root=storage_root)
    await asyncio.to_thread(_unlink_if_exists_sync, abs_path)