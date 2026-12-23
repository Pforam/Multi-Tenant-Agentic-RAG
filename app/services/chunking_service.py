import asyncio
import csv
import io
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import docx
import openpyxl
from docx.opc.exceptions import PackageNotFoundError
from fastapi import HTTPException, status
from openpyxl.utils.exceptions import InvalidFileException
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.config import get_settings

logger = logging.getLogger(__name__)

_MULTISPACE_RE = re.compile(r"[ \t]+")
_BLANKLINES_RE = re.compile(r"\n{3,}")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_NUMBERED_HEADING_RE = re.compile(r"^(\d+(?:\.\d+)*\.?\s+[A-Z][^\n]{1,90})$")


@dataclass(frozen=True)
class ExtractedSegment:
    """Logical text block extracted from a document with structural citation coordinates."""

    text: str
    page_number: int | None = None
    section_title: str | None = None
    sheet_name: str | None = None
    row_range: str | None = None


@dataclass(frozen=True)
class DocumentChunkPayload:
    """Citation-ready text chunk stamped with tenant, department, and scope context."""

    chunk_index: int
    content: str
    char_count: int
    metadata: dict[str, Any]


def _normalize_text(raw: str) -> str:
    """Clean control characters and excessive whitespace while preserving paragraph breaks."""
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = [_MULTISPACE_RE.sub(" ", line).strip() for line in cleaned.split("\n")]
    joined = "\n".join(lines)
    return _BLANKLINES_RE.sub("\n\n", joined).strip()


def _detect_heading(block: str) -> str | None:
    """Return a clean section title if the text block looks like a heading."""
    first_line = block.splitlines()[0].strip()
    md_match = _MD_HEADING_RE.match(first_line)
    if md_match:
        return md_match.group(2).strip()[:160]
    if len(block.splitlines()) == 1 and _NUMBERED_HEADING_RE.match(first_line):
        return first_line[:160]
    return None


def _extract_pdf_segments(file_path: Path) -> list[ExtractedSegment]:
    """Extract page-by-page text segments from a PDF, tolerating empty owner passwords."""
    try:
        reader = PdfReader(str(file_path))
        if reader.is_encrypted and reader.decrypt("") == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="PDF is password-protected. Remove the password before uploading.",
            )

        segments: list[ExtractedSegment] = []
        current_section: str | None = None

        for page_idx, page in enumerate(reader.pages, start=1):
            raw_text = page.extract_text() or ""
            normalized = _normalize_text(raw_text)
            if not normalized:
                continue

            page_section = current_section
            first_heading_seen = False
            for para in normalized.split("\n\n"):
                heading = _detect_heading(para)
                if heading:
                    if not first_heading_seen:
                        page_section = heading
                        first_heading_seen = True
                    current_section = heading

            segments.append(
                ExtractedSegment(
                    text=normalized,
                    page_number=page_idx,
                    section_title=page_section,
                )
            )
    except HTTPException:
        raise
    except (PdfReadError, NotImplementedError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not extract text from PDF '{file_path.name}'. Re-export and retry.",
        ) from exc

    if not segments:
        logger.warning("PDF '%s' yielded no selectable text (likely scanned).", file_path.name)
    return segments


def _extract_docx_segments(file_path: Path) -> list[ExtractedSegment]:
    """Extract heading-grouped paragraphs and tables from a DOCX file."""
    try:
        doc = docx.Document(str(file_path))
    except (PackageNotFoundError, BadZipFile, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not read DOCX '{file_path.name}'. Re-save as a valid .docx file.",
        ) from exc

    segments: list[ExtractedSegment] = []
    current_section: str | None = None
    buffer: list[str] = []

    def flush_buffer() -> None:
        if buffer:
            merged = _normalize_text("\n\n".join(buffer))
            if merged:
                segments.append(ExtractedSegment(text=merged, section_title=current_section))
            buffer.clear()

    for para in doc.paragraphs:
        text_val = para.text.strip()
        if not text_val:
            continue
        style_name = (para.style.name or "" if para.style else "").lower()
        if style_name.startswith("heading"):
            flush_buffer()
            current_section = text_val[:160]
            buffer.append(text_val)
        else:
            buffer.append(text_val)

    flush_buffer()

    for table_idx, table in enumerate(doc.tables, start=1):
        rows_text: list[str] = []
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                rows_text.append(" | ".join(cells))
        if rows_text:
            table_section = current_section or f"Table {table_idx}"
            segments.append(
                ExtractedSegment(
                    text=_normalize_text("\n".join(rows_text)),
                    section_title=table_section,
                    row_range=f"1-{len(rows_text)}",
                )
            )

    return segments


def _extract_xlsx_segments(file_path: Path) -> list[ExtractedSegment]:
    """Extract worksheet rows in grouped blocks with sheet_name and row_range citations."""
    try:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    except (InvalidFileException, BadZipFile, OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not read XLSX '{file_path.name}'. Re-save as a valid .xlsx file.",
        ) from exc

    segments: list[ExtractedSegment] = []
    rows_per_block = 25

    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            non_empty_rows: list[tuple[int, str]] = []
            for row_num, row in enumerate(ws.iter_rows(values_only=True), start=1):
                vals = [str(cell).strip() if cell is not None else "" for cell in row]
                if any(vals):
                    non_empty_rows.append((row_num, " | ".join(vals)))

            if not non_empty_rows:
                continue

            header_line = non_empty_rows[0][1]
            data_rows = non_empty_rows[1:] if len(non_empty_rows) > 1 else non_empty_rows

            for start in range(0, len(data_rows), rows_per_block):
                batch = data_rows[start : start + rows_per_block]
                first_row = batch[0][0]
                last_row = batch[-1][0]
                body_lines = [header_line] + [
                    r[1] for r in batch if r[0] != non_empty_rows[0][0]
                ]
                segments.append(
                    ExtractedSegment(
                        text=_normalize_text("\n".join(body_lines)),
                        section_title=f"Sheet: {sheet_name}",
                        sheet_name=sheet_name,
                        row_range=f"{first_row}-{last_row}",
                    )
                )
    finally:
        wb.close()

    return segments


def _extract_csv_segments(file_path: Path) -> list[ExtractedSegment]:
    """Extract CSV rows in grouped blocks with header context and row_range citations."""
    try:
        raw = file_path.read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CSV file '{file_path.name}' must be valid UTF-8 text.",
        ) from exc

    reader = csv.reader(io.StringIO(raw))
    non_empty_rows: list[tuple[int, str]] = []
    for row_num, row in enumerate(reader, start=1):
        vals = [cell.strip() for cell in row]
        if any(vals):
            non_empty_rows.append((row_num, " | ".join(vals)))

    if not non_empty_rows:
        return []

    header_line = non_empty_rows[0][1]
    data_rows = non_empty_rows[1:] if len(non_empty_rows) > 1 else non_empty_rows
    rows_per_block = 30
    segments: list[ExtractedSegment] = []

    for start in range(0, len(data_rows), rows_per_block):
        batch = data_rows[start : start + rows_per_block]
        first_row = batch[0][0]
        last_row = batch[-1][0]
        body_lines = [header_line] + [r[1] for r in batch if r[0] != non_empty_rows[0][0]]
        segments.append(
            ExtractedSegment(
                text=_normalize_text("\n".join(body_lines)),
                row_range=f"{first_row}-{last_row}",
            )
        )
    return segments


def _extract_text_or_markdown_segments(file_path: Path) -> list[ExtractedSegment]:
    """Extract section-grouped blocks from Markdown or plain-text files."""
    try:
        raw = file_path.read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Text file '{file_path.name}' must be valid UTF-8 text.",
        ) from exc

    normalized = _normalize_text(raw)
    if not normalized:
        return []

    segments: list[ExtractedSegment] = []
    current_section: str | None = None
    buffer: list[str] = []

    for block in normalized.split("\n\n"):
        heading = _detect_heading(block)
        if heading:
            if buffer:
                segments.append(
                    ExtractedSegment(
                        text="\n\n".join(buffer),
                        section_title=current_section,
                    )
                )
                buffer.clear()
            current_section = heading
        buffer.append(block)

    if buffer:
        segments.append(
            ExtractedSegment(
                text="\n\n".join(buffer),
                section_title=current_section,
            )
        )
    return segments


def extract_segments_sync(
    file_path: Path,
    *,
    mime_type: str,
    title: str,
    change_notes: str | None = None,
) -> list[ExtractedSegment]:
    """Dispatch extraction by file extension/MIME type synchronously."""
    ext = file_path.suffix.lower()
    if ext == ".pdf" or mime_type == "application/pdf":
        return _extract_pdf_segments(file_path)
    if ext == ".docx":
        return _extract_docx_segments(file_path)
    if ext == ".xlsx":
        return _extract_xlsx_segments(file_path)
    if ext == ".csv" or mime_type == "text/csv":
        return _extract_csv_segments(file_path)
    if ext in {".md", ".txt"} or mime_type in {"text/markdown", "text/plain"}:
        return _extract_text_or_markdown_segments(file_path)
    if ext in {".png", ".jpg", ".jpeg", ".webp"} or mime_type.startswith("image/"):
        caption = f"Visual image asset: {title}."
        if change_notes:
            caption = f"{caption} Notes: {change_notes}"
        return [ExtractedSegment(text=_normalize_text(caption), section_title="Image Asset")]

    raise HTTPException(
        status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail=f"Text extraction is not supported for file type '{ext or mime_type}'.",
    )


def _split_segment_text(text: str, chunk_size: int, chunk_overlap: int) -> list[str]:
    """Split a normalized text segment on paragraph, line, sentence, or word boundaries."""
    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = min(start + chunk_size, text_len)
        if end < text_len:
            window = text[start:end]
            for sep in ("\n\n", "\n", ". ", " "):
                pos = window.rfind(sep)
                if pos > chunk_size // 3:
                    end = start + pos + (1 if sep == ". " else len(sep))
                    break

        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= text_len:
            break
        next_start = max(end - chunk_overlap, start + 1)
        if chunk_overlap > 0 and next_start > start:
            # Snap overlap start forward to a word boundary to avoid cut-off prefixes.
            space_pos = text.find(" ", next_start, min(end, next_start + 40))
            if space_pos != -1 and space_pos + 1 < end:
                next_start = space_pos + 1
        start = next_start

    return chunks


async def extract_and_chunk_file(
    *,
    file_path: Path,
    mime_type: str,
    tenant_id: uuid.UUID,
    tenant_code: str,
    department_id: uuid.UUID,
    department_code: str,
    document_id: uuid.UUID,
    document_version_id: uuid.UUID,
    revision_number: int,
    title: str,
    doc_type: str,
    scope_key: str | None = None,
    change_notes: str | None = None,
    chunk_size_chars: int | None = None,
    chunk_overlap_chars: int | None = None,
) -> list[DocumentChunkPayload]:
    """Extract text and build tenant- and citation-stamped chunks for a document version."""
    settings = get_settings()
    effective_size = max(200, chunk_size_chars or settings.chunk_size_chars)
    raw_overlap = (
        settings.chunk_overlap_chars if chunk_overlap_chars is None else chunk_overlap_chars
    )
    effective_overlap = max(0, min(raw_overlap, effective_size // 2))

    # Run blocking file/PDF parsing off the FastAPI event loop.
    segments = await asyncio.to_thread(
        extract_segments_sync,
        file_path,
        mime_type=mime_type,
        title=title,
        change_notes=change_notes,
    )

    results: list[DocumentChunkPayload] = []
    chunk_idx = 0
    for seg in segments:
        pieces = _split_segment_text(seg.text, effective_size, effective_overlap)
        for piece in pieces:
            metadata: dict[str, Any] = {
                "tenant_id": str(tenant_id),
                "tenant_code": tenant_code,
                "department_id": str(department_id),
                "department_code": department_code,
                "document_id": str(document_id),
                "document_version_id": str(document_version_id),
                "revision_number": revision_number,
                "title": title,
                "doc_type": doc_type,
                "scope_key": scope_key,
                "page_number": seg.page_number,
                "section_title": seg.section_title,
                "sheet_name": seg.sheet_name,
                "row_range": seg.row_range,
            }
            results.append(
                DocumentChunkPayload(
                    chunk_index=chunk_idx,
                    content=piece,
                    char_count=len(piece),
                    metadata=metadata,
                )
            )
            chunk_idx += 1

    return results