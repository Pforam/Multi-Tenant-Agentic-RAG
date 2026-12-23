import re
from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import ui

from app.ui.api_client import api_request
from app.ui.pages.content_admin_helpers import (
    DOC_TYPE_OPTIONS,
    bounce_if_unauthorized,
    build_dept_lookup,
    build_role_lookup,
    format_timestamp,
    role_display_label,
)
from app.ui.session_ui import get_ui_token

_UPPER_CODE_RE = re.compile(r"^[A-Z0-9_]{2,32}$")
_ROLE_CODE_RE = re.compile(r"^[A-Z0-9_]{2,64}$")
_EMP_CODE_RE = re.compile(r"^[A-Z0-9_-]{2,64}$")
_SCOPE_KEY_RE = re.compile(r"^[a-z0-9:_-]{3,120}$")
_MAX_VISIBLE_ROWS = 50


def build_departments_quota_tab(
    state: dict[str, Any],
    refresh_kpis: Callable[[], None],
    reload_org_data: Callable[[], Awaitable[None]],
) -> None:
    """Render Departments CRUD, Tenant AI Token Quota editor, and recent audit logs."""
    dept_err: dict[str, str] = {"text": ""}

    with ui.dialog() as add_dept_dialog, ui.card().classes("w-full max-w-md p-6"):
        ui.label("Add Department").classes("text-lg font-bold text-slate-900")
        dept_code_in = (
            ui.input(label="Department Code", placeholder="e.g. ROBOTICS_OPS")
            .props("outlined dense")
            .classes("w-full")
        )
        dept_name_in = (
            ui.input(label="Department Name", placeholder="e.g. Robotics Operations")
            .props("outlined dense")
            .classes("w-full")
        )

        @ui.refreshable
        def render_dept_err() -> None:
            if dept_err["text"]:
                ui.label(dept_err["text"]).classes(
                    "text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded p-2 w-full"
                )

        render_dept_err()

        async def submit_dept() -> None:
            code = (dept_code_in.value or "").strip().upper()
            name = (dept_name_in.value or "").strip()
            if not _UPPER_CODE_RE.fullmatch(code):
                dept_err["text"] = "Code must be 2–32 chars (A–Z, 0–9, underscore)."
                render_dept_err.refresh()
                return
            if len(name) < 2:
                dept_err["text"] = "Department name must be at least 2 characters."
                render_dept_err.refresh()
                return

            add_dept_btn.disable()
            try:
                res = await api_request(
                    "POST",
                    "/api/org/departments",
                    token=get_ui_token(),
                    json={"code": code, "name": name},
                )
            finally:
                add_dept_btn.enable()
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                dept_err["text"] = res.detail
                render_dept_err.refresh()
                return

            dept_err["text"] = ""
            dept_code_in.value = ""
            dept_name_in.value = ""
            add_dept_dialog.close()
            ui.notify(f"Created department {code}.", type="positive")
            await reload_org_data()
            refresh_kpis()
            render_dept_list.refresh()

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=add_dept_dialog.close).props("flat color=grey-7")
            add_dept_btn = ui.button("Create", icon="add", on_click=submit_dept).classes(
                "bg-blue-900 text-white"
            )

    def open_add_dept() -> None:
        dept_err["text"] = ""
        render_dept_err.refresh()
        add_dept_dialog.open()

    def make_toggle_dept(dept: dict[str, Any]) -> Callable[[], Awaitable[None]]:
        async def _handler() -> None:
            new_state = not bool(dept.get("is_active"))
            res = await api_request(
                "PATCH",
                f"/api/org/departments/{dept['id']}",
                token=get_ui_token(),
                json={"is_active": new_state},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            ui.notify(
                f"{dept['name']} {'activated' if new_state else 'deactivated'}.",
                type="positive",
            )
            await reload_org_data()
            refresh_kpis()
            render_dept_list.refresh()

        return _handler

    # --- Token Quota Card ---
    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        ui.label("Organization AI Token Limits").classes("text-base font-bold text-slate-900")
        ui.label(
            "Daily and monthly limits apply across this company's RAG agent and chat usage."
        ).classes("text-xs text-slate-500 mb-3")

        @ui.refreshable
        def render_quota_form() -> None:
            quota = state.get("quota") or {}
            daily_val = int(quota.get("daily_token_limit", 1_000_000))
            monthly_val = int(quota.get("monthly_token_limit", 25_000_000))
            updated = format_timestamp(quota.get("updated_at"))

            with ui.row().classes("w-full items-end gap-4 wrap"):
                daily_in = (
                    ui.number(label="Daily Token Limit", value=daily_val, min=1000, max=500_000_000)
                    .props("outlined dense")
                    .classes("w-56")
                )
                monthly_in = (
                    ui.number(
                        label="Monthly Token Limit",
                        value=monthly_val,
                        min=10000,
                        max=10_000_000_000,
                    )
                    .props("outlined dense")
                    .classes("w-56")
                )

                async def save_quota() -> None:
                    d_limit = int(daily_in.value or 0)
                    m_limit = int(monthly_in.value or 0)
                    if m_limit < d_limit:
                        ui.notify("Monthly limit cannot be lower than daily limit.", type="negative")
                        return
                    res = await api_request(
                        "PUT",
                        "/api/org/quota",
                        token=get_ui_token(),
                        json={"daily_token_limit": d_limit, "monthly_token_limit": m_limit},
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    state["quota"] = res.data
                    ui.notify("Token limits updated.", type="positive")
                    render_quota_form.refresh()
                    await load_audit_logs()

                ui.button("Save Limits", icon="save", on_click=save_quota).classes(
                    "bg-blue-900 text-white"
                ).props("dense unelevated")
                ui.label(f"Last updated: {updated}").classes("text-xs text-slate-500 ml-auto")

        render_quota_form()

    # --- Departments Card ---
    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            with ui.column().classes("gap-0"):
                ui.label("Departments").classes("text-base font-bold text-slate-900")
                ui.label("Create or toggle operational departments in your organization.").classes(
                    "text-xs text-slate-500"
                )
            ui.button("Add Department", icon="add", on_click=open_add_dept).classes(
                "bg-blue-900 text-white"
            ).props("dense unelevated")

        @ui.refreshable
        def render_dept_list() -> None:
            depts: list[dict[str, Any]] = state["departments"]
            if not depts:
                ui.label("No departments found.").classes("text-sm text-slate-500")
                return
            with ui.row().classes(
                "w-full px-3 py-2 bg-slate-100 rounded-t-lg text-[11px] font-bold uppercase "
                "text-slate-600 no-wrap"
            ):
                ui.label("Code").classes("w-64")
                ui.label("Department Name").classes("flex-1")
                ui.label("Status").classes("w-24 text-center")
                ui.label("Action").classes("w-28 text-right")
            for dept in depts:
                is_active = bool(dept.get("is_active"))
                with ui.row().classes(
                    "w-full px-3 py-2 border-b border-slate-100 items-center no-wrap hover:bg-slate-50"
                ):
                    ui.label(str(dept.get("code", ""))).classes("w-64 text-xs font-mono text-slate-700")
                    ui.label(str(dept.get("name", ""))).classes("flex-1 text-sm text-slate-800")
                    with ui.row().classes("w-24 justify-center"):
                        ui.badge(
                            "Active" if is_active else "Inactive",
                            color="positive" if is_active else "grey-6",
                        ).classes("text-[11px]")
                    with ui.row().classes("w-28 justify-end"):
                        ui.button(
                            "Deactivate" if is_active else "Activate",
                            on_click=make_toggle_dept(dept),
                        ).props(
                            f"dense outline size=sm color={'negative' if is_active else 'positive'}"
                        )

        render_dept_list()

    # --- Collapsible Audit Logs ---
    async def load_audit_logs() -> None:
        res = await api_request("GET", "/api/org/audit-logs", token=get_ui_token(), params={"limit": 25})
        if bounce_if_unauthorized(res):
            return
        if res.ok and isinstance(res.data, list):
            state["audit_logs"] = res.data
            render_audit_logs.refresh()

    with ui.expansion("Recent Governance & Security Audit Logs (Latest 25)", icon="history").classes(
        "w-full bg-white border border-slate-200 rounded-xl shadow-none"
    ):
        ui.button("Refresh Logs", icon="refresh", on_click=load_audit_logs).props(
            "outline dense size=sm color=primary"
        ).classes("mb-3")

        @ui.refreshable
        def render_audit_logs() -> None:
            logs: list[dict[str, Any]] = state.get("audit_logs") or []
            if not logs:
                ui.label("No audit logs loaded yet.").classes("text-xs text-slate-500")
                return
            for entry in logs:
                with ui.row().classes(
                    "w-full px-2 py-1.5 border-b border-slate-100 items-center gap-3 text-xs wrap"
                ):
                    ui.label(format_timestamp(entry.get("created_at"))).classes(
                        "w-32 text-slate-500 font-mono"
                    )
                    ui.badge(str(entry.get("action", "")), color="blue-8").classes("text-[11px]")
                    ui.label(str(entry.get("resource_type", ""))).classes("text-slate-700")
                    ui.label(str(entry.get("actor_role", ""))).classes("text-slate-500")
                    ui.label(f"hash:{str(entry.get('entry_hash', ''))[:10]}").classes(
                        "ml-auto text-slate-400 font-mono"
                    )

        render_audit_logs()


def build_roles_grants_tab(
    state: dict[str, Any],
    reload_org_data: Callable[[], Awaitable[None]],
) -> None:
    """Render searchable Roles catalog, Cross-Department grants, and Scoped grants."""
    filters: dict[str, str] = {"role_q": "", "role_tier": "all", "grant_q": ""}
    role_err: dict[str, str] = {"text": ""}

    # --- Add Custom Role Dialog ---
    with ui.dialog() as add_role_dialog, ui.card().classes("w-full max-w-lg p-6"):
        ui.label("Create Custom Role").classes("text-lg font-bold text-slate-900")
        scope_sel = (
            ui.select(
                options={"department": "Department Role", "tenant": "Tenant-Wide Executive Role"},
                value="department",
                label="Scope",
            )
            .props("outlined dense")
            .classes("w-full")
        )
        dept_opts = {str(d["id"]): str(d["name"]) for d in state["departments"] if d.get("is_active")}
        role_dept_sel = (
            ui.select(options=dept_opts, label="Home Department (for department scope)")
            .props("outlined dense")
            .classes("w-full")
        )
        role_code_in = (
            ui.input(label="Role Code", placeholder="e.g. CELL_LEAD_ENG")
            .props("outlined dense")
            .classes("w-full")
        )
        role_name_in = (
            ui.input(label="Role Title", placeholder="e.g. Cell Lead Engineer")
            .props("outlined dense")
            .classes("w-full")
        )
        tier_sel = (
            ui.select(
                options={"staff": "Staff", "lead": "Lead", "executive": "Executive"},
                value="lead",
                label="Role Tier",
            )
            .props("outlined dense")
            .classes("w-full")
        )
        role_desc_in = ui.input(label="Description (optional)").props("outlined dense").classes("w-full")
        with ui.row().classes("gap-6"):
            can_upload_chk = ui.checkbox("Can upload documents", value=False)
            can_download_chk = ui.checkbox("Can download documents", value=True)

        @ui.refreshable
        def render_role_err() -> None:
            if role_err["text"]:
                ui.label(role_err["text"]).classes(
                    "text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded p-2 w-full"
                )

        render_role_err()

        def sync_scope_dept(_e: Any) -> None:
            if scope_sel.value == "tenant":
                role_dept_sel.disable()
                role_dept_sel.value = None
                tier_sel.value = "executive"
            else:
                role_dept_sel.enable()

        scope_sel.on("update:model-value", sync_scope_dept)

        async def submit_role() -> None:
            scope = str(scope_sel.value or "department")
            code = (role_code_in.value or "").strip().upper()
            name = (role_name_in.value or "").strip()
            if not _ROLE_CODE_RE.fullmatch(code):
                role_err["text"] = "Role code must be 2–64 chars (A–Z, 0–9, underscore)."
                render_role_err.refresh()
                return
            if len(name) < 2:
                role_err["text"] = "Role title must be at least 2 characters."
                render_role_err.refresh()
                return
            if scope == "department" and not role_dept_sel.value:
                role_err["text"] = "Select a department for department-scoped roles."
                render_role_err.refresh()
                return

            payload: dict[str, Any] = {
                "scope": scope,
                "department_id": role_dept_sel.value if scope == "department" else None,
                "code": code,
                "name": name,
                "description": (role_desc_in.value or "").strip() or None,
                "role_tier": str(tier_sel.value or "staff"),
                "can_upload": bool(can_upload_chk.value),
                "can_download": bool(can_download_chk.value),
            }
            save_role_btn.disable()
            try:
                res = await api_request("POST", "/api/org/roles", token=get_ui_token(), json=payload)
            finally:
                save_role_btn.enable()
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                role_err["text"] = res.detail
                render_role_err.refresh()
                return

            role_err["text"] = ""
            role_code_in.value = ""
            role_name_in.value = ""
            role_desc_in.value = ""
            add_role_dialog.close()
            ui.notify(f"Created role {code}.", type="positive")
            await reload_org_data()
            render_roles_section.refresh()
            render_cross_grants_section.refresh()
            render_scoped_grants_section.refresh()

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=add_role_dialog.close).props("flat color=grey-7")
            save_role_btn = ui.button("Create Role", icon="add", on_click=submit_role).classes(
                "bg-blue-900 text-white"
            )

    def make_role_flag_toggle(
        role: dict[str, Any], field_name: str
    ) -> Callable[[], Awaitable[None]]:
        async def _handler() -> None:
            new_val = not bool(role.get(field_name))
            res = await api_request(
                "PATCH",
                f"/api/org/roles/{role['id']}",
                token=get_ui_token(),
                json={field_name: new_val},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            ui.notify(
                f"Updated {role['name']} ({field_name}={new_val}). Affected sessions revoked.",
                type="positive",
            )
            await reload_org_data()
            render_roles_section.refresh()

        return _handler

    # --- Roles Card ---
    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            with ui.column().classes("gap-0"):
                ui.label("Roles & Capabilities").classes("text-base font-bold text-slate-900")
                ui.label(
                    "Search custom roles and toggle upload/download flags (changing a role revokes "
                    "active sessions for assigned staff)."
                ).classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2 wrap"):
                def on_role_q(e: Any) -> None:
                    filters["role_q"] = str(e.value or "").strip().lower()
                    render_roles_section.refresh()

                def on_role_tier(e: Any) -> None:
                    filters["role_tier"] = str(e.value or "all")
                    render_roles_section.refresh()

                ui.input(placeholder="Search role or dept...", on_change=on_role_q).props(
                    "outlined dense clearable"
                ).classes("w-52")
                ui.select(
                    options={
                        "all": "All Tiers",
                        "executive": "Executive",
                        "lead": "Lead",
                        "staff": "Staff",
                        "content_admin": "Content Admin",
                    },
                    value="all",
                    on_change=on_role_tier,
                ).props("outlined dense").classes("w-36")
                ui.button(
                    "New Role",
                    icon="add",
                    on_click=lambda: (
                        role_err.__setitem__("text", ""),
                        render_role_err.refresh(),
                        role_dept_sel.set_options(
                            {
                                str(d["id"]): str(d["name"])
                                for d in state["departments"]
                                if d.get("is_active")
                            }
                        ),
                        add_role_dialog.open(),
                    ),
                ).classes("bg-blue-900 text-white").props("dense unelevated")

        @ui.refreshable
        def render_roles_section() -> None:
            dept_map = build_dept_lookup(state["departments"])
            q = filters["role_q"]
            tier_f = filters["role_tier"]
            matched = [
                r
                for r in state["roles"]
                if r.get("role_tier") != "super_admin"
                and (tier_f == "all" or r.get("role_tier") == tier_f)
                and (
                    not q
                    or q in str(r.get("name", "")).lower()
                    or q in str(r.get("code", "")).lower()
                    or q in role_display_label(r, dept_map).lower()
                )
            ]
            shown = matched[:_MAX_VISIBLE_ROWS]
            ui.label(
                f"Showing {len(shown)} of {len(matched)} roles"
                + (" (narrow with search to see specific entries)" if len(matched) > _MAX_VISIBLE_ROWS else "")
            ).classes("text-xs text-slate-500 mb-2")
            with ui.row().classes(
                "w-full px-3 py-2 bg-slate-100 rounded-t-lg text-[11px] font-bold uppercase "
                "text-slate-600 no-wrap"
            ):
                ui.label("Role").classes("flex-1 min-w-[220px]")
                ui.label("Tier").classes("w-28 text-center")
                ui.label("Upload").classes("w-28 text-center")
                ui.label("Download").classes("w-28 text-center")
            for role in shown:
                is_sys = bool(role.get("is_system"))
                dept_id = role.get("department_id")
                dept_name = (
                    dept_map[str(dept_id)]["name"]
                    if dept_id and str(dept_id) in dept_map
                    else "Tenant-Wide"
                )
                with ui.row().classes(
                    "w-full px-3 py-2 border-b border-slate-100 items-center no-wrap hover:bg-slate-50"
                ):
                    with ui.column().classes("flex-1 min-w-[220px] gap-0"):
                        ui.label(str(role.get("name", ""))).classes("text-sm font-medium text-slate-800")
                        ui.label(f"{role.get('code', '')} · {dept_name}").classes(
                            "text-[11px] text-slate-500 font-mono"
                        )
                    with ui.row().classes("w-28 justify-center"):
                        ui.badge(
                            f"{role.get('role_tier', '')}{' (sys)' if is_sys else ''}",
                            color="amber-8" if role.get("role_tier") == "content_admin" else "blue-8",
                        ).classes("text-[11px]")
                    with ui.row().classes("w-28 justify-center"):
                        btn_up = ui.button(
                            "Yes" if role.get("can_upload") else "No",
                            on_click=make_role_flag_toggle(role, "can_upload"),
                        ).props(
                            f"dense outline size=sm color={'positive' if role.get('can_upload') else 'grey-6'}"
                        )
                        if is_sys:
                            btn_up.disable()
                    with ui.row().classes("w-28 justify-center"):
                        btn_dl = ui.button(
                            "Yes" if role.get("can_download") else "No",
                            on_click=make_role_flag_toggle(role, "can_download"),
                        ).props(
                            f"dense outline size=sm color={'positive' if role.get('can_download') else 'grey-6'}"
                        )
                        if is_sys:
                            btn_dl.disable()

        render_roles_section()

    # --- Cross-Department Grants ---
    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        ui.label("Cross-Department & Executive Read Grants").classes(
            "text-base font-bold text-slate-900"
        )
        ui.label(
            "Leave document types empty to allow all approved document types in the target department."
        ).classes("text-xs text-slate-500 mb-3")

        @ui.refreshable
        def render_cross_grants_section() -> None:
            dept_map = build_dept_lookup(state["departments"])
            role_map = build_role_lookup(state["roles"])
            custom_role_opts = {
                str(r["id"]): role_display_label(r, dept_map)
                for r in state["roles"]
                if not r.get("is_system") and r.get("role_tier") != "super_admin"
            }
            dept_opts = {str(d["id"]): str(d["name"]) for d in state["departments"]}

            with ui.row().classes("w-full items-end gap-3 mb-4 wrap"):
                src_role_sel = (
                    ui.select(options=custom_role_opts, label="Source Role", with_input=True)
                    .props("outlined dense")
                    .classes("min-w-[260px] flex-1")
                )
                grant_type_sel = (
                    ui.select(
                        options={
                            "cross_department": "Cross-Department",
                            "executive_scope": "Executive Scope",
                        },
                        value="cross_department",
                        label="Grant Type",
                    )
                    .props("outlined dense")
                    .classes("w-44")
                )
                tgt_dept_sel = (
                    ui.select(options=dept_opts, label="Target Department")
                    .props("outlined dense")
                    .classes("w-56")
                )
                doc_types_sel = (
                    ui.select(
                        options=DOC_TYPE_OPTIONS,
                        multiple=True,
                        value=[],
                        label="Doc Types (blank = all)",
                    )
                    .props("outlined dense use-chips")
                    .classes("min-w-[220px]")
                )

                async def save_cross_grant() -> None:
                    if not (src_role_sel.value and tgt_dept_sel.value):
                        ui.notify("Select both a source role and target department.", type="negative")
                        return
                    res = await api_request(
                        "POST",
                        "/api/org/cross-department-grants",
                        token=get_ui_token(),
                        json={
                            "source_role_id": src_role_sel.value,
                            "grant_type": str(grant_type_sel.value or "cross_department"),
                            "target_department_id": tgt_dept_sel.value,
                            "allowed_doc_types": list(doc_types_sel.value or []),
                            "can_download": True,
                            "can_search_rag": True,
                        },
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    ui.notify("Cross-department grant saved.", type="positive")
                    await reload_org_data()
                    render_cross_grants_section.refresh()

                ui.button("Save Grant", icon="link", on_click=save_cross_grant).classes(
                    "bg-teal-700 text-white"
                ).props("dense unelevated")

            def on_grant_q(e: Any) -> None:
                filters["grant_q"] = str(e.value or "").strip().lower()
                render_grant_rows.refresh()

            ui.input(placeholder="Filter existing grants by role or dept...", on_change=on_grant_q).props(
                "outlined dense clearable"
            ).classes("w-72 mb-2")

            def make_del_cross(grant_id: str) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    res = await api_request(
                        "DELETE",
                        f"/api/org/cross-department-grants/{grant_id}",
                        token=get_ui_token(),
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    ui.notify("Grant removed.", type="positive")
                    await reload_org_data()
                    render_cross_grants_section.refresh()

                return _handler

            @ui.refreshable
            def render_grant_rows() -> None:
                gq = filters["grant_q"]
                rows = []
                for g in state["cross_grants"]:
                    src_role = role_map.get(str(g.get("source_role_id")), {})
                    tgt_dept = dept_map.get(str(g.get("target_department_id")), {})
                    src_name = str(src_role.get("name", g.get("source_role_id")))
                    tgt_name = str(tgt_dept.get("name", g.get("target_department_id")))
                    if gq and gq not in src_name.lower() and gq not in tgt_name.lower():
                        continue
                    rows.append((g, src_name, tgt_name))

                ui.label(f"Showing {min(len(rows), _MAX_VISIBLE_ROWS)} of {len(rows)} grants").classes(
                    "text-xs text-slate-500 mb-1"
                )
                for g, src_name, tgt_name in rows[:_MAX_VISIBLE_ROWS]:
                    types = ", ".join(g.get("allowed_doc_types") or []) or "All doc types"
                    with ui.row().classes(
                        "w-full px-2 py-2 border-b border-slate-100 items-center gap-3 no-wrap text-xs"
                    ):
                        ui.label(src_name).classes("w-52 font-medium text-slate-800")
                        ui.badge(str(g.get("grant_type", "")), color="indigo").classes("text-[10px]")
                        ui.label(f"→ {tgt_name}").classes("w-52 text-slate-700")
                        ui.label(types).classes("flex-1 text-slate-500")
                        ui.button(
                            icon="delete",
                            on_click=make_del_cross(str(g["id"])),
                        ).props("flat dense round color=negative size=sm")

            render_grant_rows()

        render_cross_grants_section()

    # --- Scoped Grants ---
    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        ui.label("Project / Case Scoped Grants").classes("text-base font-bold text-slate-900")
        ui.label(
            "Bind a scope_key (e.g. project:press-x200 or patient:case-881) to a custom role."
        ).classes("text-xs text-slate-500 mb-3")

        @ui.refreshable
        def render_scoped_grants_section() -> None:
            dept_map = build_dept_lookup(state["departments"])
            role_map = build_role_lookup(state["roles"])
            custom_role_opts = {
                str(r["id"]): role_display_label(r, dept_map)
                for r in state["roles"]
                if not r.get("is_system") and r.get("role_tier") != "super_admin"
            }

            with ui.row().classes("w-full items-end gap-3 mb-4 wrap"):
                sc_role_sel = (
                    ui.select(options=custom_role_opts, label="Role", with_input=True)
                    .props("outlined dense")
                    .classes("min-w-[260px] flex-1")
                )
                sc_key_in = (
                    ui.input(label="Scope Key", placeholder="e.g. project:press-x200")
                    .props("outlined dense")
                    .classes("w-60")
                )

                async def save_scoped() -> None:
                    key = (sc_key_in.value or "").strip().lower()
                    if not sc_role_sel.value or not _SCOPE_KEY_RE.fullmatch(key):
                        ui.notify(
                            "Select a role and enter a lowercase scope_key (min 3 chars).",
                            type="negative",
                        )
                        return
                    res = await api_request(
                        "POST",
                        "/api/org/scoped-grants",
                        token=get_ui_token(),
                        json={
                            "role_id": sc_role_sel.value,
                            "scope_key": key,
                            "can_download": True,
                            "can_search_rag": True,
                        },
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    sc_key_in.value = ""
                    ui.notify(f"Scoped grant '{key}' saved.", type="positive")
                    await reload_org_data()
                    render_scoped_grants_section.refresh()

                ui.button("Bind Scope", icon="vpn_key", on_click=save_scoped).classes(
                    "bg-purple text-white"
                ).props("dense unelevated")

            def make_del_scoped(grant_id: str) -> Callable[[], Awaitable[None]]:
                async def _handler() -> None:
                    res = await api_request(
                        "DELETE",
                        f"/api/org/scoped-grants/{grant_id}",
                        token=get_ui_token(),
                    )
                    if bounce_if_unauthorized(res):
                        return
                    if not res.ok:
                        ui.notify(res.detail, type="negative")
                        return
                    ui.notify("Scoped grant removed.", type="positive")
                    await reload_org_data()
                    render_scoped_grants_section.refresh()

                return _handler

            grants: list[dict[str, Any]] = state["scoped_grants"]
            if not grants:
                ui.label("No scoped grants configured.").classes("text-xs text-slate-500")
                return
            for g in grants:
                r_obj = role_map.get(str(g.get("role_id")), {})
                subject = (
                    f"Role: {r_obj.get('name', g.get('role_id'))}"
                    if g.get("role_id")
                    else f"Employee ID: {g.get('employee_id')}"
                )
                with ui.row().classes(
                    "w-full px-2 py-2 border-b border-slate-100 items-center gap-3 text-xs"
                ):
                    ui.badge(str(g.get("scope_key", "")), color="purple").classes("text-xs")
                    ui.label(subject).classes("flex-1 text-slate-700")
                    ui.button(
                        icon="delete",
                        on_click=make_del_scoped(str(g["id"])),
                    ).props("flat dense round color=negative size=sm")

        render_scoped_grants_section()


def build_employees_tab(
    session: dict[str, Any],
    state: dict[str, Any],
    refresh_kpis: Callable[[], None],
    reload_org_data: Callable[[], Awaitable[None]],
) -> None:
    """Render Employees roster, passwordless onboarding, activation/reset codes, and status toggle."""
    my_emp_id = str(session.get("employee_id", ""))
    emp_search: dict[str, str] = {"q": ""}
    create_err: dict[str, str] = {"text": ""}
    otp_state: dict[str, str] = {"title": "", "code": "", "expires": "", "emp_code": ""}

    # --- One-Time Activation / Reset Code Dialog (shown once) ---
    with ui.dialog().props("persistent") as otp_dialog, ui.card().classes("w-full max-w-md p-6"):
        @ui.refreshable
        def render_otp_body() -> None:
            ui.label(otp_state["title"]).classes("text-lg font-bold text-slate-900")
            ui.label(
                "Share this single-use code directly with the employee. It cannot be viewed again "
                "after closing this dialog."
            ).classes("text-xs text-slate-600 mt-1")
            with ui.card().classes(
                "w-full p-4 my-3 bg-slate-900 text-white shadow-none items-center rounded-lg"
            ):
                ui.label(f"Employee ID: {otp_state['emp_code']}").classes("text-xs text-slate-300")
                ui.label(otp_state["code"]).classes(
                    "text-2xl font-mono font-bold tracking-widest text-emerald-300 mt-1"
                )
            ui.label(f"Expires: {otp_state['expires']}").classes("text-xs text-slate-500")

        render_otp_body()
        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("I Have Saved This Code", icon="check", on_click=otp_dialog.close).classes(
                "bg-blue-900 text-white"
            )

    def show_otp_dialog(title: str, emp_data: dict[str, Any]) -> None:
        otp_state["title"] = title
        otp_state["emp_code"] = str(emp_data.get("employee_code", ""))
        otp_state["code"] = str(emp_data.get("activation_code", ""))
        otp_state["expires"] = format_timestamp(emp_data.get("activation_expires_at"))
        render_otp_body.refresh()
        otp_dialog.open()

    # --- Onboard Employee Dialog ---
    with ui.dialog() as onboard_dialog, ui.card().classes("w-full max-w-lg p-6"):
        ui.label("Onboard New Employee").classes("text-lg font-bold text-slate-900")
        ui.label(
            "Creates the account without a password and issues a one-time activation code."
        ).classes("text-xs text-slate-500 mb-2")

        emp_code_in = (
            ui.input(label="Employee ID", placeholder="e.g. AST_ENG01")
            .props("outlined dense")
            .classes("w-full")
        )
        full_name_in = (
            ui.input(label="Full Name", placeholder="e.g. Aarav Patel")
            .props("outlined dense")
            .classes("w-full")
        )
        email_in = (
            ui.input(label="Work Email", placeholder="e.g. aarav@company.example")
            .props("outlined dense")
            .classes("w-full")
        )
        role_sel = (
            ui.select(options={}, label="Assigned Role", with_input=True)
            .props("outlined dense")
            .classes("w-full")
        )
        ttl_in = (
            ui.number(label="Activation Code TTL (hours)", value=48, min=1, max=168)
            .props("outlined dense")
            .classes("w-full")
        )

        @ui.refreshable
        def render_create_err() -> None:
            if create_err["text"]:
                ui.label(create_err["text"]).classes(
                    "text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded p-2 w-full"
                )

        render_create_err()

        async def submit_employee() -> None:
            e_code = (emp_code_in.value or "").strip().upper()
            full_name = (full_name_in.value or "").strip()
            email = (email_in.value or "").strip().lower()
            role_id = role_sel.value
            if not _EMP_CODE_RE.fullmatch(e_code):
                create_err["text"] = "Employee ID must be 2–64 chars (A–Z, 0–9, _, -)."
                render_create_err.refresh()
                return
            if len(full_name) < 2 or "@" not in email:
                create_err["text"] = "Enter a valid full name and email address."
                render_create_err.refresh()
                return
            if not role_id:
                create_err["text"] = "Select an assigned role."
                render_create_err.refresh()
                return

            role_map = build_role_lookup(state["roles"])
            chosen_role = role_map.get(str(role_id), {})
            # Auto-derive department_id directly from the selected role to prevent mismatches.
            dept_id = (
                chosen_role.get("department_id")
                if chosen_role.get("scope") == "department"
                else None
            )

            create_emp_btn.disable()
            try:
                res = await api_request(
                    "POST",
                    "/api/org/employees",
                    token=get_ui_token(),
                    json={
                        "employee_code": e_code,
                        "full_name": full_name,
                        "email": email,
                        "role_id": role_id,
                        "department_id": dept_id,
                        "activation_ttl_hours": int(ttl_in.value or 48),
                    },
                )
            finally:
                create_emp_btn.enable()
            if bounce_if_unauthorized(res):
                return
            if not res.ok or not isinstance(res.data, dict):
                create_err["text"] = res.detail
                render_create_err.refresh()
                return

            emp_code_in.value = ""
            full_name_in.value = ""
            email_in.value = ""
            create_err["text"] = ""
            onboard_dialog.close()
            await reload_org_data()
            refresh_kpis()
            render_emp_list.refresh()
            show_otp_dialog("Employee Created — One-Time Activation Code", res.data)

        with ui.row().classes("w-full justify-end gap-2 mt-4"):
            ui.button("Cancel", on_click=onboard_dialog.close).props("flat color=grey-7")
            create_emp_btn = ui.button("Create & Issue Code", icon="person_add", on_click=submit_employee).classes(
                "bg-blue-900 text-white"
            )

    def open_onboard_dialog() -> None:
        dept_map = build_dept_lookup(state["departments"])
        opts = {
            str(r["id"]): role_display_label(r, dept_map)
            for r in state["roles"]
            if r.get("role_tier") != "super_admin"
        }
        role_sel.set_options(opts)
        create_err["text"] = ""
        render_create_err.refresh()
        onboard_dialog.open()

    def make_reset_handler(emp: dict[str, Any]) -> Callable[[], Awaitable[None]]:
        async def _handler() -> None:
            res = await api_request(
                "POST",
                f"/api/org/employees/{emp['id']}/reset-code",
                token=get_ui_token(),
                json={"activation_ttl_hours": 24},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok or not isinstance(res.data, dict):
                ui.notify(res.detail, type="negative")
                return
            await reload_org_data()
            render_emp_list.refresh()
            show_otp_dialog("Password Reset Code Issued (Old Sessions Revoked)", res.data)

        return _handler

    def make_toggle_emp(emp: dict[str, Any]) -> Callable[[], Awaitable[None]]:
        async def _handler() -> None:
            target_active = not bool(emp.get("is_active"))
            res = await api_request(
                "PATCH",
                f"/api/org/employees/{emp['id']}",
                token=get_ui_token(),
                json={"is_active": target_active},
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok:
                ui.notify(res.detail, type="negative")
                return
            ui.notify(
                f"{emp['employee_code']} {'activated' if target_active else 'deactivated'}.",
                type="positive",
            )
            await reload_org_data()
            refresh_kpis()
            render_emp_list.refresh()

        return _handler

    with ui.card().classes("w-full p-5 bg-white border border-slate-200 shadow-none rounded-xl"):
        with ui.row().classes("w-full items-center justify-between mb-3 wrap"):
            with ui.column().classes("gap-0"):
                ui.label("Employee Roster").classes("text-base font-bold text-slate-900")
                ui.label(
                    "Passwordless onboarding, one-time password resets, and instant deactivation."
                ).classes("text-xs text-slate-500")
            with ui.row().classes("items-center gap-2 wrap"):
                def on_emp_q(e: Any) -> None:
                    emp_search["q"] = str(e.value or "").strip().lower()
                    render_emp_list.refresh()

                ui.input(placeholder="Search ID, name, or email...", on_change=on_emp_q).props(
                    "outlined dense clearable"
                ).classes("w-60")
                ui.button("Onboard Employee", icon="person_add", on_click=open_onboard_dialog).classes(
                    "bg-blue-900 text-white"
                ).props("dense unelevated")

        @ui.refreshable
        def render_emp_list() -> None:
            q = emp_search["q"]
            rows = [
                emp
                for emp in state["employees"]
                if not q
                or q in str(emp.get("employee_code", "")).lower()
                or q in str(emp.get("full_name", "")).lower()
                or q in str(emp.get("email", "")).lower()
            ]
            if not rows:
                ui.label("No employees match your filter.").classes("text-sm text-slate-500")
                return
            with ui.row().classes(
                "w-full px-3 py-2 bg-slate-100 rounded-t-lg text-[11px] font-bold uppercase "
                "text-slate-600 no-wrap"
            ):
                ui.label("Employee").classes("w-56")
                ui.label("Role & Department").classes("flex-1 min-w-[200px]")
                ui.label("Status").classes("w-36 text-center")
                ui.label("Actions").classes("w-48 text-right")
            for emp in rows:
                is_active = bool(emp.get("is_active"))
                is_activated = bool(emp.get("is_activated"))
                is_self = str(emp.get("id")) == my_emp_id
                is_content_admin = emp.get("role_tier") == "content_admin"
                with ui.row().classes(
                    "w-full px-3 py-2.5 border-b border-slate-100 items-center no-wrap hover:bg-slate-50"
                ):
                    with ui.column().classes("w-56 gap-0"):
                        ui.label(f"{emp.get('full_name', '')} ({emp.get('employee_code', '')})").classes(
                            "text-sm font-medium text-slate-800"
                        )
                        ui.label(str(emp.get("email", ""))).classes("text-[11px] text-slate-500")
                    with ui.column().classes("flex-1 min-w-[200px] gap-0"):
                        ui.label(f"{emp.get('role_name', '')} ({emp.get('role_tier', '')})").classes(
                            "text-xs font-medium text-slate-700"
                        )
                        ui.label(str(emp.get("department_name") or "Tenant-Wide")).classes(
                            "text-[11px] text-slate-500"
                        )
                    with ui.row().classes("w-36 justify-center gap-1 wrap"):
                        ui.badge(
                            "Active" if is_active else "Inactive",
                            color="positive" if is_active else "grey-6",
                        ).classes("text-[10px]")
                        ui.badge(
                            "Set" if is_activated else "Pending OTP",
                            color="teal-7" if is_activated else "warning",
                        ).classes("text-[10px]")
                    with ui.row().classes("w-48 justify-end gap-1 no-wrap"):
                        if not (is_self or is_content_admin):
                            reset_btn = ui.button(
                                "Reset",
                                icon="vpn_key",
                                on_click=make_reset_handler(emp),
                            ).props("dense outline size=sm color=primary")
                            if not is_active:
                                reset_btn.disable()
                        toggle_btn = ui.button(
                            "Off" if is_active else "On",
                            on_click=make_toggle_emp(emp),
                        ).props(
                            f"dense outline size=sm color={'negative' if is_active else 'positive'}"
                        )
                        if is_self:
                            toggle_btn.disable()

        render_emp_list()