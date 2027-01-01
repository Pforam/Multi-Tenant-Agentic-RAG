import asyncio
import csv
import io
import logging
import re
import uuid
from dataclasses import dataclass
from functools import lru_cache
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

OCR_CONFIDENCE_THRESHOLD = 0.70
OCR_MIN_CHARS_FOR_RELIABILITY = 20


@dataclass(frozen=True)
class ExtractedSegment:
    """Logical text block extracted from a document with structural citation coordinates."""

    text: str
    page_number: int | None = None
    section_title: str | None = None
    sheet_name: str | None = None
    row_range: str | None = None
    source_type: str = "native_text"
    ocr_confidence: float | None = None
    is_flagged: bool = False
    ocr_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocumentChunkPayload:
    """Citation-ready text chunk stamped with tenant, department, and scope context."""

    chunk_index: int
    content: str
    char_count: int
    metadata: dict[str, Any]


@lru_cache(maxsize=1)
def _get_paddle_ocr() -> Any | None:
    """Lazily initialize PaddleOCR once per process; return None if not installed."""
    try:
        from paddleocr import PaddleOCR

        return PaddleOCR(
            use_textline_orientation=True,
            lang="en",
            enable_mkldnn=False,
        )
    except Exception as exc:
        logger.warning("PaddleOCR unavailable (%s); OCR extraction disabled.", exc)
        return None


def _run_paddle_ocr_on_image_array(img_array: Any) -> tuple[str, float | None, tuple[str, ...]]:
    """Run PaddleOCR on an RGB/BGR numpy image array and return (text, avg_confidence, flags)."""
    ocr = _get_paddle_ocr()
    if ocr is None:
        return "", None, ("ocr_engine_unavailable",)

    try:
        if hasattr(ocr, "predict"):
            result = list(ocr.predict(img_array))
        else:
            result = ocr.ocr(img_array, cls=True)
    except Exception as exc:
        logger.warning("PaddleOCR failed on image: %s", exc)
        return "", None, ("ocr_failed",)

    lines: list[str] = []
    confidences: list[float] = []
    if result:
        for page_res in result:
            if not page_res:
                continue
            # PaddleOCR 3.x returns dict-like OCRResult with rec_texts & rec_scores.
            if hasattr(page_res, "get") and "rec_texts" in page_res:
                texts = page_res.get("rec_texts") or []
                scores = page_res.get("rec_scores") or []
                for idx, text_val in enumerate(texts):
                    if text_val and str(text_val).strip():
                        lines.append(str(text_val).strip())
                        if idx < len(scores):
                            try:
                                confidences.append(float(scores[idx]))
                            except (TypeError, ValueError):
                                pass
                continue
            # Fallback for PaddleOCR 2.x nested list format.
            for item in page_res:
                if not item or len(item) < 2 or not item[1]:
                    continue
                text_val, conf_val = item[1][0], item[1][1]
                if text_val and str(text_val).strip():
                    lines.append(str(text_val).strip())
                    try:
                        confidences.append(float(conf_val))
                    except (TypeError, ValueError):
                        pass

    extracted = _normalize_text("\n".join(lines))
    avg_conf = round(sum(confidences) / len(confidences), 4) if confidences else 0.0
    flags: list[str] = []
    if not extracted:
        flags.append("no_text_detected")
    elif len(extracted) < OCR_MIN_CHARS_FOR_RELIABILITY:
        flags.append("low_text_density")
    if extracted and avg_conf < OCR_CONFIDENCE_THRESHOLD:
        flags.append("low_ocr_confidence")

    return extracted, avg_conf, tuple(flags)


def _ocr_pdf_page(file_path: Path, page_index_zero_based: int) -> tuple[str, float | None, tuple[str, ...]]:
    """Render a single PDF page to a bitmap and run PaddleOCR on it."""
    try:
        import numpy as np
        import pypdfium2 as pdfium
    except Exception as exc:
        logger.warning("PDF OCR dependencies missing (%s); install pypdfium2 and numpy.", exc)
        return "", None, ("ocr_deps_missing",)

    pdf = pdfium.PdfDocument(str(file_path))
    try:
        page = pdf[page_index_zero_based]
        # Scale 2.0 (~144 dpi) balances OCR legibility and memory on CPU.
        bitmap = page.render(scale=2.0)
        pil_img = bitmap.to_pil()
        img_array = np.array(pil_img)
        return _run_paddle_ocr_on_image_array(img_array)
    finally:
        pdf.close()


def _ocr_image_file(file_path: Path) -> tuple[str, float | None, tuple[str, ...]]:
    """Load an image file and run PaddleOCR on it."""
    try:
        import numpy as np
        from PIL import Image
    except Exception as exc:
        logger.warning("Image OCR dependencies missing (%s); install pillow and numpy.", exc)
        return "", None, ("ocr_deps_missing",)

    with Image.open(file_path) as img:
        img_array = np.array(img.convert("RGB"))
    return _run_paddle_ocr_on_image_array(img_array)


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
    """Extract page-by-page text from a PDF, falling back to PaddleOCR on scanned pages."""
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
            source_type = "native_pdf"
            ocr_conf: float | None = None
            ocr_flags: tuple[str, ...] = ()

            if not normalized:
                normalized, ocr_conf, ocr_flags = _ocr_pdf_page(file_path, page_idx - 1)
                if not normalized:
                    continue
                source_type = "ocr_pdf"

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
                    source_type=source_type,
                    ocr_confidence=ocr_conf,
                    is_flagged=bool(ocr_flags),
                    ocr_flags=ocr_flags,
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
        logger.warning("PDF '%s' yielded no selectable or OCR text.", file_path.name)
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
        ocr_text, ocr_conf, ocr_flags = _ocr_image_file(file_path)
        header = f"Visual image asset: {title}."
        if change_notes:
            header = f"{header} Notes: {change_notes}"
        combined = f"{header}\n\n{ocr_text}" if ocr_text else header
        return [
            ExtractedSegment(
                text=_normalize_text(combined),
                section_title="Image Asset (OCR)" if ocr_text else "Image Asset",
                source_type="image_upload",
                ocr_confidence=ocr_conf,
                is_flagged=bool(ocr_flags),
                ocr_flags=ocr_flags,
            )
        ]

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

    # Run blocking file/PDF/OCR parsing off the FastAPI event loop.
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
                "source_type": seg.source_type,
                "ocr_confidence": seg.ocr_confidence,
                "is_flagged": seg.is_flagged,
                "ocr_flags": list(seg.ocr_flags),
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