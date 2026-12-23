from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import ui

from app.ui.api_client import api_request
from app.ui.pages.content_admin_helpers import (
    FEEDBACK_TYPE_OPTIONS,
    bounce_if_unauthorized,
    format_timestamp,
)
from app.ui.pages.workspace_helpers import build_feedback_department_options
from app.ui.session_ui import get_ui_token


def build_feedback_panel(
    session: dict[str, Any],
    state: dict[str, Any],
    reload_feedback: Callable[[], Awaitable[None]],
    on_stats_changed: Callable[[], None],
) -> None:
    """Render employee feedback submission form and personal status tracker."""
    dept_opts = build_feedback_department_options(session)
    default_dept = str(session.get("department_id") or "") or (next(iter(dept_opts), ""))

    with ui.card().classes("w-full p-6 rag-card gap-3"):
        with ui.column().classes("gap-0.5"):
            ui.label("Submit Feedback or Correction").classes("text-xl font-bold").style(
                "color: var(--color-text-primary);"
            )
            ui.label(
                "Notes start as Pending and are reviewed by your Content Admin. "
                "Pick either a readable document or a department."
            ).classes("text-xs").style("color: var(--color-text-secondary);")

        with ui.row().classes("w-full gap-3 wrap items-center"):
            fb_type = (
                ui.select(options=FEEDBACK_TYPE_OPTIONS, value="field_observation", label="Type")
                .props("outlined dense")
                .classes("w-48")
            )
            doc_opts = {
                "": "No specific document",
                **{
                    str(d["id"]): f"{d['title']} ({d['department_name']})"
                    for d in state.get("documents") or []
                },
            }
            fb_doc = (
                ui.select(
                    options=doc_opts,
                    value="",
                    label="Linked Document (optional)",
                    with_input=True,
                )
                .props("outlined dense")
                .classes("flex-1 min-w-[240px]")
            )
            fb_dept = (
                ui.select(
                    options=dept_opts,
                    value=default_dept or None,
                    label="Target Department",
                )
                .props("outlined dense")
                .classes("w-64")
            )
            fb_ttl = (
                ui.number(label="Expires (days)", value=30, min=1, max=365)
                .props("outlined dense")
                .classes("w-32")
            )

        fb_content = (
            ui.textarea(placeholder="Observation / Correction Details (min 3 characters)")
            .props("outlined dense rows=3")
            .classes("w-full")
        )

        async def submit_fb() -> None:
            text = (fb_content.value or "").strip()
            if len(text) < 3:
                ui.notify("Enter at least 3 characters of feedback.", type="warning")
                return
            payload: dict[str, Any] = {
                "content": text,
                "feedback_type": str(fb_type.value or "field_observation"),
                "expires_in_days": int(fb_ttl.value or 30),
            }
            if fb_doc.value:
                payload["document_id"] = str(fb_doc.value)
            elif fb_dept.value:
                payload["department_id"] = str(fb_dept.value)
            else:
                ui.notify("Select either a document or a department.", type="warning")
                return

            send_btn.disable()
            try:
                res = await api_request("POST", "/api/feedback", token=get_ui_token(), json=payload)
            finally:
                send_btn.enable()
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            fb_content.value = ""
            ui.notify("Feedback submitted for Content Admin review.", type="positive")
            await reload_feedback()
            on_stats_changed()
            render_my_stats.refresh()
            render_my_feedback.refresh()

        send_btn = (
            ui.button("Submit Feedback", icon="send", on_click=submit_fb)
            .props("unelevated")
            .classes("text-white font-semibold px-5 rounded-lg")
            .style("background-color: var(--color-purple-dark);")
        )

    with ui.card().classes("w-full p-6 rag-card gap-3"):
        with ui.row().classes("w-full items-center justify-between wrap gap-2"):
            ui.label("My Submitted Feedback").classes("text-xl font-bold").style(
                "color: var(--color-text-primary);"
            )

            async def refresh_all() -> None:
                await reload_feedback()
                on_stats_changed()
                render_my_stats.refresh()
                render_my_feedback.refresh()

            ui.button("Refresh", icon="refresh", on_click=refresh_all).props(
                "outline dense"
            ).classes("px-3 rounded-lg").style(
                "border-color: var(--color-purple); color: var(--color-purple);"
            )

        @ui.refreshable
        def render_my_stats() -> None:
            st = state.get("feedback_stats") or {}
            with ui.row().classes("gap-2 wrap"):
                ui.label(f"Total: {st.get('total', 0)}").classes("rag-status-pill text-white").style(
                    "background-color: #1D4ED8;"
                )
                ui.label(f"Pending: {st.get('pending', 0)}").classes(
                    "rag-status-pill text-white"
                ).style("background-color: #D97706;")
                ui.label(f"Approved: {st.get('approved', 0)}").classes(
                    "rag-status-pill text-white"
                ).style("background-color: #166534;")
                ui.label(f"Denied: {st.get('denied', 0)}").classes("rag-status-pill text-white").style(
                    "background-color: #B91C1C;"
                )

        render_my_stats()

        @ui.refreshable
        def render_my_feedback() -> None:
            items: list[dict[str, Any]] = state.get("feedback_items") or []
            if not items:
                ui.label("You have not submitted any feedback yet.").classes("text-sm").style(
                    "color: var(--color-text-secondary);"
                )
                return
            for item in items:
                st = str(item.get("status", "pending")).lower()
                chip_bg = (
                    "var(--color-approved-bg)"
                    if st == "approved"
                    else ("var(--color-pending-bg)" if st == "pending" else "var(--color-denied-bg)")
                )
                chip_fg = (
                    "var(--color-approved-text)"
                    if st == "approved"
                    else ("var(--color-pending-text)" if st == "pending" else "var(--color-denied-text)")
                )
                with (
                    ui.card()
                    .classes("w-full p-3.5 shadow-none rounded-xl bg-white gap-1")
                    .style("border: 1px solid var(--color-border);")
                ):
                    with ui.row().classes("items-center justify-between gap-2 wrap"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(st.title()).classes("rag-status-pill").style(
                                f"background-color: {chip_bg}; color: {chip_fg};"
                            )
                            ui.label(str(item.get("feedback_type", ""))).classes(
                                "rag-status-pill"
                            ).style(
                                "background-color: var(--color-info-bg); "
                                "color: var(--color-info-text);"
                            )
                            ui.label(str(item.get("department_name", ""))).classes("text-xs").style(
                                "color: var(--color-text-secondary);"
                            )
                        ui.label(format_timestamp(item.get("created_at"))).classes(
                            "text-[11px] font-mono"
                        ).style("color: var(--color-text-secondary);")
                    ui.label(str(item.get("content", ""))).classes("text-sm mt-1").style(
                        "color: var(--color-text-primary);"
                    )
                    if item.get("document_title"):
                        ui.label(f"Document: {item['document_title']}").classes("text-xs").style(
                            "color: var(--color-text-secondary);"
                        )
                    if item.get("review_notes"):
                        ui.label(
                            f"Admin note ({item.get('reviewed_by_code', '')}): {item['review_notes']}"
                        ).classes("text-xs text-teal-8 mt-1")

        render_my_feedback()