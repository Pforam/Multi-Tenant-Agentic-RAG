import base64
from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import ui

from app.ui.api_client import api_download_bytes, api_request
from app.ui.pages.content_admin_helpers import (
    DOC_TYPE_OPTIONS,
    FEEDBACK_TYPE_OPTIONS,
    bounce_if_unauthorized,
    format_file_size,
    format_timestamp,
)
from app.ui.pages.workspace_files import (
    _MAX_PREVIEW_BYTES,
    _MAX_TEXT_PREVIEW_CHARS,
    _cleanup_blob_js,
    _render_blob_js,
    _resolve_preview_kind,
)
from app.ui.session_ui import get_ui_token


def _status_pill_style(status: str) -> str:
    st = status.lower()
    if st == "approved":
        return (
            "background-color: var(--color-approved-bg); color: var(--color-approved-text); "
            "border: 1px solid rgba(22, 101, 52, 0.22);"
        )
    if st == "pending":
        return (
            "background-color: var(--color-pending-bg); color: var(--color-pending-text); "
            "border: 1px solid rgba(146, 64, 14, 0.25);"
        )
    if st in {"rejected", "denied"}:
        return (
            "background-color: var(--color-denied-bg); color: var(--color-denied-text); "
            "border: 1px solid rgba(153, 27, 27, 0.25);"
        )
    return (
        "background-color: var(--surface-subtle); color: var(--sand); "
        "border: 1px solid var(--border-hairline);"
    )


def build_documents_tab(
    state: dict[str, Any],
    refresh_kpis: Callable[[], None],
    reload_docs_data: Callable[[], Awaitable[None]],
) -> None:
    """Render pending approval queue, direct Content Admin upload, and revision manager."""
    filters: dict[str, str] = {"status": "all", "q": ""}
    staged_new: dict[str, Any] = {"name": "", "type": "", "bytes": b""}
    staged_rev: dict[str, Any] = {"name": "", "type": "", "bytes": b""}
    reject_ctx: dict[str, Any] = {"item": None, "err": ""}
    versions_ctx: dict[str, Any] = {"detail": None}
    preview_ctx: dict[str, Any] = {
        "seq": 0,
        "title": "",
        "subtitle": "",
        "loading": False,
        "error": "",
        "notice": "",
        "kind": "",
        "text": "",
        "truncated": False,
    }

    # --- Reject Revision Dialog (mandatory reason >= 3 chars) ---
    with (
        ui.dialog() as reject_dialog,
        ui.card().classes("w-full max-w-md p-6 gap-2.5 glass-warm rounded-[16px]"),
    ):
        ui.label("Reject Pending Revision").classes("text-lg font-bold").style(
            "color: var(--espresso);"
        )
        reject_reason_in = (
            ui.textarea(label="Rejection Reason (required, min 3 chars)")
            .props("outlined dense rows=3 bg-color=white")
            .classes("w-full")
        )

        @ui.refreshable
        def render_reject_err() -> None:
            if reject_ctx["err"]:
                ui.label(reject_ctx["err"]).classes("text-xs rounded-lg p-2.5 w-full").style(
                    "color: #8A3A32; background-color: #F9ECEA; "
                    "border: 1px solid rgba(138, 58, 50, 0.28);"
                )

        render_reject_err()

        async def confirm_reject() -> None:
            item = reject_ctx["item"]
            reason = (reject_reason_in.value or "").strip()
            if item is None:
                reject_dialog.close()
                return
            if len(reason) < 3:
                reject_ctx["err"] = "Provide at least 3 characters explaining the rejection."
                render_reject_err.refresh()
                return
            res = await api_request(
                "POST",
                f"/api/documents/{item['document_id']}/versions/{item['version_id']}/reject",
                token=get_ui_token(),
                json={"reason": reason},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                reject_ctx["err"] = res.detail
                render_reject_err.refresh()
                return
            reject_reason_in.value = ""
            reject_ctx["err"] = ""
            reject_dialog.close()
            ui.notify("Revision rejected.", type="positive")
            await reload_docs_data()
            refresh_kpis()
            render_pending_queue.refresh()
            render_docs_table.refresh()

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=reject_dialog.close).props("flat no-caps").style(
                "color: var(--sand);"
            )
            ui.button("Reject", icon="close", on_click=confirm_reject).props(
                "unelevated no-caps"
            ).classes("px-4 rounded-lg text-white font-semibold").style(
                "background-color: #8A3A32;"
            )

    # --- Inline Document Preview Dialog (for Pending Approval Queue) ---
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
            with preview_header:
                with ui.column().classes("gap-0.5 min-w-0 flex-1"):
                    ui.label(str(preview_ctx["title"] or "Document Preview")).classes(
                        "text-base font-bold truncate"
                    ).style("color: var(--espresso);")
                    if preview_ctx["subtitle"]:
                        ui.label(str(preview_ctx["subtitle"])).classes(
                            "text-xs truncate"
                        ).style("color: var(--sand);")
                ui.button(icon="close", on_click=preview_dialog.close).props(
                    "flat round dense"
                ).style("color: var(--sand);").tooltip("Close preview")

        def _render_preview_body() -> None:
            preview_body.clear()
            with preview_body:
                if preview_ctx["loading"]:
                    with ui.column().classes("w-full flex-1 items-center justify-center gap-2"):
                        ui.spinner(size="lg", color="primary")
                        ui.label("Loading preview...").classes("text-sm").style(
                            "color: var(--sand);"
                        )
                    return

                if preview_ctx["error"]:
                    with ui.column().classes("w-full flex-1 items-center justify-center gap-2 p-6"):
                        ui.icon("error_outline", size="lg").style("color: #8A3A32;")
                        ui.label(str(preview_ctx["error"])).classes(
                            "text-sm text-center max-w-md"
                        ).style("color: var(--walnut);")
                    return

                if preview_ctx["notice"]:
                    with ui.column().classes("w-full flex-1 items-center justify-center gap-2 p-6"):
                        ui.icon("visibility_off", size="lg").style("color: var(--sand);")
                        ui.label(str(preview_ctx["notice"])).classes(
                            "text-sm text-center max-w-md"
                        ).style("color: var(--walnut);")
                    return

                kind = str(preview_ctx["kind"])
                if kind in {"pdf", "image"}:
                    ui.element("div").classes(
                        "rag-preview-host w-full flex-1 min-h-0 flex "
                        "items-center justify-center overflow-auto rounded-lg p-2"
                    ).style("background-color: var(--surface-subtle);")
                    return

                if kind in {"text", "docx"}:
                    if preview_ctx["truncated"]:
                        ui.label(
                            "Showing the first part of a large file. Use Download to view the rest."
                        ).classes("w-full text-xs rounded px-3 py-1.5 mb-2 shrink-0").style(
                            "color: var(--color-pending-text); background-color: var(--color-pending-bg); "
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

    async def open_pending_preview(item: dict[str, Any]) -> None:
        ticket = int(preview_ctx["seq"]) + 1
        preview_ctx["seq"] = ticket
        filename = str(item.get("original_filename") or "document")
        kind, norm_mime = _resolve_preview_kind(str(item.get("mime_type") or ""), filename)
        preview_ctx.update(
            {
                "title": str(item.get("title") or filename),
                "subtitle": (
                    f"Rev {item.get('revision_number', 1)} · {filename} · "
                    f"{format_file_size(item.get('file_size_bytes'))}"
                ),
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
        ui.run_javascript(_cleanup_blob_js(ticket))
        preview_dialog.open()

        if kind == "unsupported":
            preview_ctx["loading"] = False
            preview_ctx["notice"] = "Inline preview isn't supported for this format. Use Download."
            _render_preview_body()
            return

        token = get_ui_token()
        if not token:
            preview_ctx["loading"] = False
            preview_ctx["error"] = "Session expired. Please sign in again."
            _render_preview_body()
            return

        doc_id = str(item["document_id"])
        ver_id = str(item["version_id"])

        if kind == "docx":
            res = await api_request(
                "GET",
                f"/api/documents/{doc_id}/chunks/preview",
                token=token,
                params={"version_id": ver_id},
            )
            if int(preview_ctx["seq"]) != ticket:
                return
            if bounce_if_unauthorized(res):
                preview_dialog.close()
                return
            if not res.ok or not isinstance(res.data, dict):
                preview_ctx["loading"] = False
                preview_ctx["error"] = res.detail or "Could not load document preview."
                _render_preview_body()
                return
            chunks = res.data.get("chunks") or []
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

        dl_res = await api_download_bytes(
            f"/api/documents/{doc_id}/preview",
            token=token,
            params={"version_id": ver_id},
        )
        if int(preview_ctx["seq"]) != ticket:
            return
        if bounce_if_unauthorized(dl_res):
            preview_dialog.close()
            return
        if not dl_res.ok:
            preview_ctx["loading"] = False
            preview_ctx["error"] = dl_res.detail or "Could not load file preview."
            _render_preview_body()
            return

        raw_bytes: bytes = dl_res.data
        if len(raw_bytes) > _MAX_PREVIEW_BYTES:
            preview_ctx["loading"] = False
            preview_ctx["notice"] = "This file is too large for inline preview. Use Download."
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

    # --- Document Versions / Actions Dialog ---
    with (
        ui.dialog() as versions_dialog,
        ui.card().classes("w-full max-w-3xl p-6 gap-2 glass-warm rounded-[16px]"),
    ):

        @ui.refreshable
        def render_versions_body() -> None:
            detail = versions_ctx["detail"]
            if not isinstance(detail, dict):
                return
            doc_id = str(detail["id"])
            ui.label(str(detail.get("title", ""))).classes("text-lg font-bold").style(
                "color: var(--espresso);"
            )
            ui.label(
                f"{detail.get('department_name', '')} · {detail.get('doc_type', '')} · "
                f"Current Rev {detail.get('current_revision_number', 1)} ({detail.get('status', '')})"
            ).classes("text-xs rag-tabular mb-3").style("color: var(--sand);")

            current_scope = str(detail.get("scope_key") or "")
            with ui.row().classes("w-full items-center gap-2 mb-3 wrap"):
                scope_in = (
                    ui.input(
                        label="Scope Key",
                        value=current_scope,
                        placeholder="e.g. policy:company_wide (leave blank to clear)",
                    )
                    .props("outlined dense bg-color=white")
                    .classes("w-80 rag-mono")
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
                    await reload_docs_data()
                    render_docs_table.refresh()
                    render_pending_queue.refresh()

                save_scope_btn = (
                    ui.button("Save Scope", icon="save", on_click=save_scope)
                    .props("dense unelevated no-caps")
                    .classes("px-3 rounded-lg text-white font-semibold")
                    .style("background-color: var(--espresso);")
                )
            def make_dl(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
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

                return _handler

            def make_index(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    res = await api_request(
                        "POST",
                        f"/api/documents/{doc_id}/index",
                        token=get_ui_token(),
                        params={"version_id": ver["id"]},
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    info = res.data or {}
                    ui.notify(
                        f"Index status: {info.get('status')} ({info.get('indexed_chunks')} chunks).",
                        type="positive",
                    )

                return _handler

            def make_restore(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    res = await api_request(
                        "POST",
                        f"/api/documents/{doc_id}/versions/{ver['id']}/restore",
                        token=get_ui_token(),
                        json={"reason": "Restored via Content Admin Studio"},
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    ui.notify(f"Restored revision {ver['revision_number']}.", type="positive")
                    await reload_doc_detail(doc_id)
                    await reload_docs_data()
                    refresh_kpis()
                    render_pending_queue.refresh()
                    render_docs_table.refresh()

                return _handler

            def make_deactivate(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    res = await api_request(
                        "POST",
                        f"/api/documents/{doc_id}/versions/{ver['id']}/deactivate",
                        token=get_ui_token(),
                        json={"reason": "Deactivated via Content Admin Studio"},
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    ui.notify(f"Deactivated revision {ver['revision_number']}.", type="positive")
                    await reload_doc_detail(doc_id)
                    await reload_docs_data()
                    refresh_kpis()
                    render_pending_queue.refresh()
                    render_docs_table.refresh()

                return _handler

            for ver in detail.get("versions") or []:
                st = str(ver.get("approval_status", ""))
                with ui.row().classes(
                    "w-full px-3 py-2.5 rounded-xl mb-2 items-center gap-3 wrap"
                ).style(
                    "background-color: #FFFFFF; border: 1px solid var(--border-hairline);"
                ):
                    with ui.column().classes("flex-1 min-w-[200px] gap-0"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(f"Rev {ver.get('revision_number')}").classes(
                                "text-sm font-bold rag-tabular"
                            ).style("color: var(--espresso);")
                            ui.label(st).classes("rag-status-pill").style(_status_pill_style(st))
                            ui.label(format_file_size(ver.get("file_size_bytes"))).classes(
                                "text-xs rag-tabular"
                            ).style("color: var(--sand);")
                        ui.label(str(ver.get("original_filename", ""))).classes(
                            "text-xs rag-mono"
                        ).style("color: var(--walnut);")
                        if ver.get("change_notes"):
                            ui.label(str(ver["change_notes"])).classes("text-[11px]").style(
                                "color: var(--sand);"
                            )
                    def make_preview(ver: dict[str, Any]) -> Callable[[], Awaitable[None]]:
                        async def _handler() -> None:
                            await open_pending_preview(
                            {
                                "document_id": doc_id,
                                "version_id": str(ver["id"]),
                                "title": detail.get("title"),
                                "revision_number": ver.get("revision_number"),
                                "original_filename": ver.get("original_filename"),
                                "mime_type": ver.get("mime_type"),
                                "file_size_bytes": ver.get("file_size_bytes"),
                            }
                        )

                        return _handler

                with ui.row().classes("gap-1.5 wrap"):
                    ui.button("Preview", icon="visibility", on_click=make_preview(ver)).props(
                        "dense outline no-caps size=sm"
                    ).classes("rounded-lg px-2.5").style(
                        "color: var(--bronze); border-color: rgba(181, 116, 0, 0.42);"
                    )
                    ui.button("Download", icon="download", on_click=make_dl(ver)).props(
                        "dense outline no-caps size=sm"
                    ).classes("rounded-lg px-2.5").style(
                        "color: var(--espresso); border-color: var(--border-hairline);"
                    )
                    if st == "approved":
                        ui.button("Re-Index", icon="bolt", on_click=make_index(ver)).props(
                            "dense outline no-caps size=sm"
                        ).classes("rounded-lg px-2.5").style(
                            "color: var(--bronze); border-color: rgba(181, 116, 0, 0.42);"
                        )
                        ui.button("Deactivate", icon="block", on_click=make_deactivate(ver)).props(
                            "dense outline no-caps size=sm"
                        ).classes("rounded-lg px-2.5").style(
                            "color: #8A3A32; border-color: rgba(138, 58, 50, 0.35);"
                        )
                    if st == "superseded":
                        ui.button("Restore", icon="restore", on_click=make_restore(ver)).props(
                            "dense outline no-caps size=sm"
                        ).classes("rounded-lg px-2.5").style(
                            "color: var(--color-pending-text); border-color: rgba(146, 64, 14, 0.42);"
                        )

            ui.separator().classes("my-3").style("background-color: var(--border-hairline);")
            ui.label("Upload New Revision (auto-approved & indexed)").classes(
                "text-xs font-bold uppercase tracking-wider mb-2"
            ).style("color: var(--sand);")
            rev_notes_in = (
                ui.input(label="Change Notes (optional)")
                .props("outlined dense bg-color=white")
                .classes("w-full mb-2")
            )
            rev_label = ui.label("No file selected yet.").classes("text-xs mb-1").style(
                "color: var(--sand);"
            )

            def on_rev_file(e: Any) -> None:
                staged_rev["name"] = str(e.name)
                staged_rev["type"] = str(e.type or "")
                staged_rev["bytes"] = e.content.read()
                rev_label.text = f"Staged: {e.name} ({format_file_size(len(staged_rev['bytes']))})"

            rev_upload_widget = ui.upload(
                on_upload=on_rev_file,
                auto_upload=True,
                max_files=1,
                max_file_size=50 * 1024 * 1024,
                label="Choose revision file",
            ).classes("w-full mb-2")

            async def submit_revision() -> None:
                if not staged_rev["bytes"]:
                    ui.notify("Select a file first.", type="warning")
                    return
                res = await api_request(
                    "POST",
                    f"/api/documents/{doc_id}/revisions",
                    token=get_ui_token(),
                    data={"change_notes": (rev_notes_in.value or "").strip()},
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
                staged_rev["name"] = ""
                staged_rev["type"] = ""
                rev_upload_widget.reset()
                ui.notify("New revision uploaded, approved, and indexed.", type="positive")
                await reload_doc_detail(doc_id)
                await reload_docs_data()
                refresh_kpis()
                render_docs_table.refresh()

            ui.button("Publish Revision", icon="upload", on_click=submit_revision).props(
                "dense unelevated no-caps"
            ).classes("px-3.5 rounded-lg text-white font-semibold").style(
                "background-color: var(--bronze);"
            )

        render_versions_body()
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Close", on_click=versions_dialog.close).props("flat no-caps").style(
                "color: var(--sand);"
            )

    async def reload_doc_detail(doc_id: str) -> None:
        res = await api_request("GET", f"/api/documents/{doc_id}", token=get_ui_token())
        if bounce_if_unauthorized(res):
            return
        if res.ok and isinstance(res.data, dict):
            versions_ctx["detail"] = res.data
            render_versions_body.refresh()

    # --- Pending Queue Card ---
    with ui.card().classes("w-full p-5 rag-card"):
        with ui.row().classes("w-full items-center justify-between mb-3"):
            with ui.column().classes("gap-0"):
                ui.label("Pending Approval Queue").classes("text-base font-bold").style(
                    "color: var(--espresso);"
                )
                ui.label(
                    "Approving a revision supersedes prior versions and indexes it automatically."
                ).classes("text-xs").style("color: var(--sand);")

            async def refresh_docs() -> None:
                await reload_docs_data()
                refresh_kpis()
                render_pending_queue.refresh()
                render_docs_table.refresh()

            ui.button("Refresh", icon="refresh", on_click=refresh_docs).props(
                "outline dense no-caps"
            ).classes("rounded-lg px-3").style(
                "color: var(--espresso); border-color: var(--border-hairline);"
            )

        def make_approve_pending(item: dict[str, Any]) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                res = await api_request(
                    "POST",
                    f"/api/documents/{item['document_id']}/versions/{item['version_id']}/approve",
                    token=get_ui_token(),
                    json={"reason": "Approved via Content Admin Studio"},
                    timeout=90.0,
                )
                if bounce_if_unauthorized(res):
                    return
                if not res.ok:
                    ui.notify(res.detail, type="negative")
                    return
                info = res.data or {}
                ui.notify(
                    f"Approved {item['title']} (rev {item['revision_number']}, "
                    f"index={info.get('index_status')}).",
                    type="positive",
                )
                await reload_docs_data()
                refresh_kpis()
                render_pending_queue.refresh()
                render_docs_table.refresh()

            return _handler

        def make_open_reject(item: dict[str, Any]) -> Callable[[], None]:
            def _handler() -> None:
                reject_ctx["item"] = item
                reject_ctx["err"] = ""
                reject_reason_in.value = ""
                render_reject_err.refresh()
                reject_dialog.open()

            return _handler

        def make_preview_pending(item: dict[str, Any]) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                await open_pending_preview(item)

            return _handler

        def make_dl_pending(item: dict[str, Any]) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                token = get_ui_token()
                if not token:
                    return
                res = await api_download_bytes(
                    f"/api/documents/{item['document_id']}/download",
                    token=token,
                    params={"version_id": item["version_id"]},
                )
                if bounce_if_unauthorized(res):
                    return
                if not res.ok:
                    ui.notify(res.detail, type="negative")
                    return
                ui.download(res.data, str(item.get("original_filename", "pending.bin")))

            return _handler

        @ui.refreshable
        def render_pending_queue() -> None:
            pending: list[dict[str, Any]] = state["pending_revisions"]
            if not pending:
                ui.label("Queue is clear — no pending documents or revisions.").classes(
                    "text-sm py-2"
                ).style("color: var(--sand);")
                return
            for item in pending:
                with ui.row().classes(
                    "w-full p-3 rounded-xl mb-2 items-center gap-3 wrap"
                ).style(
                    "background-color: #FBF2E6; border: 1px solid rgba(140, 90, 43, 0.28);"
                ):
                    with ui.column().classes("flex-1 min-w-[240px] gap-0"):
                        ui.label(
                            f"{item.get('title', '')} — Rev {item.get('revision_number')}"
                        ).classes("text-sm font-semibold").style("color: var(--espresso);")
                        ui.label(
                            f"{item.get('department_name', '')} · {item.get('doc_type', '')} · "
                            f"{item.get('original_filename', '')} "
                            f"({format_file_size(item.get('file_size_bytes'))})"
                        ).classes("text-xs rag-tabular").style("color: var(--walnut);")
                        if item.get("change_notes"):
                            ui.label(f"Notes: {item['change_notes']}").classes("text-xs").style(
                                "color: var(--sand);"
                            )
                    with ui.row().classes("gap-2 no-wrap"):
                        ui.button(
                            "Preview",
                            icon="visibility",
                            on_click=make_preview_pending(item),
                        ).props("dense outline no-caps size=sm").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: var(--bronze); border-color: rgba(154, 107, 67, 0.42);"
                        )
                        ui.button(
                            "Download",
                            icon="download",
                            on_click=make_dl_pending(item),
                        ).props("dense outline no-caps size=sm").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: var(--espresso); border-color: rgba(44, 33, 25, 0.25);"
                        )
                        ui.button(
                            "Approve",
                            icon="check",
                            on_click=make_approve_pending(item),
                        ).props("dense unelevated no-caps size=sm").classes(
                            "rounded-lg px-3 text-white font-semibold"
                        ).style("background-color: #3F5E45;")
                        ui.button(
                            "Reject",
                            icon="close",
                            on_click=make_open_reject(item),
                        ).props("dense outline no-caps size=sm").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: #8A3A32; border-color: rgba(138, 58, 50, 0.35);"
                        )

        render_pending_queue()

    # --- Direct Upload Card (collapsible) ---
    with ui.expansion("Upload New Document (Auto-Approved)", icon="upload_file").classes(
        "w-full rag-card"
    ):
        dept_opts = {
            str(d["id"]): str(d["name"]) for d in state["departments"] if d.get("is_active")
        }
        with ui.row().classes("w-full gap-3 wrap"):
            up_title = (
                ui.input(label="Document Title")
                .props("outlined dense bg-color=white")
                .classes("flex-1 min-w-[220px]")
            )
            up_dept = (
                ui.select(options=dept_opts, label="Department")
                .props("outlined dense bg-color=white")
                .classes("w-60")
            )
            up_type = (
                ui.select(options=DOC_TYPE_OPTIONS, value="sop", label="Doc Type")
                .props("outlined dense bg-color=white")
                .classes("w-40")
            )
            up_scope = (
                ui.input(
                    label="Scope Key (optional)",
                    placeholder="e.g. policy:company_wide or project:press-x200",
                )
                .props("outlined dense bg-color=white")
                .classes("w-64 rag-mono")
            )
        up_notes = (
            ui.input(label="Change Notes (optional)")
            .props("outlined dense bg-color=white")
            .classes("w-full my-2")
        )
        up_status_lbl = ui.label("No file selected yet.").classes("text-xs mb-1").style(
            "color: var(--sand);"
        )
        auto_idx_chk = ui.checkbox("Index immediately into pgvector after upload", value=True)

        def on_new_file(e: Any) -> None:
            staged_new["name"] = str(e.name)
            staged_new["type"] = str(e.type or "")
            staged_new["bytes"] = e.content.read()
            up_status_lbl.text = f"Staged: {e.name} ({format_file_size(len(staged_new['bytes']))})"

        new_upload_widget = ui.upload(
            on_upload=on_new_file,
            auto_upload=True,
            max_files=1,
            max_file_size=50 * 1024 * 1024,
            label="Drop or select file (PDF, DOCX, XLSX, CSV, TXT, MD, PNG, JPG, WEBP)",
        ).classes("w-full mb-3")

        async def submit_new_doc() -> None:
            title = (up_title.value or "").strip()
            if len(title) < 2 or not up_dept.value or not staged_new["bytes"]:
                ui.notify("Enter a title, choose a department, and select a file.", type="negative")
                return
            form_data: dict[str, Any] = {
                "title": title,
                "doc_type": str(up_type.value or "other"),
                "department_id": up_dept.value,
            }
            if (up_scope.value or "").strip():
                form_data["scope_key"] = str(up_scope.value).strip().lower()
            if (up_notes.value or "").strip():
                form_data["change_notes"] = str(up_notes.value).strip()

            up_btn.disable()
            try:
                res = await api_request(
                    "POST",
                    "/api/documents/upload",
                    token=get_ui_token(),
                    data=form_data,
                    files={"file": (staged_new["name"], staged_new["bytes"], staged_new["type"])},
                    timeout=90.0,
                )
                if bounce_if_unauthorized(res):
                    return
                if not res.ok or not isinstance(res.data, dict):
                    ui.notify(res.detail, type="negative")
                    return

                doc_id = str(res.data["document"]["id"])
                if auto_idx_chk.value:
                    idx_res = await api_request(
                        "POST",
                        f"/api/documents/{doc_id}/index",
                        token=get_ui_token(),
                        timeout=90.0,
                    )
                    if idx_res.ok and isinstance(idx_res.data, dict):
                        ui.notify(
                            f"Uploaded & indexed ({idx_res.data.get('indexed_chunks')} chunks).",
                            type="positive",
                        )
                    else:
                        ui.notify(f"Uploaded, but indexing failed: {idx_res.detail}", type="warning")
                else:
                    ui.notify("Document uploaded as approved.", type="positive")
            finally:
                up_btn.enable()

            up_title.value = ""
            up_scope.value = ""
            up_notes.value = ""
            staged_new["bytes"] = b""
            staged_new["name"] = ""
            staged_new["type"] = ""
            up_status_lbl.text = "No file selected yet."
            new_upload_widget.reset()
            await reload_docs_data()
            refresh_kpis()
            render_docs_table.refresh()

        up_btn = (
            ui.button("Upload Document", icon="cloud_upload", on_click=submit_new_doc)
            .props("dense unelevated no-caps")
            .classes("px-3.5 rounded-lg text-white font-semibold")
            .style("background-color: var(--espresso);")
        )

    # --- All Documents Catalog ---
    with ui.card().classes("w-full p-5 rag-card"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            ui.label("Organization Documents").classes("text-base font-bold").style(
                "color: var(--espresso);"
            )
            with ui.row().classes("gap-2 wrap"):

                def on_doc_q(e: Any) -> None:
                    filters["q"] = str(e.value or "").strip().lower()
                    render_docs_table.refresh()

                def on_doc_status(e: Any) -> None:
                    filters["status"] = str(e.value or "all")
                    render_docs_table.refresh()

                ui.input(placeholder="Search title or dept...", on_change=on_doc_q).props(
                    "outlined dense clearable bg-color=white"
                ).classes("w-56")
                ui.select(
                    options={
                        "all": "All Statuses",
                        "approved": "Approved",
                        "pending": "Pending",
                        "rejected": "Rejected",
                    },
                    value="all",
                    on_change=on_doc_status,
                ).props("outlined dense bg-color=white").classes("w-36")

        def make_open_versions(doc_id: str) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                await reload_doc_detail(doc_id)
                if versions_ctx["detail"] is not None:
                    staged_rev["bytes"] = b""
                    versions_dialog.open()

            return _handler

        @ui.refreshable
        def render_docs_table() -> None:
            q = filters["q"]
            sf = filters["status"]
            rows = [
                d
                for d in state["documents"]
                if (sf == "all" or d.get("status") == sf)
                and (
                    not q
                    or q in str(d.get("title", "")).lower()
                    or q in str(d.get("department_name", "")).lower()
                )
            ]
            if not rows:
                ui.label("No documents match the current filter.").classes("text-sm").style(
                    "color: var(--sand);"
                )
                return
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
                ui.label("Department").classes("w-56")
                ui.label("Type").classes("w-28 text-center")
                ui.label("Status").classes("w-24 text-center")
                ui.label("Rev").classes("w-14 text-center")
                ui.label("Action").classes("w-36 text-right")
            for doc in rows:
                st = str(doc.get("status", ""))
                with ui.row().classes(
                    "w-full px-3 py-2.5 items-center no-wrap"
                ).style("border-bottom: 1px solid var(--border-hairline);"):
                    with ui.column().classes("flex-1 min-w-[200px] gap-0"):
                        ui.label(str(doc.get("title", ""))).classes(
                            "text-sm font-medium"
                        ).style("color: var(--espresso);")
                        if doc.get("scope_key"):
                            ui.label(f"scope: {doc['scope_key']}").classes(
                                "text-[10px] rag-mono"
                            ).style("color: var(--bronze);")
                    ui.label(str(doc.get("department_name", ""))).classes("w-56 text-xs").style(
                        "color: var(--walnut);"
                    )
                    with ui.row().classes("w-28 justify-center"):
                        ui.label(str(doc.get("doc_type", ""))).classes(
                            "text-[10px] font-semibold px-2 py-0.5 rounded-full rag-mono"
                        ).style(
                            "background-color: var(--bronze-soft); color: var(--bronze); "
                            "border: 1px solid rgba(181, 116, 0, 0.25);"
                        )
                    with ui.row().classes("w-24 justify-center"):
                        ui.label(st).classes("rag-status-pill").style(_status_pill_style(st))
                    ui.label(f"v{doc.get('current_revision_number', 1)}").classes(
                        "w-14 text-center text-xs rag-mono"
                    ).style("color: var(--walnut);")
                    with ui.row().classes("w-36 justify-end"):
                        ui.button(
                            "Edits & Versions",
                            icon="history",
                            on_click=make_open_versions(str(doc["id"])),
                        ).props("dense outline no-caps size=sm").classes(
                            "rounded-lg px-2.5"
                        ).style(
                            "color: var(--espresso); border-color: rgba(44, 33, 25, 0.25);"
                        )

        render_docs_table()


def build_feedback_tab(
    state: dict[str, Any],
    refresh_kpis: Callable[[], None],
    reload_feedback_data: Callable[[], Awaitable[None]],
) -> None:
    """Render Content Admin feedback queue, stats, approve/deny dialog, and delete."""
    filters: dict[str, Any] = {"status": "all", "type": "all", "include_expired": False}
    review_ctx: dict[str, Any] = {"item": None, "decision": "approved", "err": ""}

    with (
        ui.dialog() as review_dialog,
        ui.card().classes("w-full max-w-md p-6 gap-2 glass-warm rounded-[16px]"),
    ):

        @ui.refreshable
        def render_review_head() -> None:
            decision = review_ctx["decision"]
            ui.label(
                "Approve Feedback" if decision == "approved" else "Deny Feedback"
            ).classes("text-lg font-bold").style("color: var(--espresso);")
            item = review_ctx["item"]
            if item:
                ui.label(str(item.get("content", ""))).classes(
                    "text-xs rounded-lg p-2.5 w-full mt-1"
                ).style(
                    "color: var(--walnut); background-color: #FFFFFF; "
                    "border: 1px solid var(--border-hairline);"
                )

        render_review_head()
        notes_in = (
            ui.textarea(label="Review Notes (required when denying, min 3 chars)")
            .props("outlined dense rows=3 bg-color=white")
            .classes("w-full mt-2")
        )

        @ui.refreshable
        def render_review_err() -> None:
            if review_ctx["err"]:
                ui.label(review_ctx["err"]).classes("text-xs rounded-lg p-2 w-full").style(
                    "color: var(--color-denied-text); background-color: var(--color-denied-bg); "
                    "border: 1px solid rgba(153, 27, 27, 0.28);"
                )

        render_review_err()

        async def submit_review() -> None:
            item = review_ctx["item"]
            decision = review_ctx["decision"]
            notes = (notes_in.value or "").strip()
            if item is None:
                review_dialog.close()
                return
            if decision == "denied" and len(notes) < 3:
                review_ctx["err"] = "Review notes (at least 3 chars) are required when denying."
                render_review_err.refresh()
                return
            res = await api_request(
                "PATCH",
                f"/api/feedback/{item['id']}/review",
                token=get_ui_token(),
                json={"decision": decision, "review_notes": notes or None},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                review_ctx["err"] = res.detail
                render_review_err.refresh()
                return
            notes_in.value = ""
            review_ctx["err"] = ""
            review_dialog.close()
            ui.notify(f"Feedback marked {decision}.", type="positive")
            await reload_feedback_data()
            refresh_kpis()
            render_fb_stats.refresh()
            render_fb_list.refresh()

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=review_dialog.close).props("flat no-caps").style(
                "color: var(--sand);"
            )
            ui.button("Confirm", icon="check", on_click=submit_review).props(
                "unelevated no-caps"
            ).classes("px-4 rounded-lg text-white font-semibold").style(
                "background-color: var(--espresso);"
            )

    with ui.card().classes("w-full p-5 rag-card"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            with ui.column().classes("gap-0.5"):
                ui.label("Feedback Moderation Queue").classes("text-base font-bold").style(
                    "color: var(--espresso);"
                )
                ui.label(
                    "Pending feedback is automatically discarded after 30 days if not reviewed."
                ).classes("text-xs").style("color: var(--sand);")
            with ui.row().classes("items-center gap-3 wrap"):

                def on_fb_status(e: Any) -> None:
                    filters["status"] = str(e.value or "all")
                    render_fb_list.refresh()

                def on_fb_type(e: Any) -> None:
                    filters["type"] = str(e.value or "all")
                    render_fb_list.refresh()

                async def on_exp_change(e: Any) -> None:
                    filters["include_expired"] = bool(e.value)
                    await refresh_feedback()

                async def refresh_feedback() -> None:
                    state["include_expired_fb"] = filters["include_expired"]
                    await reload_feedback_data()
                    refresh_kpis()
                    render_fb_stats.refresh()
                    render_fb_list.refresh()

                ui.select(
                    options={
                        "all": "All",
                        "pending": "Pending",
                        "approved": "Approved",
                        "denied": "Denied",
                    },
                    value="all",
                    on_change=on_fb_status,
                ).props("outlined dense bg-color=white").classes("w-32")
                ui.select(
                    options={"all": "All Types", **{t: t for t in FEEDBACK_TYPE_OPTIONS}},
                    value="all",
                    on_change=on_fb_type,
                ).props("outlined dense bg-color=white").classes("w-44")
                ui.checkbox("Include expired", value=False, on_change=on_exp_change)
                ui.button("Refresh", icon="refresh", on_click=refresh_feedback).props(
                    "outline dense no-caps"
                ).classes("rounded-lg px-3").style(
                    "color: var(--espresso); border-color: rgba(44, 33, 25, 0.25);"
                )

        @ui.refreshable
        def render_fb_stats() -> None:
            st = state.get("feedback_stats") or {}
            with ui.row().classes("gap-2 mb-4 wrap"):
                ui.label(f"Total: {st.get('total', 0)}").classes(
                    "rag-status-pill rag-tabular"
                ).style(
                    "background-color: #F5ECE3; color: var(--espresso); "
                    "border: 1px solid var(--border-hairline);"
                )
                ui.label(f"Pending: {st.get('pending', 0)}").classes(
                    "rag-status-pill rag-tabular"
                ).style(_status_pill_style("pending"))
                ui.label(f"Approved: {st.get('approved', 0)}").classes(
                    "rag-status-pill rag-tabular"
                ).style(_status_pill_style("approved"))
                ui.label(f"Denied: {st.get('denied', 0)}").classes(
                    "rag-status-pill rag-tabular"
                ).style(_status_pill_style("denied"))
                ui.label(f"Expired Pending: {st.get('expired_pending', 0)}").classes(
                    "rag-status-pill rag-tabular"
                ).style(_status_pill_style("expired"))

        render_fb_stats()

        def make_open_review(item: dict[str, Any], decision: str) -> Callable[[], None]:
            def _handler() -> None:
                review_ctx["item"] = item
                review_ctx["decision"] = decision
                review_ctx["err"] = ""
                notes_in.value = ""
                render_review_head.refresh()
                render_review_err.refresh()
                review_dialog.open()

            return _handler

        def make_delete_fb(fb_id: str) -> Callable[[], Awaitable[None]]:
            async def _handler() -> None:
                res = await api_request("DELETE", f"/api/feedback/{fb_id}", token=get_ui_token())
                if bounce_if_unauthorized(res):
                    return
                if not res.ok:
                    ui.notify(res.detail, type="negative")
                    return
                ui.notify("Feedback deleted.", type="positive")
                await reload_feedback_data()
                refresh_kpis()
                render_fb_stats.refresh()
                render_fb_list.refresh()

            return _handler

        @ui.refreshable
        def render_fb_list() -> None:
            sf = filters["status"]
            tf = filters["type"]
            items = [
                f
                for f in state["feedback_items"]
                if (sf == "all" or f.get("status") == sf)
                and (tf == "all" or f.get("feedback_type") == tf)
            ]
            if not items:
                ui.label("No feedback entries found for the selected filter.").classes(
                    "text-sm py-2"
                ).style("color: var(--sand);")
                return
            for item in items:
                st = str(item.get("status", ""))
                with ui.card().classes("w-full p-4 mb-2 rounded-xl shadow-none").style(
                    "background-color: #FFFFFF; border: 1px solid var(--border-hairline);"
                ):
                    with ui.row().classes("w-full items-center justify-between gap-2 wrap"):
                        with ui.row().classes("items-center gap-2 wrap"):
                            ui.label(st).classes("rag-status-pill").style(_status_pill_style(st))
                            ui.label(str(item.get("feedback_type", ""))).classes(
                                "text-[10px] font-semibold px-2 py-0.5 rounded-full rag-mono"
                            ).style(
                                "background-color: #F5ECE3; color: #9A6B43; "
                                "border: 1px solid rgba(154, 107, 67, 0.25);"
                            )
                            if item.get("is_expired"):
                                ui.label("expired").classes("rag-status-pill").style(
                                    _status_pill_style("expired")
                                )
                            ui.label(
                                f"{item.get('submitted_by_name', '')} "
                                f"({item.get('submitted_by_code', '')}) "
                                f"· {item.get('department_name', '')}"
                            ).classes("text-xs").style("color: var(--sand);")
                        with ui.row().classes("gap-1.5 no-wrap"):
                            if st == "pending":
                                ui.button(
                                    "Approve",
                                    icon="check",
                                    on_click=make_open_review(item, "approved"),
                                ).props("dense unelevated no-caps size=sm").classes(
                                    "rounded-lg px-2.5 text-white font-semibold"
                                ).style("background-color: var(--color-approved-text);")
                                ui.button(
                                    "Deny",
                                    icon="close",
                                    on_click=make_open_review(item, "denied"),
                                ).props("dense outline no-caps size=sm").classes(
                                    "rounded-lg px-2.5"
                                ).style(
                                    "color: #8A3A32; border-color: rgba(138, 58, 50, 0.35);"
                                )
                            ui.button(
                                icon="delete",
                                on_click=make_delete_fb(str(item["id"])),
                            ).props("flat dense round size=sm").style("color: #8A3A32;")
                    ui.label(str(item.get("content", ""))).classes("text-sm mt-2").style(
                        "color: var(--espresso);"
                    )
                    if item.get("document_title"):
                        ui.label(f"Document: {item['document_title']}").classes(
                            "text-xs mt-1"
                        ).style("color: var(--sand);")
                    if item.get("review_notes"):
                        ui.label(
                            f"Review ({item.get('reviewed_by_code', '')}): {item['review_notes']}"
                        ).classes("text-xs mt-1").style("color: #3F5E45;")

        render_fb_list()


def build_byok_tab(state: dict[str, Any]) -> None:
    """Render masked Claude API key status, update/rotate form, and clear action."""
    with (
        ui.dialog() as clear_dialog,
        ui.card().classes("w-full max-w-sm p-6 gap-2 glass-warm rounded-[16px]"),
    ):
        ui.label("Clear Stored API Key?").classes("text-lg font-bold").style(
            "color: var(--espresso);"
        )
        ui.label(
            "Removes this organization's encrypted Claude key. AI queries will stop working "
            "unless a server-level fallback key is configured."
        ).classes("text-xs mt-1 leading-relaxed").style("color: var(--walnut);")

        async def confirm_clear() -> None:
            clear_dialog.close()
            res = await api_request("DELETE", "/api/agent/config/api-key", token=get_ui_token())
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            state["byok_status"] = res.data
            ui.notify("Stored Claude API key cleared.", type="positive")
            render_byok_status.refresh()

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=clear_dialog.close).props("flat no-caps").style(
                "color: var(--sand);"
            )
            ui.button("Clear Key", icon="delete", on_click=confirm_clear).props(
                "unelevated no-caps"
            ).classes("px-4 rounded-lg text-white font-semibold").style(
                "background-color: #8A3A32;"
            )

    with ui.card().classes("w-full max-w-2xl p-6 rag-card"):
        ui.label("Organization Claude API Key").classes("text-lg font-bold").style(
            "color: var(--espresso);"
        )
        ui.label(
            "Keys are encrypted with Fernet at rest and masked in every response. Plaintext keys "
            "are never stored in logs or audit records."
        ).classes("text-xs mb-4").style("color: var(--sand);")

        @ui.refreshable
        def render_byok_status() -> None:
            st = state.get("byok_status") or {}
            configured = bool(st.get("configured"))
            fallback = bool(st.get("using_env_fallback"))
            label_text = "Configured" if configured else ("Env Fallback" if fallback else "Not Set")
            pill_key = "approved" if configured else ("pending" if fallback else "rejected")
            with ui.card().classes("w-full p-4 rounded-xl shadow-none mb-4").style(
                "background-color: var(--surface-subtle); "
                "border: 1px solid var(--border-hairline);"
            ):
                with ui.row().classes("items-center justify-between mb-2"):
                    ui.label("Current Key Status").classes("text-sm font-semibold").style(
                        "color: var(--espresso);"
                    )
                    ui.label(label_text).classes("rag-status-pill").style(
                        _status_pill_style(pill_key)
                    )
                with ui.column().classes("gap-1 text-xs rag-mono").style("color: var(--walnut);"):
                    ui.label(f"Key Hint: {st.get('key_hint') or '—'}")
                    ui.label(f"Last Updated: {format_timestamp(st.get('updated_at'))}")

        render_byok_status()

        api_key_in = (
            ui.input(
                label="New Anthropic Claude API Key",
                placeholder="sk-ant-...",
                password=True,
                password_toggle_button=True,
            )
            .props("outlined dense bg-color=white")
            .classes("w-full mb-3 rag-mono")
        )

        async def save_key() -> None:
            raw = (api_key_in.value or "").strip()
            if len(raw) < 16 or any(ch.isspace() for ch in raw):
                ui.notify("API key must be at least 16 characters with no spaces.", type="negative")
                return
            save_btn.disable()
            try:
                res = await api_request(
                    "PUT",
                    "/api/agent/config/api-key",
                    token=get_ui_token(),
                    json={"api_key": raw},
                )
            finally:
                save_btn.enable()
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            api_key_in.value = ""
            state["byok_status"] = res.data
            ui.notify("Claude API key encrypted and saved.", type="positive")
            render_byok_status.refresh()

        with ui.row().classes("gap-2 wrap"):
            save_btn = (
                ui.button("Save / Rotate Key", icon="key", on_click=save_key)
                .props("dense unelevated no-caps")
                .classes("px-3.5 rounded-lg text-white font-semibold")
                .style("background-color: var(--espresso);")
            )
            ui.button("Clear Stored Key", icon="delete", on_click=clear_dialog.open).props(
                "dense outline no-caps"
            ).classes("rounded-lg px-3").style(
                "color: #8A3A32; border-color: rgba(138, 58, 50, 0.35);"
            )