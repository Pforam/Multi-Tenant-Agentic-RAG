import hashlib
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.session_store import AuthSessionData

logger = logging.getLogger(__name__)

MAX_MEMORY_CHARS = 600
MAX_ACTIVE_MEMORIES_PER_USER = 25


@dataclass(frozen=True, slots=True)
class EmployeeMemoryItem:
    """Single distilled memory entry owned by one employee inside one tenant."""

    id: uuid.UUID
    memory_key: str
    content: str
    source_document_ids: list[uuid.UUID]
    source_feedback_id: uuid.UUID | None


def _build_memory_key(content: str, source_feedback_id: uuid.UUID | None) -> str:
    """Derive a deterministic deduplication key for distilled notes."""
    digest = hashlib.sha256(content.strip().lower().encode("utf-8")).hexdigest()[:16]
    if source_feedback_id is not None:
        return f"fb:{source_feedback_id}:{digest}"
    return f"note:{digest}"


async def _apply_memory_rls_context(db: AsyncSession, session: AuthSessionData) -> None:
    """Bind tenant and employee GUCs for the current transaction when supported."""
    await db.execute(
        text("SELECT set_config('app.current_tenant_id', :tid, true)"),
        {"tid": str(session.tenant_id)},
    )
    await db.execute(
        text("SELECT set_config('app.current_employee_id', :eid, true)"),
        {"eid": str(session.employee_id)},
    )


async def list_authorized_memories(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    limit: int = 8,
) -> list[EmployeeMemoryItem]:
    """Load non-expired memories for the caller, filtering out revoked/missing source docs."""
    if session.role_type == "super_admin":
        return []

    await _apply_memory_rls_context(db, session)

    rows = (
        (
            await db.execute(
                text(
                    """
                    SELECT
                        m.id,
                        m.memory_key,
                        m.content,
                        m.source_document_ids,
                        m.source_feedback_id
                    FROM system_schema.employee_memories AS m
                    WHERE m.tenant_id = :tenant_id
                      AND m.employee_id = :employee_id
                      AND (m.expires_at IS NULL OR m.expires_at > now())
                    ORDER BY m.updated_at DESC
                    LIMIT :lim
                    """
                ),
                {
                    "tenant_id": session.tenant_id,
                    "employee_id": session.employee_id,
                    "lim": max(1, min(limit, MAX_ACTIVE_MEMORIES_PER_USER)),
                },
            )
        )
        .mappings()
        .all()
    )

    if not rows:
        return []

    referenced_ids: list[uuid.UUID] = []
    for row in rows:
        for doc_id in row["source_document_ids"] or []:
            uid = uuid.UUID(str(doc_id))
            if uid not in referenced_ids:
                referenced_ids.append(uid)

    allowed_doc_ids: set[uuid.UUID] = set()
    if referenced_ids:
        try:
            async with db.begin_nested():
                doc_rows = (
                    (
                        await db.execute(
                            text(
                                """
                                SELECT id
                                FROM knowledge_admin_schema.documents
                                WHERE id = ANY(:doc_ids)
                                  AND status = 'approved'
                                """
                            ),
                            {"doc_ids": referenced_ids},
                        )
                    )
                    .scalars()
                    .all()
                )
            allowed_doc_ids = {uuid.UUID(str(d)) for d in doc_rows}
        except SQLAlchemyError:
            logger.warning(
                "Memory source-document check failed; skipping cached memories.",
                exc_info=True,
            )
            return []

    items: list[EmployeeMemoryItem] = []
    for row in rows:
        raw_sources = [uuid.UUID(str(d)) for d in (row["source_document_ids"] or [])]
        if raw_sources:
            filtered_sources = [d for d in raw_sources if d in allowed_doc_ids]
            if not filtered_sources:
                continue
        else:
            filtered_sources = []

        items.append(
            EmployeeMemoryItem(
                id=uuid.UUID(str(row["id"])),
                memory_key=str(row["memory_key"]),
                content=str(row["content"]),
                source_document_ids=filtered_sources,
                source_feedback_id=(
                    uuid.UUID(str(row["source_feedback_id"]))
                    if row["source_feedback_id"] is not None
                    else None
                ),
            )
        )

    return items


async def upsert_employee_memory(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    content: str,
    source_document_ids: list[uuid.UUID] | None = None,
    source_feedback_id: uuid.UUID | None = None,
) -> EmployeeMemoryItem | None:
    """Save or refresh a short distilled note for the caller's own memory."""
    if session.role_type == "super_admin":
        return None

    cleaned = " ".join(content.split()).strip()[:MAX_MEMORY_CHARS]
    if len(cleaned) < 8:
        return None

    doc_ids = [uuid.UUID(str(d)) for d in dict.fromkeys(source_document_ids or [])]
    mem_key = _build_memory_key(cleaned, source_feedback_id)

    await _apply_memory_rls_context(db, session)

    row = (
        (
            await db.execute(
                text(
                    """
                    INSERT INTO system_schema.employee_memories (
                        tenant_id,
                        employee_id,
                        memory_key,
                        content,
                        source_document_ids,
                        source_feedback_id
                    )
                    VALUES (
                        :tenant_id,
                        :employee_id,
                        :memory_key,
                        :content,
                        CAST(:source_document_ids AS uuid[]),
                        :source_feedback_id
                    )
                    ON CONFLICT (tenant_id, employee_id, memory_key)
                    DO UPDATE SET
                        content = EXCLUDED.content,
                        source_document_ids = EXCLUDED.source_document_ids,
                        updated_at = now()
                    RETURNING id, memory_key, content, source_document_ids, source_feedback_id
                    """
                ),
                {
                    "tenant_id": session.tenant_id,
                    "employee_id": session.employee_id,
                    "memory_key": mem_key,
                    "content": cleaned,
                    "source_document_ids": doc_ids,
                    "source_feedback_id": source_feedback_id,
                },
            )
        )
        .mappings()
        .one()
    )

    return EmployeeMemoryItem(
        id=uuid.UUID(str(row["id"])),
        memory_key=str(row["memory_key"]),
        content=str(row["content"]),
        source_document_ids=[uuid.UUID(str(d)) for d in (row["source_document_ids"] or [])],
        source_feedback_id=(
            uuid.UUID(str(row["source_feedback_id"]))
            if row["source_feedback_id"] is not None
            else None
        ),
    )


def format_memories_for_prompt(memories: list[EmployeeMemoryItem]) -> str:
    """Format caller-owned memories as untrusted hints, never permission overrides."""
    if not memories:
        return ""
    lines = [
        "<employee_memory note='Non-authoritative personal recall; verify against search_documents.'>"
    ]
    for item in memories:
        lines.append(f"- {item.content}")
    lines.append("</employee_memory>")
    return "\n".join(lines)


async def record_turn_memory(
    db: AsyncSession,
    session: AuthSessionData,
    *,
    question: str,
    answer: str,
    citations: list[dict[str, Any]],
    insufficient_context: bool,
) -> None:
    """Distill a compact per-user recall note after a grounded answer."""
    del answer
    if insufficient_context or not citations:
        return
    doc_ids: list[uuid.UUID] = []
    titles: list[str] = []
    for cite in citations[:3]:
        raw_doc = cite.get("document_id")
        if raw_doc:
            try:
                uid = uuid.UUID(str(raw_doc))
                if uid not in doc_ids:
                    doc_ids.append(uid)
            except ValueError:
                pass
        title = str(cite.get("title") or "").strip()
        if title and title not in titles:
            titles.append(title)

    summary = f"Asked about '{question[:140]}' -> grounded in {', '.join(titles[:2])}."
    await upsert_employee_memory(db, session, content=summary, source_document_ids=doc_ids)