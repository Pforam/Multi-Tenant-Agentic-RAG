import asyncio
import json
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from app.ui.api_client import api_request
from app.ui.pages.workspace_chat import build_chat_panel
from app.ui.pages.workspace_drawings import build_drawings_panel
from app.ui.pages.workspace_feedback import build_feedback_panel
from app.ui.pages.workspace_files import build_files_panel
from app.ui.session_ui import (
    clear_ui_session,
    get_ui_token,
    logout_and_redirect,
    require_portal_session,
)
from app.ui.theme import apply_page_theme

_VIEW_LABELS: dict[str, str] = {
    "chat": "Ask AI",
    "files": "Files & Search",
    "feedback": "Feedback",
    "drawings": "Blueprint Canvas",
}

_LOGO_SVG = (
    '<svg width="28" height="28" viewBox="0 0 28 28" fill="none" '
    'xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<rect x="3" y="3" width="16" height="16" rx="4" fill="#B57400" fill-opacity="0.22" '
    'stroke="#B57400" stroke-width="1.75"/>'
    '<rect x="9" y="9" width="16" height="16" rx="4" fill="#B57400"/>'
    '<path d="M13 17H21M17 13V21" stroke="#FFFFFF" stroke-width="1.75" stroke-linecap="round"/>'
    "</svg>"
)


def _extract_view_from_event(args: Any) -> str:
    """Safely read a view key from a NiceGUI custom event payload."""
    if isinstance(args, dict):
        return str(args.get("view") or "chat")
    if isinstance(args, list) and args:
        first = args[0]
        if isinstance(first, dict):
            return str(first.get("view") or "chat")
        return str(first or "chat")
    if isinstance(args, str) and args:
        return args
    return "chat"


def register_workspace_page() -> None:
    """Register the Employee Q&A, Files & Search, Feedback & Blueprint Workspace at /workspace."""

    @ui.page("/workspace")
    async def employee_workspace_page() -> RedirectResponse | None:
        session = await require_portal_session("/workspace")
        if isinstance(session, RedirectResponse):
            return session

        token = get_ui_token()
        if not token:
            clear_ui_session()
            return RedirectResponse("/", status_code=303)

        state: dict[str, Any] = {
            "last_input_tokens": 0,
            "last_output_tokens": 0,
            "documents": [],
            "feedback_items": [],
            "feedback_stats": {},
            "drawing_assets": [],
        }
        view_state: dict[str, Any] = {"active": "chat", "history": []}
        panel_refs: dict[str, Any] = {}
        nav_buttons: dict[str, ui.button] = {}
        rail_refresh_ref: dict[str, Any] = {"fn": None}
        canvas_loader: dict[str, Any] = {"fn": None}
        back_bar_ref: dict[str, Any] = {"row": None, "btn": None}

        async def reload_docs() -> bool:
            res = await api_request(
                "GET", "/api/documents", token=get_ui_token(), params={"limit": 200}
            )
            if res.status_code == 401:
                clear_ui_session()
                ui.navigate.to("/")
                return False
            if not res.ok or not isinstance(res.data, list):
                ui.notify(res.detail or "Could not refresh documents.", type="negative")
                return False
            state["documents"] = res.data
            return True

        async def reload_feedback() -> None:
            fb_list, fb_stats = await asyncio.gather(
                api_request("GET", "/api/feedback", token=get_ui_token(), params={"limit": 100}),
                api_request("GET", "/api/feedback/stats", token=get_ui_token()),
            )
            if fb_list.status_code == 401 or fb_stats.status_code == 401:
                clear_ui_session()
                ui.navigate.to("/")
                return
            if not fb_list.ok:
                ui.notify(fb_list.detail or "Could not refresh feedback items.", type="negative")
            elif isinstance(fb_list.data, list):
                state["feedback_items"] = fb_list.data
            if not fb_stats.ok:
                ui.notify(fb_stats.detail or "Could not refresh feedback counts.", type="negative")
            elif isinstance(fb_stats.data, dict):
                state["feedback_stats"] = fb_stats.data
            refresh_rail = rail_refresh_ref.get("fn")
            if callable(refresh_rail):
                refresh_rail()

        async def reload_assets() -> None:
            res = await api_request(
                "GET", "/api/drawings/assets", token=get_ui_token(), params={"limit": 100}
            )
            if res.status_code == 401:
                clear_ui_session()
                ui.navigate.to("/")
                return
            if not res.ok or not isinstance(res.data, list):
                ui.notify(res.detail or "Could not refresh blueprint assets.", type="negative")
                return
            state["drawing_assets"] = res.data

        docs_res, fb_list_res, fb_stats_res, assets_res = await asyncio.gather(
            api_request("GET", "/api/documents", token=token, params={"limit": 200}),
            api_request("GET", "/api/feedback", token=token, params={"limit": 100}),
            api_request("GET", "/api/feedback/stats", token=token),
            api_request("GET", "/api/drawings/assets", token=token, params={"limit": 100}),
        )
        if docs_res.status_code == 401:
            clear_ui_session()
            return RedirectResponse("/", status_code=303)
        if docs_res.ok and isinstance(docs_res.data, list):
            state["documents"] = docs_res.data
        if fb_list_res.ok and isinstance(fb_list_res.data, list):
            state["feedback_items"] = fb_list_res.data
        if fb_stats_res.ok and isinstance(fb_stats_res.data, dict):
            state["feedback_stats"] = fb_stats_res.data
        if assets_res.ok and isinstance(assets_res.data, list):
            state["drawing_assets"] = assets_res.data

        def _sync_nav_highlight(active_view: str) -> None:
            highlighted = "chat" if active_view == "feedback" else active_view
            for key, btn in nav_buttons.items():
                if key == highlighted:
                    btn.classes(add="rag-capsule-btn-active")
                else:
                    btn.classes(remove="rag-capsule-btn-active")

        def _sync_back_bar() -> None:
            bar_row = back_bar_ref.get("row")
            bar_btn = back_bar_ref.get("btn")
            if bar_row is None or bar_btn is None:
                return
            active = str(view_state["active"])
            if active == "chat":
                bar_row.set_visibility(False)
                return
            history: list[str] = view_state["history"]
            prev_key = history[-1] if history else "chat"
            prev_label = _VIEW_LABELS.get(prev_key, "Ask AI")
            bar_btn.set_text(f"Back to {prev_label}")
            bar_row.set_visibility(True)

        def _apply_view(target: str) -> None:
            view_state["active"] = target
            for key, container in panel_refs.items():
                container.set_visibility(key == target)
            _sync_nav_highlight(target)
            _sync_back_bar()

        def set_view(target: str, *, push_browser: bool = True) -> None:
            if target not in panel_refs:
                target = "chat"
            current = str(view_state["active"])
            if target == current:
                return
            view_state["history"].append(current)
            _apply_view(target)
            if push_browser:
                safe_target = json.dumps(target)
                ui.run_javascript(
                    f"window.history.pushState({{view: {safe_target}}}, '', '#' + {safe_target});"
                )

        def go_back() -> None:
            history: list[str] = view_state["history"]
            if history:
                prev = history.pop()
                _apply_view(prev)
                ui.run_javascript(
                    "if (window.history.length > 1) {"
                    "  window.__ragSkipPop = true;"
                    "  window.history.back();"
                    "  setTimeout(() => { window.__ragSkipPop = false; }, 150);"
                    "}"
                )
                return
            if view_state["active"] != "chat":
                _apply_view("chat")
                ui.run_javascript(
                    "window.history.replaceState({view: 'chat'}, '', '#chat');"
                )

        def handle_browser_popstate(event: Any) -> None:
            target = _extract_view_from_event(event.args)
            if target not in panel_refs:
                target = "chat"
            current = str(view_state["active"])
            if target == current:
                return
            history: list[str] = view_state["history"]
            if history and history[-1] == target:
                history.pop()
            else:
                history.append(current)
            _apply_view(target)

        async def open_version_in_canvas(ver_id: str) -> None:
            set_view("drawings")
            loader = canvas_loader.get("fn")
            if loader is not None:
                await loader(ver_id)

        def on_usage_updated(usage: dict[str, Any]) -> None:
            state["last_input_tokens"] = int(usage.get("input_tokens") or 0)
            state["last_output_tokens"] = int(usage.get("output_tokens") or 0)

        def on_feedback_stats_changed() -> None:
            refresh_rail = rail_refresh_ref.get("fn")
            if callable(refresh_rail):
                refresh_rail()

        tenant_name = str(session.get("tenant_name") or session.get("tenant_code") or "Tenant")
        full_name = str(session.get("full_name") or session.get("employee_code") or "User")
        initials = "".join(p[0] for p in full_name.split()[:2]).upper() or "U"
        dept_name = str(session.get("department_name") or "")
        role_tier = str(session.get("role_tier") or "").upper()
        profile_meta_parts = [p for p in (dept_name, role_tier) if p]
        profile_meta = " · ".join(profile_meta_parts)

        apply_page_theme()
        ui.query("body").classes("rag-workspace-locked")

        # Horizontal Top Navigation Bar
        with (
            ui.header()
            .classes("rag-top-header px-5 py-0 flex items-center")
            .style("height: var(--header-height);"),
            ui.row().classes("w-full items-center justify-between gap-4 no-wrap"),
        ):
            # Left: Brand + Tenant
            with ui.row().classes("items-center gap-3 no-wrap shrink-0"):
                with (
                    ui.element("div")
                    .classes("flex items-center justify-center rounded-xl shrink-0")
                    .style(
                        "width: 34px; height: 34px; "
                        "background-color: #544324; "
                        "border: 1.5px solid #B57400;"
                    )
                ):
                    ui.icon("verified_user", size="18px").style("color: #FBF3E0;")
                with ui.column().classes("gap-0"):
                    ui.label("Agentic RAG").classes(
                        "text-sm font-bold leading-tight"
                    ).style("color: var(--espresso);")
                    ui.label("Multi-Tenant Workspace").classes(
                        "text-[11px] leading-tight"
                    ).style("color: var(--sand);")
                ui.element("div").style(
                    "width: 1px; height: 24px; background-color: var(--surface-subtle);"
                )
                ui.label(tenant_name).classes(
                    "text-xs font-semibold truncate max-w-[180px]"
                ).style("color: var(--walnut);")

            # Center: Floating Capsule Navigation
            with ui.row().classes("items-center no-wrap rag-capsule-nav shrink-0"):
                nav_buttons["chat"] = (
                    ui.button(
                        "Ask AI",
                        icon="chat_bubble_outline",
                        on_click=lambda: set_view("chat"),
                    )
                    .props("flat dense no-caps")
                    .classes("rag-capsule-btn")
                )
                nav_buttons["files"] = (
                    ui.button(
                        "Files & Search",
                        icon="folder_open",
                        on_click=lambda: set_view("files"),
                    )
                    .props("flat dense no-caps")
                    .classes("rag-capsule-btn")
                )
                nav_buttons["drawings"] = (
                    ui.button(
                        "Blueprint Canvas",
                        icon="draw",
                        on_click=lambda: set_view("drawings"),
                    )
                    .props("flat dense no-caps")
                    .classes("rag-capsule-btn")
                )

            # Right: Employee Profile (no dropdown arrow) + Logout
            with ui.row().classes("items-center gap-3 no-wrap shrink-0"):
                with ui.row().classes("items-center gap-2.5 no-wrap"):
                    with (
                        ui.element("div")
                        .classes(
                            "flex items-center justify-center rounded-full shrink-0 "
                            "text-xs font-semibold"
                        )
                        .style(
                            "width: 34px; height: 34px; "
                            "background-color: var(--bronze-soft); "
                            "color: var(--bronze-dark); "
                            "border: 1px solid rgba(181, 116, 0, 0.28);"
                        )
                    ):
                        ui.label(initials)
                    with ui.column().classes("gap-0 leading-tight"):
                        ui.label(full_name).classes(
                            "text-xs font-semibold leading-tight"
                        ).style("color: var(--espresso);")
                        if profile_meta:
                            ui.label(profile_meta).classes(
                                "text-[11px] rag-mono leading-tight"
                            ).style("color: var(--sand);")

                ui.button(
                    "Logout",
                    icon="logout",
                    on_click=logout_and_redirect,
                ).props("outline dense no-caps").classes(
                    "text-xs rounded-full px-3 py-1"
                ).style(
                    "color: var(--espresso); border-color: rgba(28, 25, 23, 0.22);"
                )

        # Viewport-Locked Content Shell
        with ui.column().classes("w-full items-stretch rag-workspace-shell no-wrap"):
            with ui.row().classes("w-full items-center shrink-0 px-6 pt-3") as back_row:
                back_btn = (
                    ui.button("Back to Ask AI", icon="arrow_back", on_click=go_back)
                    .props("flat dense no-caps")
                    .classes("px-3 py-1 rounded-full text-xs font-semibold")
                    .style(
                        "color: var(--espresso); "
                        "background-color: #FFFFFF; "
                        "border: 1px solid var(--surface-subtle);"
                    )
                )
            back_bar_ref["row"] = back_row
            back_bar_ref["btn"] = back_btn

            panel_chat = ui.column().classes(
                "w-full items-stretch flex-1 min-h-0 gap-0 overflow-hidden no-wrap"
            )
            with panel_chat:
                rail_refresh_ref["fn"] = build_chat_panel(
                    session,
                    state,
                    on_usage_updated=on_usage_updated,
                    on_new_feedback=lambda: set_view("feedback"),
                )

            panel_files = ui.column().classes(
                "w-full items-stretch rag-panel-scroll gap-4 px-6 py-4 no-wrap"
            )
            with panel_files:
                build_files_panel(session, state, reload_docs, open_version_in_canvas)

            panel_feedback = ui.column().classes(
                "w-full items-stretch rag-panel-scroll gap-4 px-6 py-4 no-wrap"
            )
            with panel_feedback:
                build_feedback_panel(
                    session, state, reload_feedback, on_feedback_stats_changed
                )

            panel_drawings = ui.column().classes(
                "w-full items-stretch rag-panel-scroll gap-4 px-6 py-4 no-wrap"
            )
            with panel_drawings:
                canvas_loader["fn"] = build_drawings_panel(session, state, reload_assets)

            panel_refs["chat"] = panel_chat
            panel_refs["files"] = panel_files
            panel_refs["feedback"] = panel_feedback
            panel_refs["drawings"] = panel_drawings

            _apply_view("chat")

            ui.on("workspace_popstate", handle_browser_popstate)
            ui.run_javascript(
                """
                if (!window.__ragPopBound) {
                    window.__ragPopBound = true;
                    const allowed = new Set(['chat', 'files', 'feedback', 'drawings']);
                    window.history.replaceState({view: 'chat'}, '', '#chat');
                    window.addEventListener('popstate', (ev) => {
                        if (window.__ragSkipPop) {
                            window.__ragSkipPop = false;
                            return;
                        }
                        const h = (window.location.hash || '').replace('#', '');
                        const next = (ev.state && ev.state.view) || (allowed.has(h) ? h : 'chat');
                        emitEvent('workspace_popstate', {view: next});
                    });
                }
                """
            )

        return None