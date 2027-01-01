import base64
import io
import json
import logging
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from nicegui import ui

from app.ui.api_client import api_download_bytes, api_request
from app.ui.pages.content_admin_helpers import (
    DOC_TYPE_OPTIONS,
    bounce_if_unauthorized,
    format_file_size,
)
from app.ui.pages.workspace_helpers import can_user_download, can_user_upload
from app.ui.session_ui import get_ui_token
from app.ui.theme import render_kpi_card

logger = logging.getLogger(__name__)

_MAX_PREVIEW_BYTES = 6 * 1024 * 1024
_MAX_DOCX_XML_BYTES = 5 * 1024 * 1024
_MAX_TEXT_PREVIEW_CHARS = 120_000

_DEFAULT_DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_PDF_MIME_TYPES = frozenset({"application/pdf"})
_TEXT_MIME_TYPES = frozenset({"text/plain", "text/markdown", "text/csv", "application/json"})
_DOCX_MIME_TYPES = frozenset({_DEFAULT_DOCX_MIME})
_IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_TEXT_EXTS = frozenset({".txt", ".md", ".markdown", ".csv", ".log", ".json"})

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _resolve_preview_kind(mime_type: str, filename: str) -> tuple[str, str]:
    """Return (kind, normalized_mime) where kind is pdf, image, text, docx, or unsupported."""
    mime = mime_type.split(";", 1)[0].strip().lower()
    ext = Path(filename).suffix.lower()

    if mime in _PDF_MIME_TYPES or ext == ".pdf":
        return "pdf", "application/pdf"
    if mime in _IMAGE_MIME_TYPES:
        return "image", mime
    if ext in _IMAGE_EXT_MIME:
        return "image", _IMAGE_EXT_MIME[ext]
    if mime in _DOCX_MIME_TYPES or ext == ".docx":
        return "docx", mime or _DEFAULT_DOCX_MIME
    if mime in _TEXT_MIME_TYPES or ext in _TEXT_EXTS:
        return "text", mime or "text/plain"
    return "unsupported", mime or "application/octet-stream"


def _is_annotatable_image(mime_type: str, filename: str) -> bool:
    """Return True only for image formats supported by Blueprint Canvas (no PDFs)."""
    kind, _ = _resolve_preview_kind(mime_type, filename)
    return kind == "image"


def _extract_docx_text(raw_bytes: bytes) -> str:
    """Extract readable plain text from a DOCX archive with strict member-size bounds."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > _MAX_DOCX_XML_BYTES:
            raise ValueError("Document XML exceeds safe inline preview size.")
        xml_bytes = archive.read(info)

    root = ET.fromstring(xml_bytes)
    lines: list[str] = []
    body = root.find(f"{_WORD_NS}body")
    if body is None:
        return ""

    for child in body:
        if child.tag == f"{_WORD_NS}p":
            para = "".join(node.text or "" for node in child.iter(f"{_WORD_NS}t")).strip()
            if para:
                lines.append(para)
        elif child.tag == f"{_WORD_NS}tbl":
            for row in child.findall(f"{_WORD_NS}tr"):
                cells = [
                    "".join(node.text or "" for node in cell.iter(f"{_WORD_NS}t")).strip()
                    for cell in row.findall(f"{_WORD_NS}tc")
                ]
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n\n".join(lines)


def _pick_preview_version(detail: dict[str, Any]) -> dict[str, Any] | None:
    """Choose the current revision from a document detail response, falling back safely."""
    versions = [v for v in (detail.get("versions") or []) if isinstance(v, dict)]
    if not versions:
        return None
    current_rev = detail.get("current_revision_number")
    for ver in versions:
        if ver.get("revision_number") == current_rev:
            return ver
    for ver in versions:
        if str(ver.get("approval_status", "")).lower() == "approved":
            return ver
    return versions[0]


def _cleanup_blob_js(token: int) -> str:
    """Revoke any active preview Blob URL and ignore late async renders."""
    return (
        f"window.__ragPreviewToken = {token};"
        "(function() {"
        "  if (window.__ragPreviewBlobUrl) {"
        "    URL.revokeObjectURL(window.__ragPreviewBlobUrl);"
        "    window.__ragPreviewBlobUrl = null;"
        "  }"
        "  const oldHost = document.querySelector('.rag-preview-host');"
        "  if (oldHost) { oldHost.replaceChildren(); }"
        "})();"
    )


def _render_blob_js(token: int, kind: str, mime: str, title: str, b64_data: str) -> str:
    """Build JS that mounts a Blob-backed PDF iframe or image inside .rag-preview-host."""
    js_kind = json.dumps(kind)
    js_mime = json.dumps(mime)
    js_title = json.dumps(title)
    js_b64 = json.dumps(b64_data)
    return (
        f"window.__ragPreviewToken = {token};"
        "(function() {"
        f"  const expected = {token};"
        f"  const kind = {js_kind};"
        f"  const mime = {js_mime};"
        f"  const title = {js_title};"
        f"  const b64 = {js_b64};"
        "  let attempts = 0;"
        "  const mount = () => {"
        "    if (window.__ragPreviewToken !== expected) { return; }"
        "    const host = document.querySelector('.rag-preview-host');"
        "    if (!host) {"
        "      if (attempts++ < 25) { setTimeout(mount, 30); }"
        "      return;"
        "    }"
        "    if (window.__ragPreviewBlobUrl) {"
        "      URL.revokeObjectURL(window.__ragPreviewBlobUrl);"
        "      window.__ragPreviewBlobUrl = null;"
        "    }"
        "    host.replaceChildren();"
        "    const bin = atob(b64);"
        "    const bytes = new Uint8Array(bin.length);"
        "    for (let i = 0; i < bin.length; i += 1) { bytes[i] = bin.charCodeAt(i); }"
        "    const blob = new Blob([bytes], { type: mime });"
        "    const url = URL.createObjectURL(blob);"
        "    window.__ragPreviewBlobUrl = url;"
        "    if (kind === 'image') {"
        "      const img = document.createElement('img');"
        "      img.src = url;"
        "      img.alt = title;"
        "      img.style.maxWidth = '100%';"
        "      img.style.maxHeight = '70vh';"
        "      img.style.objectFit = 'contain';"
        "      img.style.borderRadius = '8px';"
        "      host.appendChild(img);"
        "    } else {"
        "      const iframe = document.createElement('iframe');"
        "      iframe.src = url;"
        "      iframe.title = title;"
        "      iframe.style.width = '100%';"
        "      iframe.style.height = '100%';"
        "      iframe.style.minHeight = '68vh';"
        "      iframe.style.border = '0';"
        "      iframe.style.borderRadius = '8px';"
        "      host.appendChild(iframe);"
        "    }"
        "  };"
        "  mount();"
        "})();"
    )


def build_files_panel(
    session: dict[str, Any],
    state: dict[str, Any],
    reload_docs: Callable[[], Awaitable[bool | None]],
    on_open_in_canvas: Callable[[str], Awaitable[None]],
) -> None:
    """Render accessible documents, inline previews, direct search, and role-gated uploads."""
    allow_upload = can_user_upload(session)
    allow_download = can_user_download(session)
    fallback_hint = (
        "Use Download to open it locally."
        if allow_download
        else "Ask your Content Admin for access or a supported format."
    )
    my_dept_id = str(session.get("department_id") or "")
    scope_keys = list(session.get("authorized_scope_keys") or [])

    filters: dict[str, str] = {"q": "", "doc_type": "all", "status": "all"}
    filter_guard: dict[str, bool] = {"resetting": False}
    staged_new: dict[str, Any] = {"name": "", "type": "", "bytes": b""}
    staged_rev: dict[str, Any] = {"name": "", "type": "", "bytes": b""}
    detail_ctx: dict[str, Any] = {"detail": None}
    search_ctx: dict[str, Any] = {"hits": [], "ran": False, "seq": 0}
    preview_ctx: dict[str, Any] = {
        "seq": 0,
        "title": "",
        "subtitle": "",
        "doc_id": "",
        "ver": None,
        "loading": False,
        "error": "",
        "notice": "",
        "kind": "",
        "text": "",
        "truncated": False,
    }

    async def _download_version_bytes(
        doc_id: str,
        ver: dict[str, Any],
    ) -> None:
        token = get_ui_token()
        if not token:
            return
        res = await api_download_bytes(
            f"/api/documents/{doc_id}/download",
            token=token,
            params={"version_id": ver["id"]},
        )
        if bounce_if_unauthorized(res):
            return
        if not res.ok:
            ui.notify(res.detail, type="negative")
            return
        ui.download(res.data, str(ver.get("original_filename", "document.bin")))

    # --- Live KPI Cards ---
    @ui.refreshable
    def render_file_kpis() -> None:
        all_docs = state.get("documents") or []
        approved_count = sum(1 for d in all_docs if d.get("status") == "approved")
        with ui.row().classes("w-full gap-4 wrap"):
            render_kpi_card("Total Authorized Files", f"{len(all_docs)} Documents", "folder_open")
            render_kpi_card("Verified Revisions", f"{approved_count} Active", "verified")

    render_file_kpis()

    # --- Inline Document Preview Dialog ---
    with (
        ui.dialog() as preview_dialog,
        ui.card()
        .classes("p-5 gap-3 no-wrap glass-warm rounded-[16px]")
        .style(
            "width: min(92vw, 1100px); max-width: 92vw; "
            "height: 86vh; max-height: 88vh; display: flex; flex-direction: column;"
        ),
    ):
        preview_header = ui.row().classes(
            "w-full items-start justify-between gap-3 no-wrap shrink-0"
        )
        preview_body = ui.column().classes(
            "w-full flex-1 min-h-0 overflow-hidden items-stretch no-wrap"
        )

        def _render_preview_header() -> None:
            preview_header.clear()
            ver = preview_ctx["ver"]
            doc_id = str(preview_ctx["doc_id"])
            with preview_header:
                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                    ui.label(str(preview_ctx["title"] or "Document Preview")).classes(
                        "text-base font-bold truncate"
                    ).style("color: var(--espresso);")
                    if preview_ctx["subtitle"]:
                        ui.label(str(preview_ctx["subtitle"])).classes(
                            "text-xs truncate"
                        ).style("color: var(--sand);")
                with ui.row().classes("items-center gap-2 shrink-0 no-wrap"):
                    if allow_download and doc_id and isinstance(ver, dict):

                        async def _dl_current() -> None:
                            await _download_version_bytes(doc_id, ver)

                        ui.button("Download", icon="download", on_click=_dl_current).props(
                            "dense outline no-caps"
                        ).classes("rounded-lg px-2.5").style(
                            "color: var(--espresso); border-color: var(--border-hairline);"
                        )
                    ui.button(icon="close", on_click=preview_dialog.close).props(
                        "flat round dense"
                    ).style("color: var(--sand);").tooltip("Close preview")

        def _render_preview_body() -> None:
            preview_body.clear()
            with preview_body:
                if preview_ctx["loading"]:
                    with ui.column().classes(
                        "w-full flex-1 items-center justify-center gap-2"
                    ):
                        ui.spinner(size="lg", color="primary")
                        ui.label("Loading preview...").classes("text-sm").style(
                            "color: var(--sand);"
                        )
                    return

                if preview_ctx["error"]:
                    with ui.column().classes(
                        "w-full flex-1 items-center justify-center gap-2 p-6"
                    ):
                        ui.icon("error_outline", size="lg").style("color: #991B1B;")
                        ui.label(str(preview_ctx["error"])).classes(
                            "text-sm text-center max-w-md"
                        ).style("color: var(--walnut);")
                    return

                if preview_ctx["notice"]:
                    with ui.column().classes(
                        "w-full flex-1 items-center justify-center gap-2 p-6"
                    ):
                        ui.icon("visibility_off", size="lg").style("color: var(--sand);")
                        ui.label(str(preview_ctx["notice"])).classes(
                            "text-sm text-center max-w-md"
                        ).style("color: var(--walnut);")
                    return

                kind = str(preview_ctx["kind"])
                if kind in {"pdf", "image"}:
                    host_cls = (
                        "rag-preview-host w-full flex-1 min-h-0 flex "
                        "items-center justify-center overflow-auto "
                        "rounded-lg p-2"
                    )
                    ui.element("div").classes(host_cls).style(
                        "background-color: var(--surface-subtle);"
                    )
                    return

                if kind in {"text", "docx"}:
                    if preview_ctx["truncated"]:
                        truncate_msg = (
                            "Showing the first part of a large file. Download to view the rest."
                            if allow_download
                            else "Showing the first part of a large file."
                        )
                        ui.label(truncate_msg).classes(
                            "w-full text-xs rounded px-3 py-1.5 mb-2 shrink-0"
                        ).style(
                            "color: var(--color-pending-text); "
                            "background-color: var(--color-pending-bg); "
                            "border: 1px solid rgba(146, 64, 14, 0.25);"
                        )
                    text_classes = (
                        "text-xs whitespace-pre-wrap leading-relaxed"
                        if kind == "docx"
                        else "text-xs font-mono whitespace-pre-wrap leading-relaxed"
                    )
                    with ui.column().classes(
                        "w-full flex-1 min-h-0 overflow-y-auto rounded-lg p-4"
                    ).style(
                        "background-color: #FFFFFF; border: 1px solid var(--border-hairline);"
                    ):
                        ui.label(str(preview_ctx["text"]) or "(No readable text found.)").classes(
                            text_classes
                        ).style("color: var(--espresso);")

        def _on_preview_hide() -> None:
            preview_ctx["seq"] += 1
            preview_ctx["loading"] = False
            ui.run_javascript(_cleanup_blob_js(int(preview_ctx["seq"])))

        preview_dialog.on("hide", _on_preview_hide)

    async def _load_version_into_preview(
        doc_id: str,
        doc_title: str,
        ver: dict[str, Any],
        ticket: int,
    ) -> None:
        filename = str(ver.get("original_filename") or "document")
        mime_raw = str(ver.get("mime_type") or "")
        kind, norm_mime = _resolve_preview_kind(mime_raw, filename)
        rev_num = ver.get("revision_number", 1)
        size_label = format_file_size(ver.get("file_size_bytes"))

        preview_ctx.update(
            {
                "title": doc_title or filename,
                "subtitle": f"Rev {rev_num} · {filename} · {size_label}",
                "doc_id": doc_id,
                "ver": ver,
                "loading": True,
                "error": "",
                "notice": "",
                "kind": kind,
                "text": "",
                "truncated": False,
            }
        )
        _render_preview_header()
        _render_preview_body()

        if kind == "unsupported":
            preview_ctx["loading"] = False
            preview_ctx["notice"] = (
                f"Inline preview is not supported for this file format. {fallback_hint}"
            )
            _render_preview_body()
            return

        reported_size = ver.get("file_size_bytes")
        if isinstance(reported_size, int) and reported_size > _MAX_PREVIEW_BYTES:
            preview_ctx["loading"] = False
            preview_ctx["notice"] = (
                f"This file ({format_file_size(reported_size)}) is too large for inline preview "
                f"(limit {format_file_size(_MAX_PREVIEW_BYTES)}). {fallback_hint}"
            )
            _render_preview_body()
            return

        token = get_ui_token()
        if not token:
            preview_ctx["loading"] = False
            preview_ctx["error"] = "Session expired. Please sign in again."
            _render_preview_body()
            return

        if kind == "docx":
            chunk_res = await api_request(
                "GET",
                f"/api/documents/{doc_id}/chunks/preview",
                token=token,
                params={"version_id": ver["id"]},
            )
            if int(preview_ctx["seq"]) != ticket:
                return
            if bounce_if_unauthorized(chunk_res):
                preview_dialog.close()
                return
            if not chunk_res.ok or not isinstance(chunk_res.data, dict):
                preview_ctx["loading"] = False
                preview_ctx["error"] = chunk_res.detail or "Could not load document preview."
                _render_preview_body()
                return
            chunks = chunk_res.data.get("chunks") or []
            extracted = "\n\n".join(
                str(c.get("content", "")).strip()
                for c in chunks
                if isinstance(c, dict) and str(c.get("content", "")).strip()
            )
            preview_ctx["text"] = extracted[:_MAX_TEXT_PREVIEW_CHARS]
            preview_ctx["truncated"] = len(extracted) > _MAX_TEXT_PREVIEW_CHARS
            preview_ctx["loading"] = False
            _render_preview_body()
            return

        res = await api_download_bytes(
            f"/api/documents/{doc_id}/preview",
            token=token,
            params={"version_id": ver["id"]},
        )
        if int(preview_ctx["seq"]) != ticket:
            return
        if bounce_if_unauthorized(res):
            preview_dialog.close()
            return
        if not res.ok:
            preview_ctx["loading"] = False
            preview_ctx["error"] = res.detail or "Could not load file preview."
            _render_preview_body()
            return

        raw_bytes: bytes = res.data
        if len(raw_bytes) > _MAX_PREVIEW_BYTES:
            preview_ctx["loading"] = False
            preview_ctx["notice"] = (
                f"This file ({format_file_size(len(raw_bytes))}) is too large for inline preview. "
                f"{fallback_hint}"
            )
            _render_preview_body()
            return

        if kind in {"pdf", "image"}:
            preview_ctx["loading"] = False
            _render_preview_body()
            b64_data = base64.b64encode(raw_bytes).decode("ascii")
            ui.run_javascript(_render_blob_js(ticket, kind, norm_mime, filename, b64_data))
            return

        decoded = raw_bytes.decode("utf-8", errors="replace")
        preview_ctx["text"] = decoded[:_MAX_TEXT_PREVIEW_CHARS]
        preview_ctx["truncated"] = len(decoded) > _MAX_TEXT_PREVIEW_CHARS
        preview_ctx["loading"] = False
        _render_preview_body()

    async def quick_preview_document(doc_id: str, doc_title: str) -> None:
        ticket = int(preview_ctx["seq"]) + 1
        preview_ctx["seq"] = ticket
        preview_ctx.update(
            {
                "title": doc_title or "Document Preview",
                "subtitle": "Loading revision metadata...",
                "doc_id": doc_id,
                "ver": None,
                "loading": True,
                "error": "",
                "notice": "",
                "kind": "",
                "text": "",
                "truncated": False,
            }
        )
        _render_preview_header()
        _render_preview_body()
        ui.run_javascript(_cleanup_blob_js(ticket))
        preview_dialog.open()

        res = await api_request("GET", f"/api/documents/{doc_id}", token=get_ui_token())
        if int(preview_ctx["seq"]) != ticket:
            return
        if bounce_if_unauthorized(res):
            preview_dialog.close()
            return
        if not res.ok or not isinstance(res.data, dict):
            preview_ctx["loading"] = False
            preview_ctx["error"] = res.detail or "Could not load document metadata."
            _render_preview_body()
            return

        ver = _pick_preview_version(res.data)
        if ver is None:
            preview_ctx["loading"] = False
            preview_ctx["notice"] = "No uploaded revision found for this document."
            _render_preview_body()
            return

        await _load_version_into_preview(
            doc_id,
            str(res.data.get("title") or doc_title),
            ver,
            ticket,
        )

    # --- Document Details & Revisions Dialog ---
    with (
        ui.dialog() as detail_dialog,
        ui.card().classes("w-full max-w-3xl p-6 glass-warm rounded-[16px]"),
    ):
        @ui.refreshable
        def render_detail_body() -> None:
            detail = detail_ctx["detail"]
            if not isinstance(detail, dict):
                return
            doc_id = str(detail["id"])
            doc_title = str(detail.get("title", ""))
            is_home_dept = bool(my_dept_id and str(detail.get("department_id")) == my_dept_id)

            ui.label(doc_title).classes("text-lg font-bold").style("color: var(--espresso);")
            ui.label(
                f"{detail.get('department_name', '')} · {detail.get('doc_type', '')} · "
                f"Rev {detail.get('current_revision_number', 1)} ({detail.get('status', '')})"
            ).classes("text-xs rag-tabular mb-3").style("color: var(--sand);")

            my_emp_id = str(session.get("employee_id") or "")
            is_admin = session.get("role_type") == "content_admin"
            is_uploader = str(detail.get("uploaded_by") or "") == my_emp_id
            doc_status = str(detail.get("status") or "")
            can_edit_scope = is_admin or (doc_status == "pending" and is_uploader)
            current_scope = str(detail.get("scope_key") or "")

            with ui.row().classes("w-full items-center gap-2 mb-3 wrap"):
                if can_edit_scope:
                    scope_in = (
                        ui.input(
                            label="Scope Key",
                            value=current_scope,
                            placeholder="e.g. project:press-x200 (leave blank to clear)",
                        )
                        .props("outlined dense bg-color=white")
                        .classes("w-72 rag-mono")
                    )

                    async def save_scope() -> None:
                        new_val = (scope_in.value or "").strip().lower() or None
                        save_scope_btn.disable()
                        try:
                            res = await api_request(
                                "PATCH",
                                f"/api/documents/{doc_id}/scope",
                                token=get_ui_token(),
                                json={"scope_key": new_val},
                            )
                        finally:
                            save_scope_btn.enable()
                        if bounce_if_unauthorized(res):
                            return
                        if not res.ok:
                            ui.notify(res.detail, type="negative")
                            return
                        detail["scope_key"] = new_val
                        ui.notify("Scope key updated.", type="positive")
                        await reload_docs()
                        render_docs_list.refresh()

                    save_scope_btn = (
                        ui.button("Save Scope", icon="save", on_click=save_scope)
                        .props("dense unelevated no-caps")
                        .classes("px-3 rounded-lg text-white font-semibold")
                        .style("background-color: var(--espresso);")
                    )
                else:
                    ui.label(f"Scope Key: {current_scope or 'None'}").classes(
                        "text-xs rag-mono"
                    ).style("color: var(--sand);")

            def make_dl(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    await _download_version_bytes(doc_id, ver)

                return _handler

            def make_canvas_jump(ver_id: str) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    detail_dialog.close()
                    await on_open_in_canvas(ver_id)

                return _handler

            for ver in detail.get("versions") or []:
                mime = str(ver.get("mime_type", ""))
                orig_name = str(ver.get("original_filename", ""))
                is_image = _is_annotatable_image(mime, orig_name)
                st = str(ver.get("approval_status", ""))
                st_style = (
                    "background-color: var(--color-approved-bg); color: var(--color-approved-text);"
                    if st == "approved"
                    else (
                        "background-color: var(--color-pending-bg); color: var(--color-pending-text);"
                        if st == "pending"
                        else "background-color: var(--surface-subtle); color: var(--sand);"
                    )
                )
                with (
                    ui.row()
                    .classes("w-full p-3 rounded-xl mb-2 items-center gap-3 wrap")
                    .style("background-color: #FFFFFF; border: 1px solid var(--border-hairline);"),
                    ui.column().classes("flex-1 min-w-[200px] gap-0"),
                ):
                    with ui.row().classes("items-center gap-2"):
                        ui.label(f"Rev {ver.get('revision_number')}").classes(
                            "text-sm font-bold rag-tabular"
                        ).style("color: var(--espresso);")
                        ui.label(st).classes("rag-status-pill").style(st_style)
                        ui.label(format_file_size(ver.get("file_size_bytes"))).classes(
                            "text-xs rag-tabular"
                        ).style("color: var(--sand);")
                    ui.label(orig_name).classes("text-xs rag-mono").style("color: var(--walnut);")
                    with ui.row().classes("gap-1.5 mt-1.5"):
                        if allow_download:
                            ui.button("Download", icon="download", on_click=make_dl(ver)).props(
                                "dense outline size=sm no-caps"
                            ).classes("rounded-lg px-2.5").style(
                                "color: var(--espresso); border-color: var(--border-hairline);"
                            )
                        if is_image:
                            ui.button(
                                "Annotate",
                                icon="draw",
                                on_click=make_canvas_jump(str(ver["id"])),
                            ).props("dense outline size=sm no-caps").classes(
                                "rounded-lg px-2.5"
                            ).style(
                                "color: var(--bronze); border-color: rgba(181, 116, 0, 0.42);"
                            )

            if allow_upload and is_home_dept:
                ui.separator().classes("my-3").style("background-color: var(--border-hairline);")
                ui.label("Submit New Revision (enters pending review)").classes(
                    "text-xs font-bold uppercase mb-2"
                ).style("color: var(--sand);")
                rev_notes = (
                    ui.input(label="Change Notes (optional)")
                    .props("outlined dense bg-color=white")
                    .classes("w-full mb-2")
                )
                rev_lbl = ui.label("No file selected yet.").classes("text-xs mb-1").style(
                    "color: var(--sand);"
                )

                def on_rev_file(e: Any) -> None:
                    staged_rev["name"] = str(e.name)
                    staged_rev["type"] = str(e.type or "")
                    staged_rev["bytes"] = e.content.read()
                    size_txt = format_file_size(len(staged_rev["bytes"]))
                    rev_lbl.text = f"Staged: {e.name} ({size_txt})"

                rev_widget = ui.upload(
                    on_upload=on_rev_file,
                    auto_upload=True,
                    max_files=1,
                    max_file_size=50 * 1024 * 1024,
                    label="Choose revision file",
                ).classes("w-full mb-2")

                async def submit_rev() -> None:
                    if not staged_rev["bytes"]:
                        ui.notify("Select a file first.", type="warning")
                        return
                    res = await api_request(
                        "POST",
                        f"/api/documents/{doc_id}/revisions",
                        token=get_ui_token(),
                        data={"change_notes": (rev_notes.value or "").strip()},
                        files={
                            "file": (
                                staged_rev["name"],
                                staged_rev["bytes"],
                                staged_rev["type"],
                            )
                        },
                        timeout=90.0,
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    staged_rev["bytes"] = b""
                    rev_widget.reset()
                    ui.notify("Revision submitted for Content Admin review.", type="positive")
                    await open_doc_detail(doc_id)
                    await reload_docs()
                    render_file_kpis.refresh()
                    render_docs_list.refresh()

                ui.button("Submit Revision", icon="upload", on_click=submit_rev).props(
                    "dense unelevated no-caps"
                ).classes("px-3.5 rounded-lg text-white font-semibold").style(
                    "background-color: var(--bronze);"
                )

        render_detail_body()
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Close", on_click=detail_dialog.close).props("flat no-caps").style(
                "color: var(--sand);"
            )

    detail_dialog.on("hide", lambda: staged_rev.update({"name": "", "type": "", "bytes": b""}))

    async def open_doc_detail(doc_id: str) -> None:
        res = await api_request("GET", f"/api/documents/{doc_id}", token=get_ui_token())
        if bounce_if_unauthorized(res):
            return
        if not res.ok or not isinstance(res.data, dict):
            ui.notify(res.detail or "Could not load document details.", type="negative")
            return
        detail_ctx["detail"] = res.data
        staged_rev["bytes"] = b""
        render_detail_body.refresh()
        detail_dialog.open()

    # --- Role-Gated Upload Card ---
    if allow_upload:
        with ui.expansion(
            "Upload Document for Approval (Pending Queue)", icon="upload_file"
        ).classes("w-full rag-card"):
            ui.label(
                f"Uploads go into your home department ({session.get('department_name')}) "
                "and remain visible only to you and Content Admin until approved."
            ).classes("text-xs mb-2").style("color: var(--sand);")
            with ui.row().classes("w-full gap-3 wrap"):
                up_title = (
                    ui.input(label="Document Title")
                    .props("outlined dense bg-color=white")
                    .classes("flex-1 min-w-[220px]")
                )
                up_type = (
                    ui.select(options=DOC_TYPE_OPTIONS, value="sop", label="Doc Type")
                    .props("outlined dense bg-color=white")
                    .classes("w-40")
                )
                up_scope = (
                    ui.input(label="Scope Key (optional)", placeholder="e.g. project:press-x200")
                    .props("outlined dense bg-color=white")
                    .classes("w-52 rag-mono")
                )
            up_notes = (
                ui.input(label="Change Notes (optional)")
                .props("outlined dense bg-color=white")
                .classes("w-full my-2")
            )
            up_lbl = ui.label("No file selected yet.").classes("text-xs mb-1").style(
                "color: var(--sand);"
            )

            def on_new_file(e: Any) -> None:
                staged_new["name"] = str(e.name)
                staged_new["type"] = str(e.type or "")
                staged_new["bytes"] = e.content.read()
                up_lbl.text = f"Staged: {e.name} ({format_file_size(len(staged_new['bytes']))})"

            up_widget = ui.upload(
                on_upload=on_new_file,
                auto_upload=True,
                max_files=1,
                max_file_size=50 * 1024 * 1024,
                label="Choose file (PDF, DOCX, XLSX, CSV, TXT, MD, PNG, JPG, WEBP)",
            ).classes("w-full mb-2")

            async def submit_upload() -> None:
                title = (up_title.value or "").strip()
                if len(title) < 2 or not staged_new["bytes"]:
                    ui.notify("Enter a title and select a file first.", type="warning")
                    return
                form: dict[str, Any] = {"title": title, "doc_type": str(up_type.value or "other")}
                if (up_scope.value or "").strip():
                    form["scope_key"] = str(up_scope.value).strip().lower()
                if (up_notes.value or "").strip():
                    form["change_notes"] = str(up_notes.value).strip()

                up_btn.disable()
                try:
                    res = await api_request(
                        "POST",
                        "/api/documents/upload",
                        token=get_ui_token(),
                        data=form,
                        files={
                            "file": (
                                staged_new["name"],
                                staged_new["bytes"],
                                staged_new["type"],
                            )
                        },
                        timeout=90.0,
                    )
                finally:
                    up_btn.enable()
                if bounce_if_unauthorized(res):
                    return
                if not res.ok:
                    ui.notify(res.detail, type="negative")
                    return
                up_title.value = ""
                up_scope.value = ""
                up_notes.value = ""
                staged_new["bytes"] = b""
                up_lbl.text = "No file selected yet."
                up_widget.reset()
                ui.notify("File uploaded and queued for Content Admin approval.", type="positive")
                await reload_docs()
                render_file_kpis.refresh()
                render_docs_list.refresh()

            up_btn = (
                ui.button("Submit Upload", icon="cloud_upload", on_click=submit_upload)
                .props("dense unelevated no-caps")
                .classes("px-3.5 rounded-lg text-white font-semibold")
                .style("background-color: var(--bronze);")
            )
    else:
        with ui.row().classes(
            "w-full px-3.5 py-2 rounded-xl items-center gap-2"
        ).style(
            "background-color: var(--bronze-soft); "
            "border: 1px solid rgba(181, 116, 0, 0.28);"
        ):
            ui.icon("lock", size="xs").style("color: var(--bronze);")
            ui.label(
                "Read-only access: your role can view and search authorized files, "
                "but cannot upload new documents."
            ).classes("text-xs").style("color: var(--walnut);")

    # --- Direct Hybrid Search Card (no Claude tokens used) ---
    with ui.expansion("Direct Document Search", icon="search").classes(
        "w-full rag-card"
    ):
        def _clear_search_results() -> None:
            search_ctx["seq"] += 1
            search_ctx["hits"] = []
            search_ctx["ran"] = False
            render_search_hits.refresh()

        def on_search_query_change(e: Any) -> None:
            if not str(e.value or "").strip():
                had_results = bool(search_ctx["ran"] or search_ctx["hits"])
                search_ctx["seq"] += 1
                search_ctx["hits"] = []
                search_ctx["ran"] = False
                if had_results:
                    render_search_hits.refresh()

        with ui.row().classes("w-full gap-2 items-end wrap mb-2"):
            s_query = (
                ui.input(
                    label="Query or exact code",
                    on_change=on_search_query_change,
                )
                .props("outlined dense clearable bg-color=white")
                .classes("flex-1 min-w-[220px]")
            )
            s_mode = (
                ui.select(
                    options={
                        "hybrid": "Hybrid (RRF)",
                        "semantic": "Semantic",
                        "keyword": "Keyword",
                    },
                    value="hybrid",
                    label="Mode",
                )
                .props("outlined dense bg-color=white")
                .classes("w-36")
            )
            s_scope = (
                ui.select(
                    options={"": "All Scopes", **{s: s for s in scope_keys}},
                    value="",
                    label="Scope",
                )
                .props("outlined dense bg-color=white")
                .classes("w-44")
            )

            async def run_search() -> None:
                q_text = str(s_query.value or "").strip()
                if len(q_text) < 2:
                    _clear_search_results()
                    ui.notify("Enter at least 2 characters.", type="warning")
                    return
                ticket = int(search_ctx["seq"]) + 1
                search_ctx["seq"] = ticket
                payload: dict[str, Any] = {
                    "query": q_text,
                    "search_mode": str(s_mode.value or "hybrid"),
                    "top_k": 8,
                }
                if s_scope.value:
                    payload["scope_key"] = str(s_scope.value)
                search_btn.disable()
                search_btn.props(add="loading")
                try:
                    res = await api_request(
                        "POST",
                        "/api/documents/search",
                        token=get_ui_token(),
                        json=payload,
                    )
                finally:
                    search_btn.props(remove="loading")
                    search_btn.enable()
                if int(search_ctx["seq"]) != ticket or not str(s_query.value or "").strip():
                    return
                if bounce_if_unauthorized(res):
                    return
                if not res.ok or not isinstance(res.data, dict):
                    ui.notify(res.detail or "Search failed.", type="negative")
                    return
                search_ctx["hits"] = res.data.get("hits") or []
                search_ctx["ran"] = True
                render_search_hits.refresh()

            search_btn = (
                ui.button("Search", icon="search", on_click=run_search)
                .props("dense unelevated no-caps")
                .classes("px-3.5 rounded-lg text-white font-semibold")
                .style("background-color: var(--espresso);")
            )
            s_query.on("keydown.enter", run_search)

        @ui.refreshable
        def render_search_hits() -> None:
            if not search_ctx["ran"]:
                return
            hits = search_ctx["hits"]
            if not hits:
                ui.label("No matching approved chunks found in your authorized scope.").classes(
                    "text-xs py-2"
                ).style("color: var(--sand);")
                return
            for hit in hits:
                with ui.card().classes("w-full p-3 mb-2 shadow-none rounded-xl").style(
                    "background-color: #FFFFFF; border: 1px solid var(--border-hairline);"
                ):
                    with ui.row().classes("items-center justify-between gap-2 wrap"):
                        ui.label(f"{hit.get('title')} (Rev {hit.get('revision_number')})").classes(
                            "text-sm font-semibold"
                        ).style("color: var(--espresso);")
                        ui.label(str(hit.get("match_source", ""))).classes(
                            "text-[10px] font-semibold px-2 py-0.5 rounded-full rag-mono"
                        ).style(
                            "background-color: var(--bronze-soft); color: var(--bronze); "
                            "border: 1px solid rgba(181, 116, 0, 0.25);"
                        )
                    ui.label(
                        f"{hit.get('department_name', '')} · sim={hit.get('similarity_score')} · "
                        f"kw={hit.get('keyword_score')} · rrf={hit.get('rrf_score')}"
                    ).classes("text-[11px] rag-tabular").style("color: var(--sand);")
                    ui.label(str(hit.get("content", ""))[:420]).classes(
                        "text-xs mt-1 whitespace-pre-wrap"
                    ).style("color: var(--walnut);")

        render_search_hits()

    # --- Documents Catalog ---
    with ui.card().classes("w-full p-5 rag-card"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            ui.label("Authorized Documents").classes("text-base font-bold").style(
                "color: var(--espresso);"
            )
            with ui.row().classes("gap-2 wrap"):
                def _on_filter_change(key: str, raw_val: Any, default: str) -> None:
                    if filter_guard["resetting"]:
                        return
                    normalized = str(raw_val or default)
                    if key == "q":
                        normalized = normalized.strip().lower()
                    filters[key] = normalized
                    render_docs_list.refresh()

                filter_q_input = (
                    ui.input(
                        value="",
                        placeholder="Filter title or dept...",
                        on_change=lambda e: _on_filter_change("q", e.value, ""),
                    )
                    .props("outlined dense clearable bg-color=white")
                    .classes("w-52")
                )
                filter_type_select = (
                    ui.select(
                        options={"all": "All Types", **{t: t for t in DOC_TYPE_OPTIONS}},
                        value="all",
                        on_change=lambda e: _on_filter_change("doc_type", e.value, "all"),
                    )
                    .props("outlined dense bg-color=white")
                    .classes("w-36")
                )
                filter_status_select = (
                    ui.select(
                        options={"all": "All Status", "approved": "Approved", "pending": "Pending"},
                        value="all",
                        on_change=lambda e: _on_filter_change("status", e.value, "all"),
                    )
                    .props("outlined dense bg-color=white")
                    .classes("w-32")
                )

                async def refresh_docs() -> None:
                    filter_guard["resetting"] = True
                    try:
                        filters["q"] = ""
                        filters["doc_type"] = "all"
                        filters["status"] = "all"
                        filter_q_input.value = ""
                        filter_type_select.value = "all"
                        filter_status_select.value = "all"
                    finally:
                        filter_guard["resetting"] = False

                    refresh_btn.disable()
                    refresh_btn.props(add="loading")
                    try:
                        ok = await reload_docs()
                        render_file_kpis.refresh()
                        render_docs_list.refresh()
                        if ok is not False:
                            ui.notify("Filters reset and documents refreshed.", type="positive")
                    finally:
                        refresh_btn.props(remove="loading")
                        refresh_btn.enable()

                refresh_btn = (
                    ui.button("Refresh", icon="refresh", on_click=refresh_docs)
                    .props("outline dense no-caps")
                    .classes("rounded-lg px-3")
                    .style("color: var(--espresso); border-color: var(--border-hairline);")
                    .tooltip("Reset filters to All and reload documents")
                )

        def make_open_detail(doc_id: str) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                await open_doc_detail(doc_id)

            return _handler

        def make_quick_preview(doc_id: str, doc_title: str) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                await quick_preview_document(doc_id, doc_title)

            return _handler

        @ui.refreshable
        def render_docs_list() -> None:
            q = filters["q"]
            dt = filters["doc_type"]
            st_f = filters["status"]
            rows = [
                d
                for d in state.get("documents") or []
                if (dt == "all" or d.get("doc_type") == dt)
                and (st_f == "all" or d.get("status") == st_f)
                and (
                    not q
                    or q in str(d.get("title", "")).lower()
                    or q in str(d.get("department_name", "")).lower()
                )
            ]
            if not rows:
                ui.label("No accessible documents match your filter.").classes(
                    "text-sm"
                ).style("color: var(--sand);")
                return
            action_width = "w-48"
            ui.label(f"Showing {len(rows)} document(s)").classes(
                "text-xs rag-tabular mb-2"
            ).style("color: var(--sand);")
            with ui.row().classes(
                "w-full px-3 py-2.5 rounded-t-lg text-[11px] font-bold uppercase "
                "tracking-wider no-wrap"
            ).style(
                "background-color: var(--surface-subtle); "
                "color: var(--sand); "
                "border-bottom: 1px solid var(--border-hairline);"
            ):
                ui.label("Title").classes("flex-1 min-w-[200px]")
                ui.label("Department").classes("w-52")
                ui.label("Type").classes("w-28 text-center")
                ui.label("Status").classes("w-24 text-center")
                ui.label("Action").classes(f"{action_width} text-right")
            for doc in rows:
                doc_id = str(doc["id"])
                doc_title = str(doc.get("title", ""))
                st = str(doc.get("status", ""))
                st_style = (
                    "background-color: var(--color-approved-bg); color: var(--color-approved-text);"
                    if st == "approved"
                    else (
                        "background-color: var(--color-pending-bg); color: var(--color-pending-text);"
                        if st == "pending"
                        else "background-color: var(--surface-subtle); color: var(--sand);"
                    )
                )
                with ui.row().classes(
                    "w-full px-3 py-2.5 items-center no-wrap"
                ).style("border-bottom: 1px solid var(--border-hairline);"):
                    with ui.column().classes("flex-1 min-w-[200px] gap-0"):
                        ui.label(doc_title).classes("text-sm font-medium").style(
                            "color: var(--espresso);"
                        )
                        if doc.get("scope_key"):
                            ui.label(f"scope: {doc['scope_key']}").classes(
                                "text-[10px] rag-mono"
                            ).style("color: var(--bronze);")
                    ui.label(str(doc.get("department_name", ""))).classes(
                        "w-52 text-xs"
                    ).style("color: var(--walnut);")
                    with ui.row().classes("w-28 justify-center"):
                        ui.label(str(doc.get("doc_type", ""))).classes(
                            "text-[10px] font-semibold px-2 py-0.5 rounded-full rag-mono"
                        ).style(
                            "background-color: var(--bronze-soft); color: var(--bronze); "
                            "border: 1px solid rgba(181, 116, 0, 0.25);"
                        )
                    with ui.row().classes("w-24 justify-center"):
                        ui.label(st).classes("rag-status-pill").style(st_style)
                    with ui.row().classes(f"{action_width} justify-end gap-1.5 no-wrap"):
                        ui.button(
                            "Preview",
                            icon="visibility",
                            on_click=make_quick_preview(doc_id, doc_title),
                        ).props("dense outline size=sm no-caps").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: var(--espresso); border-color: var(--border-hairline);"
                        )
                        ui.button(
                            "Open",
                            icon="open_in_new",
                            on_click=make_open_detail(doc_id),
                        ).props("dense outline size=sm no-caps").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: var(--bronze); border-color: rgba(181, 116, 0, 0.42);"
                        )

        render_docs_list()