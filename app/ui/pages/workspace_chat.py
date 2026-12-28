from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from nicegui import ui

from app.ui.api_client import api_download_bytes, api_request
from app.ui.pages.content_admin_helpers import (
    DOC_TYPE_OPTIONS,
    bounce_if_unauthorized,
    format_timestamp,
)
from app.ui.pages.workspace_helpers import (
    build_feedback_department_options,
    can_user_download,
)
from app.ui.session_ui import get_ui_token

_INSUFFICIENT_PREFIX = "INSUFFICIENT_CONTEXT:"


def _format_display_answer(raw_answer: str) -> str:
    """Strip internal sentinel tags so refusals read politely in the UI."""
    cleaned = raw_answer.strip()
    if cleaned.startswith(_INSUFFICIENT_PREFIX):
        cleaned = cleaned[len(_INSUFFICIENT_PREFIX) :].lstrip()
    return cleaned


def _format_short_date(raw: Any) -> str:
    """Format ISO timestamps cleanly as '20 Dec 2026' for compact feedback cards."""
    if not raw:
        return ""
    text = str(raw).strip()
    try:
        dt = datetime.fromisoformat(text)
        return dt.strftime("%d %b %Y")
    except ValueError:
        return format_timestamp(raw)


def _status_style(status_value: str) -> tuple[str, str]:
    normalized = status_value.lower()
    if normalized == "approved":
        return "Approved", (
            "background-color: var(--color-approved-bg); color: var(--color-approved-text);"
        )
    if normalized == "denied":
        return "Denied", (
            "background-color: var(--color-denied-bg); color: var(--color-denied-text);"
        )
    return "Pending", (
        "background-color: var(--color-pending-bg); color: var(--color-pending-text);"
    )


def _sort_timestamp(item: dict[str, Any]) -> str:
    return str(item.get("created_at") or "")


def build_chat_panel(
    session: dict[str, Any],
    state: dict[str, Any],
    on_usage_updated: Callable[[dict[str, Any]], None] | None = None,
    on_new_feedback: Callable[[], None] | None = None,
) -> Callable[[], None]:
    """Render the viewport-locked Ask AI canvas with a fixed right-hand Feedback rail.

    Only the ongoing chat history and the inner feedback card list scroll; the prompt
    composer, Feedback header, filters, and status counters remain pinned on desktop.
    """
    allow_download = can_user_download(session)
    opts: dict[str, Any] = {
        "doc_type": "",
        "busy": False,
        "turns": [],
    }
    fb_filters: dict[str, str] = {
        "department": "",
        "status": "",
        "sort": "newest",
    }

    def make_download_citation(cite: dict[str, Any]) -> Callable[[], Awaitable[None]]:
        async def _handler() -> None:
            token = get_ui_token()
            if not token:
                return
            doc_id = cite.get("document_id")
            ver_id = cite.get("document_version_id")
            if not doc_id:
                return
            res = await api_download_bytes(
                f"/api/documents/{doc_id}/download",
                token=token,
                params={"version_id": ver_id} if ver_id else None,
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            safe_title = str(cite.get("title", "source")).replace(" ", "_")[:60]
            ui.download(res.data, f"{safe_title}_rev{cite.get('revision_number', 1)}")

        return _handler

    def _authorized_department_filter_options() -> dict[str, str]:
        dept_map = build_feedback_department_options(session)
        names = sorted(
            {
                *(str(name) for name in dept_map.values() if name),
                *(
                    str(item.get("department_name"))
                    for item in (state.get("feedback_items") or [])
                    if item.get("department_name")
                ),
            }
        )
        return {"": "All Depts", **{name: name for name in names}}

    with ui.row().classes(
        "w-full gap-5 items-stretch wrap lg:no-wrap flex-1 min-h-0 rag-chat-layout"
    ):
        # CENTER (~66%): Scrollable Conversation Area + Pinned Bottom Prompt Composer
        with ui.column().classes(
            "flex-1 min-w-[320px] min-h-0 gap-4 no-wrap rag-chat-column items-stretch"
        ):
            chat_scroll = ui.column().classes(
                "w-full items-stretch rag-scroll-pane rag-chat-scroll gap-4 pr-1 no-wrap"
            )

            def render_conversation() -> None:
                chat_scroll.clear()
                turns: list[dict[str, Any]] = opts["turns"]
                if not turns:
                    first_name = str(session.get("full_name") or "there").split()[0]
                    hour = datetime.now().hour
                    greeting = (
                        "Good morning"
                        if hour < 12
                        else ("Good afternoon" if hour < 17 else "Good evening")
                    )
                    dept = str(session.get("department_name") or "workspace")

                    with chat_scroll, ui.column().classes(
                        "w-full flex-1 items-center justify-center gap-4 py-10"
                    ):
                        ui.label(f"{greeting}, {first_name}").classes(
                            "text-4xl font-normal rag-serif text-center"
                        ).style("color: var(--espresso);")
                        ui.label(
                            f"Ask anything about {dept} SOPs, protocols, or policies."
                        ).classes("text-sm text-center").style("color: var(--sand);")
                    return

                with chat_scroll:
                    for turn in turns:
                        resp = turn["response"]
                        is_refusal = bool(resp.get("insufficient_context"))
                        display_text = _format_display_answer(str(resp.get("answer", "")))
                        cites = [] if is_refusal else (resp.get("citations") or [])

                        # Employee Question Bubble
                        with (
                            ui.row().classes("w-full justify-end shrink-0"),
                            ui.card()
                            .classes("px-4 py-2.5 shadow-none rounded-2xl max-w-[82%]")
                            .style(
                                "background-color: var(--color-purple); "
                                "color: #FFFFFF; border: none;"
                            ),
                        ):
                            ui.label(str(turn["question"])).classes(
                                "text-sm whitespace-pre-wrap text-white"
                            )

                        # Grounded Answer Card
                        answer_border = (
                            "border: 1px solid #F3D19E; background-color: #FFFBF4;"
                            if is_refusal
                            else "border: 1px solid var(--color-border); "
                            "background-color: var(--color-card-bg);"
                        )
                        with (
                            ui.row().classes("w-full justify-start shrink-0"),
                            ui.card()
                            .classes("w-full max-w-[92%] p-4 shadow-none rounded-2xl")
                            .style(answer_border),
                        ):
                            ui.label(display_text).classes(
                                "text-sm whitespace-pre-wrap"
                            ).style("color: var(--color-text-primary);")

                            if cites:
                                ui.separator().classes("my-3")
                                ui.label("Sources").classes(
                                    "text-[11px] font-bold uppercase tracking-wide mb-1.5"
                                ).style("color: var(--color-text-secondary);")
                                for cite in cites:
                                    loc_bits = [f"Rev {cite.get('revision_number', 1)}"]
                                    if cite.get("page_number") is not None:
                                        loc_bits.append(f"p.{cite['page_number']}")
                                    if cite.get("section_title"):
                                        loc_bits.append(str(cite["section_title"])[:40])
                                    title_str = (
                                        f"[{cite.get('citation_id')}] {cite.get('title')} "
                                        f"({', '.join(loc_bits)})"
                                    )
                                    with (
                                        ui.expansion(title_str, icon="description")
                                        .classes("w-full mb-1 bg-white rounded-lg text-xs")
                                        .style("border: 1px solid var(--color-border);")
                                    ):
                                        ui.label(
                                            f"{cite.get('department_name', '')}"
                                        ).classes("text-[11px]").style(
                                            "color: var(--color-text-secondary);"
                                        )
                                        ui.label(str(cite.get("excerpt", ""))).classes(
                                            "text-xs mt-1"
                                        ).style("color: var(--color-text-primary);")
                                        if allow_download:
                                            ui.button(
                                                "Download Source",
                                                icon="download",
                                                on_click=make_download_citation(cite),
                                            ).props(
                                                "dense outline size=xs color=primary no-caps"
                                            ).classes("mt-2")

                ui.run_javascript(
                    "setTimeout(() => {"
                    "  const el = document.querySelector('.rag-chat-scroll');"
                    "  if (el) { el.scrollTo({top: el.scrollHeight, behavior: 'smooth'}); }"
                    "}, 50);"
                )

            render_conversation()

            # Pinned Bottom Prompt Composer
            with (
                ui.card()
                .classes("w-full p-3.5 rounded-2xl gap-2 shrink-0")
                .style(
                    "background-color: var(--color-card-bg); "
                    "border: 1px solid var(--color-border); "
                    "box-shadow: 0 4px 16px rgba(18, 19, 47, 0.08);"
                )
            ):
                q_input = (
                    ui.textarea(placeholder="How can I help with your workspace files today?")
                    .props("borderless autogrow rows=2")
                    .classes("w-full text-sm px-1")
                    .style("max-height: 120px; overflow-y: auto;")
                )

                with ui.row().classes("w-full items-center justify-between gap-2 no-wrap"):
                    ui.select(
                        options={"": "All Doc Types", **{t: t for t in DOC_TYPE_OPTIONS}},
                        value="",
                        label="Doc Type",
                        on_change=lambda e: opts.__setitem__("doc_type", str(e.value or "")),
                    ).props("outlined dense options-dense").classes("w-44")

                    with ui.row().classes("items-center gap-2 no-wrap"):
                        spinner = ui.spinner(size="sm").style("color: var(--color-purple);")
                        spinner.visible = False

                        async def handle_ask() -> None:
                            question = (q_input.value or "").strip()
                            if len(question) < 2:
                                ui.notify("Enter at least 2 characters.", type="warning")
                                return
                            if opts["busy"]:
                                return

                            opts["busy"] = True
                            ask_btn.disable()
                            spinner.visible = True
                            try:
                                payload: dict[str, Any] = {
                                    "question": question,
                                    "search_mode": "hybrid",
                                    "top_k": 6,
                                    "conversation_history": [],
                                }
                                if opts["doc_type"]:
                                    payload["doc_type"] = opts["doc_type"]

                                res = await api_request(
                                    "POST",
                                    "/api/agent/ask",
                                    token=get_ui_token(),
                                    json=payload,
                                    timeout=90.0,
                                )
                                if bounce_if_unauthorized(res):
                                    return
                                if not res.ok or not isinstance(res.data, dict):
                                    ui.notify(res.detail or "Query failed.", type="negative")
                                    return

                                opts["turns"].append({"question": question, "response": res.data})
                                state["last_agent_response"] = res.data
                                q_input.value = ""
                                if on_usage_updated is not None:
                                    on_usage_updated(res.data.get("usage") or {})
                                render_conversation()
                            finally:
                                opts["busy"] = False
                                ask_btn.enable()
                                spinner.visible = False

                        ask_btn = (
                            ui.button("Ask", icon="arrow_upward", on_click=handle_ask)
                            .props("unelevated no-caps")
                            .classes("px-4 rounded-lg text-white font-semibold")
                            .style("background-color: var(--bronze); height: 36px;")
                        )
                        q_input.on("keydown.ctrl.enter", handle_ask)
                        q_input.on("keydown.meta.enter", handle_ask)

        # RIGHT (~34%): Pinned Feedback Rail (only inner cards scroll if the list overflows)
        with ui.card().classes(
            "w-full lg:w-[370px] xl:w-[400px] shrink-0 p-4 rounded-2xl rag-card "
            "rag-feedback-rail gap-3 items-stretch"
        ):
            with ui.row().classes("w-full items-center justify-between gap-2 no-wrap shrink-0"):
                with ui.row().classes("items-center gap-2 no-wrap"):
                    ui.icon("chat_bubble_outline", size="sm").style(
                        "color: var(--color-text-primary);"
                    )
                    ui.label("Feedback").classes("text-xl font-bold").style(
                        "color: var(--color-text-primary);"
                    )
                ui.button(
                    "+ New Feedback",
                    on_click=on_new_feedback if on_new_feedback is not None else (lambda: None),
                ).props("unelevated no-caps dense").classes(
                    "px-3 py-1 rounded-lg text-xs font-semibold"
                ).style(
                    "background-color: var(--color-selected-bg); color: var(--color-purple);"
                )
            fb_tabs = ui.row().classes("w-full items-center gap-1.5 shrink-0 wrap")

            def render_feedback_tabs() -> None:
                fb_tabs.clear()
                st = state.get("feedback_stats") or {}
                tabs = [
                    ("", "All", None, "", ""),
                    ("pending", "Pending", st.get("pending", 0), "var(--color-pending-bg)", "var(--color-pending-text)"),
                    ("approved", "Approved", st.get("approved", 0), "var(--color-approved-bg)", "var(--color-approved-text)"),
                    ("denied", "Denied", st.get("denied", 0), "var(--color-denied-bg)", "var(--color-denied-text)"),
                ]
                with fb_tabs:
                    for key, label, count, bg, fg in tabs:
                        active = fb_filters["status"] == key
                        btn_style = (
                            "color: var(--espresso); border-bottom: 2px solid var(--bronze);"
                            if active
                            else "color: var(--sand); border-bottom: 2px solid transparent;"
                        )
                        if key:
                            pill_style = f"background-color: {bg}; color: {fg}; {btn_style}"
                            text = f"{label}  {count}"
                        else:
                            pill_style = btn_style
                            text = label
                        ui.button(
                            text,
                            on_click=lambda _, k=key: (
                                fb_filters.__setitem__("status", k),
                                render_feedback_tabs(),
                                render_feedback_list(),
                            ),
                        ).props("flat dense no-caps").classes(
                            "text-xs font-semibold px-2 py-0.5 rounded-md"
                        ).style(pill_style)

            render_feedback_tabs()

            ui.separator().classes("shrink-0").style("background-color: var(--color-border);")

            feedback_scroll = ui.column().classes(
                "w-full items-stretch rag-scroll-pane rag-feedback-scroll gap-2.5 pr-1 no-wrap"
            )

            def render_feedback_list() -> None:
                feedback_scroll.clear()
                raw_items: list[dict[str, Any]] = list(state.get("feedback_items") or [])
                dept_filter = fb_filters["department"]
                status_filter = fb_filters["status"]

                filtered = [
                    item
                    for item in raw_items
                    if (not dept_filter or str(item.get("department_name") or "") == dept_filter)
                    and (
                        not status_filter
                        or str(item.get("status") or "").lower() == status_filter
                    )
                ]
                filtered.sort(
                    key=_sort_timestamp,
                    reverse=(fb_filters["sort"] != "oldest"),
                )

                with feedback_scroll:
                    if not raw_items:
                        ui.label("No feedback submitted yet.").classes(
                            "text-sm text-center py-8 w-full"
                        ).style("color: var(--color-text-secondary);")
                        return
                    if not filtered:
                        ui.label("No feedback matches the selected filters.").classes(
                            "text-sm text-center py-8 w-full"
                        ).style("color: var(--color-text-secondary);")
                        return

                    for item in filtered:
                        label_text, chip_style = _status_style(str(item.get("status") or "pending"))
                        fallback_title = (
                            str(item.get("feedback_type") or "Feedback")
                            .replace("_", " ")
                            .title()
                        )
                        title = str(item.get("document_title") or fallback_title)
                        desc = str(item.get("content") or "")
                        dept_name = str(item.get("department_name") or "—")
                        date_str = _format_short_date(item.get("created_at"))

                        with (
                            ui.card()
                            .classes("w-full p-3 shadow-none rounded-xl bg-white gap-1.5 shrink-0")
                            .style("border: 1px solid var(--color-border);"),
                            ui.row().classes("w-full items-start gap-2.5 no-wrap"),
                        ):
                            with (
                                ui.element("div")
                                .classes(
                                    "flex items-center justify-center rounded-lg shrink-0 mt-0.5"
                                )
                                .style(
                                    "width: 34px; height: 34px; "
                                    "background-color: var(--color-selected-bg);"
                                )
                            ):
                                ui.icon("description", size="xs").style(
                                    "color: var(--color-purple);"
                                )

                            with ui.column().classes("flex-1 min-w-0 gap-1"):
                                with ui.row().classes(
                                    "w-full items-start justify-between gap-2 no-wrap"
                                ):
                                    ui.label(title).classes(
                                        "text-sm font-bold leading-snug truncate"
                                    ).style("color: var(--color-text-primary);")
                                    ui.label(label_text).classes("rag-status-pill shrink-0").style(
                                        chip_style
                                    )

                                ui.label(desc).classes("text-xs rag-line-clamp-2").style(
                                    "color: var(--color-text-secondary);"
                                )

                                with ui.row().classes("items-center gap-3 mt-1 wrap"):
                                    with ui.row().classes("items-center gap-1 no-wrap"):
                                        ui.icon("apartment", size="14px").style(
                                            "color: var(--color-text-secondary);"
                                        )
                                        ui.label(dept_name).classes("text-[11px]").style(
                                            "color: var(--color-text-secondary);"
                                        )
                                    if date_str:
                                        with ui.row().classes("items-center gap-1 no-wrap"):
                                            ui.icon("calendar_today", size="13px").style(
                                                "color: var(--color-text-secondary);"
                                            )
                                            ui.label(date_str).classes("text-[11px]").style(
                                                "color: var(--color-text-secondary);"
                                            )

            render_feedback_list()

            ui.separator().classes("shrink-0").style("background-color: var(--color-border);")

            feedback_controls = ui.element("div").classes("w-full grid grid-cols-3 gap-2 shrink-0")

            def render_feedback_controls() -> None:
                feedback_controls.clear()
                dept_options = _authorized_department_filter_options()
                current_dept = (
                    fb_filters["department"] if fb_filters["department"] in dept_options else ""
                )
                fb_filters["department"] = current_dept

                with feedback_controls:
                    ui.select(
                        options=dept_options,
                        value=current_dept,
                        label="Department",
                        on_change=lambda e: (
                            fb_filters.__setitem__("department", str(e.value or "")),
                            render_feedback_list(),
                        ),
                    ).props("outlined dense options-dense").classes("w-full min-w-0 text-xs")

                    ui.select(
                        options={
                            "": "All Status",
                            "pending": "Pending",
                            "approved": "Approved",
                            "denied": "Denied",
                        },
                        value=fb_filters["status"],
                        label="Status",
                        on_change=lambda e: (
                            fb_filters.__setitem__("status", str(e.value or "")),
                            render_feedback_list(),
                        ),
                    ).props("outlined dense options-dense").classes("w-full min-w-0 text-xs")

                    ui.select(
                        options={"newest": "Newest", "oldest": "Oldest"},
                        value=fb_filters["sort"],
                        label="Sort By",
                        on_change=lambda e: (
                            fb_filters.__setitem__("sort", str(e.value or "newest")),
                            render_feedback_list(),
                        ),
                    ).props("outlined dense options-dense").classes("w-full min-w-0 text-xs")

            render_feedback_controls()

            feedback_counts = ui.row().classes(
                "w-full items-center justify-between gap-2 no-wrap shrink-0"
            )

            def render_feedback_counts() -> None:
                feedback_counts.clear()
                st = state.get("feedback_stats") or {}
                with feedback_counts:
                    ui.label(f"Pending: {st.get('pending', 0)}").classes(
                        "rag-status-pill flex-1 text-center"
                    ).style(
                        "background-color: var(--color-pending-bg); "
                        "color: var(--color-pending-text);"
                    )
                    ui.label(f"Approved: {st.get('approved', 0)}").classes(
                        "rag-status-pill flex-1 text-center"
                    ).style(
                        "background-color: var(--color-approved-bg); "
                        "color: var(--color-approved-text);"
                    )
                    ui.label(f"Denied: {st.get('denied', 0)}").classes(
                        "rag-status-pill flex-1 text-center"
                    ).style(
                        "background-color: var(--color-denied-bg); "
                        "color: var(--color-denied-text);"
                    )

            render_feedback_counts()

    def refresh_rail() -> None:
        render_feedback_tabs()
        render_feedback_controls()
        render_feedback_list()
        render_feedback_counts()

    return refresh_rail