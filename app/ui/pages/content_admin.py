import asyncio
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from app.ui.api_client import api_request
from app.ui.pages.content_admin_knowledge import (
    build_byok_tab,
    build_documents_tab,
    build_feedback_tab,
)
from app.ui.pages.content_admin_org import (
    build_departments_quota_tab,
    build_employees_tab,
    build_roles_grants_tab,
)
from app.ui.session_ui import clear_ui_session, get_ui_token, require_portal_session
from app.ui.theme import apply_page_theme, render_kpi_card, render_top_bar


def register_content_admin_page() -> None:
    """Register the full 6-tab Content Admin Studio at /content-admin."""

    @ui.page("/content-admin")
    async def content_admin_page() -> RedirectResponse | None:
        session = await require_portal_session("/content-admin")
        if isinstance(session, RedirectResponse):
            return session

        token = get_ui_token()
        if not token:
            clear_ui_session()
            return RedirectResponse("/", status_code=303)

        state: dict[str, Any] = {
            "departments": [],
            "quota": {},
            "roles": [],
            "cross_grants": [],
            "scoped_grants": [],
            "employees": [],
            "audit_logs": [],
            "pending_revisions": [],
            "documents": [],
            "feedback_items": [],
            "feedback_stats": {},
            "include_expired_fb": False,
            "byok_status": {},
        }

        async def reload_org_data() -> None:
            tk = get_ui_token()
            if not tk:
                return
            depts, roles, cross_g, scoped_g, emps, quota = await asyncio.gather(
                api_request("GET", "/api/org/departments", token=tk),
                api_request("GET", "/api/org/roles", token=tk),
                api_request("GET", "/api/org/cross-department-grants", token=tk),
                api_request("GET", "/api/org/scoped-grants", token=tk),
                api_request("GET", "/api/org/employees", token=tk),
                api_request("GET", "/api/org/quota", token=tk),
            )
            if depts.ok and isinstance(depts.data, list):
                state["departments"] = depts.data
            if roles.ok and isinstance(roles.data, list):
                state["roles"] = roles.data
            if cross_g.ok and isinstance(cross_g.data, list):
                state["cross_grants"] = cross_g.data
            if scoped_g.ok and isinstance(scoped_g.data, list):
                state["scoped_grants"] = scoped_g.data
            if emps.ok and isinstance(emps.data, list):
                state["employees"] = emps.data
            if quota.ok and isinstance(quota.data, dict):
                state["quota"] = quota.data

        async def reload_docs_data() -> None:
            tk = get_ui_token()
            if not tk:
                return
            pending, docs = await asyncio.gather(
                api_request("GET", "/api/documents/pending", token=tk),
                api_request("GET", "/api/documents", token=tk, params={"limit": 200}),
            )
            if pending.ok and isinstance(pending.data, list):
                state["pending_revisions"] = pending.data
            if docs.ok and isinstance(docs.data, list):
                state["documents"] = docs.data

        async def reload_feedback_data() -> None:
            tk = get_ui_token()
            if not tk:
                return
            fb_list, fb_stats = await asyncio.gather(
                api_request(
                    "GET",
                    "/api/feedback",
                    token=tk,
                    params={
                        "include_expired": str(bool(state["include_expired_fb"])).lower(),
                        "limit": 200,
                    },
                ),
                api_request("GET", "/api/feedback/stats", token=tk),
            )
            if fb_list.ok and isinstance(fb_list.data, list):
                state["feedback_items"] = fb_list.data
            if fb_stats.ok and isinstance(fb_stats.data, dict):
                state["feedback_stats"] = fb_stats.data

        byok_res, logs_res, _, _, _ = await asyncio.gather(
            api_request("GET", "/api/agent/config/api-key", token=token),
            api_request("GET", "/api/org/audit-logs", token=token, params={"limit": 25}),
            reload_org_data(),
            reload_docs_data(),
            reload_feedback_data(),
        )
        if byok_res.status_code == 401:
            clear_ui_session()
            return RedirectResponse("/", status_code=303)
        if byok_res.ok and isinstance(byok_res.data, dict):
            state["byok_status"] = byok_res.data
        if logs_res.ok and isinstance(logs_res.data, list):
            state["audit_logs"] = logs_res.data

        apply_page_theme()
        render_top_bar(session, "Content Admin Studio · Org, Knowledge, Feedback & BYOK")

        with ui.column().classes("w-full max-w-7xl mx-auto p-6 gap-5"):

            @ui.refreshable
            def render_kpis() -> None:
                active_depts = sum(1 for d in state["departments"] if d.get("is_active"))
                active_emps = sum(1 for e in state["employees"] if e.get("is_active"))
                pending_docs = len(state["pending_revisions"])
                pending_fb = int((state.get("feedback_stats") or {}).get("pending", 0))
                with ui.row().classes("w-full gap-4 wrap"):
                    render_kpi_card("Active Depts", active_depts, "account_tree")
                    render_kpi_card("Active Staff", active_emps, "groups")
                    render_kpi_card("Pending Docs", pending_docs, "pending_actions")
                    render_kpi_card("Pending Feedback", pending_fb, "rate_review")

            render_kpis()

            with (
                ui.card().classes("w-full p-2 rag-card"),
                ui.tabs()
                .classes("w-full")
                .props("dense indicator-color=secondary active-color=primary align=center")
                as tabs,
            ):
                tab_depts = ui.tab("Departments & Quota", icon="account_tree").props("no-caps")
                tab_roles = ui.tab("Roles & Grants", icon="admin_panel_settings").props("no-caps")
                tab_emps = ui.tab("Employees", icon="groups").props("no-caps")
                tab_docs = ui.tab("Documents & Revisions", icon="folder_open").props("no-caps")
                tab_fb = ui.tab("Feedback", icon="rate_review").props("no-caps")
                tab_byok = ui.tab("BYOK API Key", icon="key").props("no-caps")

            with ui.tab_panels(tabs, value=tab_depts).classes("w-full bg-transparent"):
                with ui.tab_panel(tab_depts).classes("p-0 gap-4"):
                    build_departments_quota_tab(state, render_kpis.refresh, reload_org_data)
                with ui.tab_panel(tab_roles).classes("p-0 gap-4"):
                    build_roles_grants_tab(state, reload_org_data)
                with ui.tab_panel(tab_emps).classes("p-0 gap-4"):
                    build_employees_tab(session, state, render_kpis.refresh, reload_org_data)
                with ui.tab_panel(tab_docs).classes("p-0 gap-4"):
                    build_documents_tab(state, render_kpis.refresh, reload_docs_data)
                with ui.tab_panel(tab_fb).classes("p-0 gap-4"):
                    build_feedback_tab(state, render_kpis.refresh, reload_feedback_data)
                with ui.tab_panel(tab_byok).classes("p-0 gap-4"):
                    build_byok_tab(state)

        return None