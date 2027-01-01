import json
import re
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from app.ui.api_client import api_request
from app.ui.session_ui import clear_ui_session, get_ui_token, require_portal_session
from app.ui.theme import apply_page_theme, render_kpi_card, render_top_bar

_TENANT_CODE_RE = re.compile(r"^[A-Z0-9_-]{2,32}$")
_EMPLOYEE_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _format_expiry(raw: Any) -> str:
    """Format an ISO expiry timestamp into a readable offset-aware label."""
    if not raw:
        return "See server activation TTL policy"
    text = str(raw).strip()
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    return dt.strftime("%d %b %Y, %H:%M %Z").strip()


def _copy_to_clipboard_js(value: str) -> str:
    """Copy text safely using the Clipboard API with an execCommand fallback."""
    encoded = json.dumps(value)
    return (
        "(async () => {"
        f"  const text = {encoded};"
        "  try {"
        "    if (navigator.clipboard && window.isSecureContext) {"
        "      await navigator.clipboard.writeText(text);"
        "      return true;"
        "    }"
        "    const area = document.createElement('textarea');"
        "    area.value = text;"
        "    area.style.position = 'fixed';"
        "    area.style.opacity = '0';"
        "    document.body.appendChild(area);"
        "    area.focus();"
        "    area.select();"
        "    const ok = document.execCommand('copy');"
        "    document.body.removeChild(area);"
        "    return ok;"
        "  } catch (_) {"
        "    return false;"
        "  }"
        "})()"
    )


def register_super_admin_page() -> None:
    """Register the Platform Operator tenant management dashboard at /super-admin."""

    @ui.page("/super-admin")
    async def super_admin_page() -> RedirectResponse | None:
        session = await require_portal_session("/super-admin")
        if isinstance(session, RedirectResponse):
            return session

        apply_page_theme()
        render_top_bar(session, "Platform Operator Console · Tenants & Content Admin Onboarding")

        state: dict[str, Any] = {
            "tenants": [],
            "search": "",
            "status_filter": "all",
            "load_error": "",
        }

        def _redirect_unauthorized() -> None:
            clear_ui_session()
            ui.navigate.to("/")

        async def load_tenants() -> bool:
            token = get_ui_token()
            if not token:
                _redirect_unauthorized()
                return False

            result = await api_request("GET", "/api/platform/tenants", token=token)
            if result.status_code == 401:
                _redirect_unauthorized()
                return False
            if not result.ok or not isinstance(result.data, list):
                state["load_error"] = result.detail or "Failed to load tenant list."
                return False

            state["tenants"] = result.data
            state["load_error"] = ""
            return True

        token = get_ui_token()
        initial_res = await api_request("GET", "/api/platform/tenants", token=token)
        if initial_res.status_code == 401:
            clear_ui_session()
            return RedirectResponse("/", status_code=303)
        if initial_res.ok and isinstance(initial_res.data, list):
            state["tenants"] = initial_res.data
        else:
            state["load_error"] = initial_res.detail or "Failed to load tenant list."

        # --- Shared Dialog: One-Time Activation / Reset Code Display ---
        code_ctx: dict[str, str] = {
            "heading": "",
            "tenant_code": "",
            "tenant_name": "",
            "employee_code": "",
            "full_name": "",
            "activation_code": "",
            "expires_label": "",
        }

        def _clear_code_ctx() -> None:
            for key in code_ctx:
                code_ctx[key] = ""

        def show_one_time_code(
            *,
            heading: str,
            tenant_code: str,
            tenant_name: str,
            employee_code: str,
            full_name: str,
            activation_code: str,
            expires_at: Any,
        ) -> None:
            code_ctx["heading"] = heading
            code_ctx["tenant_code"] = tenant_code
            code_ctx["tenant_name"] = tenant_name
            code_ctx["employee_code"] = employee_code
            code_ctx["full_name"] = full_name
            code_ctx["activation_code"] = activation_code
            code_ctx["expires_label"] = _format_expiry(expires_at)
            render_code_body.refresh()
            code_dialog.open()

        with (
            ui.dialog().props("persistent") as code_dialog,
            ui.card().classes("w-full max-w-lg p-6 gap-3 glass-warm rounded-[16px]"),
        ):

            @ui.refreshable
            def render_code_body() -> None:
                if not code_ctx["activation_code"]:
                    return

                ui.label(code_ctx["heading"] or "One-Time Activation Code").classes(
                    "text-lg font-bold"
                ).style("color: var(--espresso);")
                with ui.row().classes(
                    "w-full p-3 rounded-lg items-start gap-2 no-wrap"
                ).style(
                    "background-color: var(--color-pending-bg); border: 1px solid rgba(146, 64, 14, 0.28); "
                    "color: var(--color-pending-text);"
                ):
                    ui.icon("warning_amber", size="xs").classes("mt-0.5 shrink-0").style(
                        "color: var(--color-pending-text);"
                    )
                    ui.label(
                        "Copy this one-time code now. It is stored hashed on the server "
                        "and cannot be viewed again after you close this dialog."
                    ).classes("text-xs leading-snug")

                with ui.column().classes("w-full gap-1 text-xs").style("color: var(--walnut);"):
                    org_text = f"{code_ctx['tenant_name']} ({code_ctx['tenant_code']})"
                    admin_text = code_ctx["employee_code"]
                    if code_ctx["full_name"]:
                        admin_text = f"{code_ctx['full_name']} ({code_ctx['employee_code']})"
                    ui.label(f"Organization: {org_text}").classes("font-medium")
                    ui.label(f"Content Admin: {admin_text}").classes("font-medium")
                    ui.label(f"Expires: {code_ctx['expires_label']}").classes("rag-tabular").style(
                        "color: var(--sand);"
                    )

                with ui.row().classes(
                    "w-full p-4 rounded-xl items-center justify-between gap-3 no-wrap"
                ).style(
                    "background-color: var(--espresso); "
                    "border: 1px solid rgba(154, 107, 67, 0.4);"
                ):
                    ui.label(code_ctx["activation_code"]).classes(
                        "text-xl rag-mono font-bold tracking-widest select-all"
                    ).style("color: var(--bronze-soft);")

                    async def copy_code_only() -> None:
                        copied = await ui.run_javascript(
                            _copy_to_clipboard_js(code_ctx["activation_code"]),
                            timeout=5.0,
                        )
                        if copied:
                            ui.notify("One-time code copied.", type="positive")
                        else:
                            ui.notify(
                                "Copy blocked — select and copy the code manually.",
                                type="warning",
                            )

                    ui.button("Copy Code", icon="content_copy", on_click=copy_code_only).props(
                        "outline dense no-caps"
                    ).classes("rounded-lg px-2.5 text-xs").style(
                        "color: #F5F5F4; border-color: rgba(245, 236, 227, 0.35);"
                    )

                async def copy_handoff_message() -> None:
                    msg = (
                        f"Your Content Admin account is ready for {code_ctx['tenant_name']}.\n"
                        f"Tenant Code: {code_ctx['tenant_code']}\n"
                        f"Employee ID: {code_ctx['employee_code']}\n"
                        f"One-Time Code: {code_ctx['activation_code']}\n"
                        f"Expires: {code_ctx['expires_label']}\n\n"
                        "Open the sign-in page, select Activate / Reset, and set your private "
                        "password (8+ characters)."
                    )
                    copied = await ui.run_javascript(_copy_to_clipboard_js(msg), timeout=5.0)
                    if copied:
                        ui.notify("Handoff message copied.", type="positive")
                    else:
                        ui.notify("Copy blocked — copy the details manually.", type="warning")

                with ui.row().classes("w-full items-center justify-between gap-2 mt-2 wrap"):
                    ui.button(
                        "Copy Handoff Message",
                        icon="mark_email_read",
                        on_click=copy_handoff_message,
                    ).props("outline dense no-caps").classes("rounded-lg px-3").style(
                        "color: var(--bronze); border-color: rgba(181, 116, 0, 0.45);"
                    )
                    ui.button("Done", icon="check", on_click=code_dialog.close).props(
                        "unelevated no-caps"
                    ).classes("px-4 rounded-lg text-white font-semibold").style(
                        "background-color: var(--espresso);"
                    )

            render_code_body()

        code_dialog.on("hide", _clear_code_ctx)

        # --- Dialog 1: Create Tenant + Initial Content Admin ---
        create_error: dict[str, str] = {"text": ""}
        with (
            ui.dialog() as create_dialog,
            ui.card().classes("w-full max-w-lg p-6 gap-2 glass-warm rounded-[16px]"),
        ):
            ui.label("Add New Tenant Company").classes("text-lg font-bold").style(
                "color: var(--espresso);"
            )
            ui.label(
                "Create an isolated company along with its first Content Admin account. "
                "A one-time activation code will be generated so the admin sets their own "
                "private password."
            ).classes("text-xs mb-1 leading-relaxed").style("color: var(--sand);")

            ui.label("Company Details").classes(
                "text-[11px] font-bold uppercase tracking-wider mt-1"
            ).style("color: var(--sand);")
            new_code_input = (
                ui.input(
                    label="Tenant Code (uppercase letters, digits, _ or -)",
                    placeholder="e.g. COMP004",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full rag-mono")
            )
            new_name_input = (
                ui.input(
                    label="Company Name",
                    placeholder="e.g. Helios Precision Pvt. Ltd.",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )

            ui.separator().classes("my-2").style("background-color: var(--border-hairline);")
            ui.label("First Content Admin").classes(
                "text-[11px] font-bold uppercase tracking-wider"
            ).style("color: var(--sand);")
            admin_code_input = (
                ui.input(
                    label="Content Admin Employee ID",
                    placeholder="e.g. HEL_CADMIN",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full rag-mono")
            )
            admin_name_input = (
                ui.input(
                    label="Content Admin Full Name",
                    placeholder="e.g. Aarav Shah",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )
            admin_email_input = (
                ui.input(
                    label="Content Admin Email",
                    placeholder="e.g. aarav@helios.example",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )

            @ui.refreshable
            def render_create_error() -> None:
                if create_error["text"]:
                    ui.label(create_error["text"]).classes(
                        "text-xs rounded-lg p-2.5 w-full"
                    ).style(
                        "color: var(--color-denied-text); background-color: var(--color-denied-bg); "
                        "border: 1px solid rgba(153, 27, 27, 0.28);"
                    )

            render_create_error()

            async def handle_create_tenant() -> None:
                code = (new_code_input.value or "").strip().upper()
                name = (new_name_input.value or "").strip()
                admin_emp_code = (admin_code_input.value or "").strip().upper()
                admin_full_name = (admin_name_input.value or "").strip()
                admin_email = (admin_email_input.value or "").strip().lower()

                if not _TENANT_CODE_RE.fullmatch(code):
                    create_error["text"] = (
                        "Tenant code must be 2–32 chars using A–Z, 0–9, underscore, or hyphen."
                    )
                    render_create_error.refresh()
                    return
                if len(name) < 2 or len(name) > 255:
                    create_error["text"] = "Company name must be between 2 and 255 characters."
                    render_create_error.refresh()
                    return
                if not _EMPLOYEE_CODE_RE.fullmatch(admin_emp_code):
                    create_error["text"] = (
                        "Content Admin Employee ID must be 2–64 chars using letters, digits, "
                        "dot, underscore, or hyphen."
                    )
                    render_create_error.refresh()
                    return
                if len(admin_full_name) < 2 or len(admin_full_name) > 255:
                    create_error["text"] = (
                        "Content Admin full name must be between 2 and 255 characters."
                    )
                    render_create_error.refresh()
                    return
                if not _EMAIL_RE.fullmatch(admin_email):
                    create_error["text"] = "Enter a valid Content Admin email address."
                    render_create_error.refresh()
                    return

                payload: dict[str, Any] = {
                    "code": code,
                    "name": name,
                    "admin_employee_code": admin_emp_code,
                    "admin_full_name": admin_full_name,
                    "admin_email": admin_email,
                }

                create_btn.disable()
                create_btn.props(add="loading")
                try:
                    res = await api_request(
                        "POST",
                        "/api/platform/tenants",
                        token=get_ui_token(),
                        json=payload,
                    )
                finally:
                    create_btn.props(remove="loading")
                    create_btn.enable()

                if res.status_code == 401:
                    _redirect_unauthorized()
                    return
                if not res.ok:
                    create_error["text"] = res.detail or "Could not create tenant."
                    render_create_error.refresh()
                    return

                create_error["text"] = ""
                new_code_input.value = ""
                new_name_input.value = ""
                admin_code_input.value = ""
                admin_name_input.value = ""
                admin_email_input.value = ""
                create_dialog.close()

                await load_tenants()
                render_kpis.refresh()
                render_table.refresh()

                data = res.data if isinstance(res.data, dict) else {}
                otp = str(data.get("activation_code") or "")
                raw_admin = data.get("content_admin")
                admin_info = raw_admin if isinstance(raw_admin, dict) else {}
                if otp:
                    ui.notify(f"Created tenant {code} and initial Content Admin.", type="positive")
                    show_one_time_code(
                        heading="Tenant Created · First Content Admin Code",
                        tenant_code=code,
                        tenant_name=name,
                        employee_code=str(admin_info.get("employee_code") or admin_emp_code),
                        full_name=str(admin_info.get("full_name") or admin_full_name),
                        activation_code=otp,
                        expires_at=data.get("activation_expires_at"),
                    )
                else:
                    ui.notify(
                        f"Created tenant {code}, but no activation code was returned. "
                        "Update POST /api/platform/tenants to provision the starter Content Admin.",
                        type="warning",
                    )

            with ui.row().classes("w-full justify-end gap-2 mt-4"):
                ui.button("Cancel", on_click=create_dialog.close).props("flat no-caps").style(
                    "color: var(--sand);"
                )
                create_btn = (
                    ui.button("Create Tenant", icon="add_business", on_click=handle_create_tenant)
                    .props("unelevated no-caps")
                    .classes("px-4 rounded-lg text-white font-semibold")
                    .style("background-color: var(--espresso);")
                )

        # --- Dialog 2: Lockout Recovery / Replace Content Admin ---
        pending_reset: dict[str, Any] = {"tenant": None, "error": ""}
        with (
            ui.dialog() as reset_dialog,
            ui.card().classes("w-full max-w-md p-6 gap-3 glass-warm rounded-[16px]"),
        ):
            ui.label("Reset or Replace Content Admin").classes("text-lg font-bold").style(
                "color: var(--espresso);"
            )

            @ui.refreshable
            def render_reset_header() -> None:
                tenant = pending_reset["tenant"]
                if tenant is None:
                    return
                ui.label(
                    f"Issue a one-time password reset code for {tenant['name']} ({tenant['code']})."
                ).classes("text-xs").style("color: var(--walnut);")
                ui.label(
                    "Leave New Full Name and New Email blank for a normal password reset. "
                    "Fill both to deactivate the outgoing Content Admin and create a replacement "
                    "while keeping past audit logs intact."
                ).classes("text-[11px] leading-snug").style("color: var(--sand);")

            render_reset_header()

            reset_emp_input = (
                ui.input(
                    label="Employee ID (optional)",
                    placeholder="e.g. AST_CADMIN",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full rag-mono")
            )
            reset_name_input = (
                ui.input(
                    label="New Full Name (only if replacing admin)",
                    placeholder="e.g. Priya Nair",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )
            reset_email_input = (
                ui.input(
                    label="New Email (only if replacing admin)",
                    placeholder="e.g. priya@company.example",
                )
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )

            @ui.refreshable
            def render_reset_error() -> None:
                if pending_reset["error"]:
                    ui.label(pending_reset["error"]).classes(
                        "text-xs rounded-lg p-2.5 w-full"
                    ).style(
                        "color: #8A3A32; background-color: #F9ECEA; "
                        "border: 1px solid rgba(138, 58, 50, 0.28);"
                    )

            render_reset_error()

            async def confirm_reset_code() -> None:
                tenant = pending_reset["tenant"]
                if tenant is None:
                    reset_dialog.close()
                    return

                emp_code = (reset_emp_input.value or "").strip().upper()
                new_full_name = (reset_name_input.value or "").strip()
                new_email = (reset_email_input.value or "").strip().lower()

                if emp_code and not _EMPLOYEE_CODE_RE.fullmatch(emp_code):
                    pending_reset["error"] = (
                        "Employee ID must be 2–64 chars using letters, digits, dot, "
                        "underscore, or hyphen."
                    )
                    render_reset_error.refresh()
                    return

                if bool(new_full_name) != bool(new_email):
                    pending_reset["error"] = (
                        "Enter both New Full Name and New Email to replace the Content Admin, "
                        "or leave both blank for a password reset."
                    )
                    render_reset_error.refresh()
                    return

                if new_full_name and len(new_full_name) < 2:
                    pending_reset["error"] = "New Full Name must be at least 2 characters."
                    render_reset_error.refresh()
                    return

                if new_email and not _EMAIL_RE.fullmatch(new_email):
                    pending_reset["error"] = "Enter a valid New Email address."
                    render_reset_error.refresh()
                    return

                payload: dict[str, Any] = {}
                if emp_code:
                    payload["employee_code"] = emp_code
                if new_full_name and new_email:
                    payload["full_name"] = new_full_name
                    payload["email"] = new_email

                reset_submit_btn.disable()
                reset_submit_btn.props(add="loading")
                try:
                    res = await api_request(
                        "POST",
                        f"/api/platform/tenants/{tenant['id']}/content-admin/reset-code",
                        token=get_ui_token(),
                        json=payload,
                    )
                finally:
                    reset_submit_btn.props(remove="loading")
                    reset_submit_btn.enable()

                if res.status_code == 401:
                    _redirect_unauthorized()
                    return
                if not res.ok:
                    pending_reset["error"] = (
                        res.detail or "Could not issue Content Admin reset code."
                    )
                    render_reset_error.refresh()
                    return

                data = res.data if isinstance(res.data, dict) else {}
                otp = str(data.get("activation_code") or "")
                if not otp:
                    pending_reset["error"] = "Server response did not include a one-time code."
                    render_reset_error.refresh()
                    return

                raw_admin = data.get("content_admin")
                admin_info = raw_admin if isinstance(raw_admin, dict) else {}
                is_replacement = bool(new_full_name and new_email)

                reset_emp_input.value = ""
                reset_name_input.value = ""
                reset_email_input.value = ""
                pending_reset["error"] = ""
                reset_dialog.close()

                show_one_time_code(
                    heading=(
                        "Content Admin Replaced · One-Time Activation Code"
                        if is_replacement
                        else "Lockout Recovery · One-Time Reset Code"
                    ),
                    tenant_code=str(data.get("tenant_code") or tenant["code"]),
                    tenant_name=str(tenant["name"]),
                    employee_code=str(
                        admin_info.get("employee_code") or data.get("employee_code") or emp_code
                    ),
                    full_name=str(admin_info.get("full_name") or data.get("full_name") or ""),
                    activation_code=otp,
                    expires_at=data.get("activation_expires_at"),
                )
                await load_tenants()
                render_kpis.refresh()
                render_table.refresh()

            with ui.row().classes("w-full justify-end gap-2 mt-2"):
                ui.button("Cancel", on_click=reset_dialog.close).props("flat no-caps").style(
                    "color: var(--sand);"
                )
                reset_submit_btn = (
                    ui.button("Issue Reset Code", icon="vpn_key", on_click=confirm_reset_code)
                    .props("unelevated no-caps")
                    .classes("px-4 rounded-lg text-white font-semibold")
                    .style("background-color: var(--espresso);")
                )

        # --- Dialog 3: Confirm Deactivation ---
        pending_deactivate: dict[str, Any] = {"tenant": None}
        with (
            ui.dialog() as deactivate_dialog,
            ui.card().classes("w-full max-w-md p-6 glass-warm rounded-[16px]"),
        ):
            ui.label("Deactivate Tenant?").classes("text-lg font-bold").style(
                "color: var(--espresso);"
            )

            @ui.refreshable
            def render_deactivate_text() -> None:
                tenant = pending_deactivate["tenant"]
                if tenant is None:
                    return
                ui.label(
                    f"Deactivating {tenant['name']} ({tenant['code']}) will block new logins "
                    "for this company immediately."
                ).classes("text-sm leading-relaxed").style("color: var(--walnut);")

            render_deactivate_text()

            async def confirm_deactivate() -> None:
                tenant = pending_deactivate["tenant"]
                if tenant is None:
                    deactivate_dialog.close()
                    return
                deactivate_confirm_btn.disable()
                deactivate_confirm_btn.props(add="loading")
                try:
                    deactivate_dialog.close()
                    await toggle_tenant_status(tenant, target_active=False)
                finally:
                    deactivate_confirm_btn.props(remove="loading")
                    deactivate_confirm_btn.enable()

            with ui.row().classes("w-full justify-end gap-2 mt-4"):
                ui.button("Cancel", on_click=deactivate_dialog.close).props("flat no-caps").style(
                    "color: var(--sand);"
                )
                deactivate_confirm_btn = (
                    ui.button("Deactivate", icon="block", on_click=confirm_deactivate)
                    .props("unelevated no-caps")
                    .classes("px-4 rounded-lg text-white font-semibold")
                    .style("background-color: #8A3A32;")
                )

        async def toggle_tenant_status(tenant: dict[str, Any], *, target_active: bool) -> None:
            res = await api_request(
                "PATCH",
                f"/api/platform/tenants/{tenant['id']}",
                token=get_ui_token(),
                json={"is_active": target_active},
            )
            if res.status_code == 401:
                _redirect_unauthorized()
                return
            if not res.ok:
                ui.notify(res.detail or "Status update failed.", type="negative")
                return

            verb = "activated" if target_active else "deactivated"
            ui.notify(f"{tenant['code']} {verb}.", type="positive")
            await load_tenants()
            render_kpis.refresh()
            render_table.refresh()

        def make_toggle_handler(
            tenant: dict[str, Any],
        ) -> Callable[[], Coroutine[Any, Any, None]]:
            async def _handler() -> None:
                if tenant["is_active"]:
                    pending_deactivate["tenant"] = tenant
                    render_deactivate_text.refresh()
                    deactivate_dialog.open()
                else:
                    await toggle_tenant_status(tenant, target_active=True)

            return _handler

        def make_reset_handler(tenant: dict[str, Any]) -> Callable[[], None]:
            def _handler() -> None:
                pending_reset["tenant"] = tenant
                pending_reset["error"] = ""
                reset_emp_input.value = ""
                reset_name_input.value = ""
                reset_email_input.value = ""
                render_reset_header.refresh()
                render_reset_error.refresh()
                reset_dialog.open()

            return _handler

        async def refresh_all() -> None:
            refresh_btn.disable()
            refresh_btn.props(add="loading")
            try:
                state["search"] = ""
                state["status_filter"] = "all"
                search_input.value = ""
                status_select.value = "all"
                ok = await load_tenants()
                render_kpis.refresh()
                render_table.refresh()
                if ok:
                    ui.notify("Tenant list refreshed.", type="info")
            finally:
                refresh_btn.props(remove="loading")
                refresh_btn.enable()

        def open_create_dialog() -> None:
            create_error["text"] = ""
            render_create_error.refresh()
            create_dialog.open()

        # --- Main Content ---
        with ui.column().classes("w-full max-w-7xl mx-auto p-6 gap-6"):

            @ui.refreshable
            def render_kpis() -> None:
                tenants: list[dict[str, Any]] = state["tenants"]
                total = len(tenants)
                active = sum(1 for t in tenants if t.get("is_active"))
                inactive = total - active
                active_emps = sum(int(t.get("active_employee_count", 0)) for t in tenants)
                with ui.row().classes("w-full gap-4 wrap"):
                    render_kpi_card("Total Tenants", total, "domain")
                    render_kpi_card("Active Tenants", active, "check_circle")
                    render_kpi_card("Inactive Tenants", inactive, "pause_circle")
                    render_kpi_card("Active Employees", active_emps, "groups")

            render_kpis()

            with ui.card().classes("w-full p-5 rag-card"):
                with ui.row().classes("w-full items-center justify-between gap-3 mb-4 wrap"):
                    with ui.column().classes("gap-0"):
                        ui.label("Registered Organizations").classes("text-lg font-bold").style(
                            "color: var(--espresso);"
                        )
                        ui.label(
                            "Scoped to tenant lifecycle, headcounts, and Content Admin "
                            "onboarding/recovery — zero access to company files, chats, "
                            "or feedback."
                        ).classes("text-xs").style("color: var(--sand);")

                    with ui.row().classes("items-center gap-2 wrap"):

                        def on_search(e: Any) -> None:
                            state["search"] = str(e.value or "").strip().lower()
                            render_table.refresh()

                        def on_status(e: Any) -> None:
                            state["status_filter"] = str(e.value or "all")
                            render_table.refresh()

                        search_input = ui.input(
                            placeholder="Search code or name...",
                            on_change=on_search,
                        ).props("outlined dense clearable bg-color=white").classes("w-56")

                        status_select = ui.select(
                            options={
                                "all": "All Statuses",
                                "active": "Active",
                                "inactive": "Inactive",
                            },
                            value="all",
                            on_change=on_status,
                        ).props("outlined dense bg-color=white").classes("w-36")

                        refresh_btn = (
                            ui.button("Refresh", icon="refresh", on_click=refresh_all)
                            .props("outline dense no-caps")
                            .classes("px-3 rounded-lg")
                            .style(
                                "color: var(--espresso); "
                                "border-color: var(--border-hairline);"
                            )
                        )
                        ui.button(
                            "Add Tenant",
                            icon="add_business",
                            on_click=open_create_dialog,
                        ).props("dense unelevated no-caps").classes(
                            "px-3.5 rounded-lg text-white font-semibold"
                        ).style("background-color: var(--espresso);")

                @ui.refreshable
                def render_table() -> None:
                    if state["load_error"]:
                        ui.label(state["load_error"]).classes(
                            "text-sm rounded-lg p-3 w-full"
                        ).style(
                            "color: #8A3A32; background-color: #F9ECEA; "
                            "border: 1px solid rgba(138, 58, 50, 0.28);"
                        )
                        return

                    query = state["search"]
                    status_filter = state["status_filter"]
                    filtered = [
                        t
                        for t in state["tenants"]
                        if (
                            status_filter == "all"
                            or (status_filter == "active" and t.get("is_active"))
                            or (status_filter == "inactive" and not t.get("is_active"))
                        )
                        and (
                            not query
                            or query in str(t.get("code", "")).lower()
                            or query in str(t.get("name", "")).lower()
                        )
                    ]

                    if not filtered:
                        with ui.column().classes("w-full items-center py-8 gap-1"):
                            ui.icon("search_off", size="md").style("color: var(--sand);")
                            ui.label("No tenants match the current filter.").classes(
                                "text-sm"
                            ).style("color: var(--sand);")
                        return

                    with (
                        ui.element("div").classes("w-full overflow-x-auto"),
                        ui.column().classes("w-full min-w-[820px] gap-0"),
                    ):
                        with ui.row().classes(
                            "w-full px-3 py-2.5 rounded-t-lg text-[11px] font-bold "
                            "uppercase tracking-wider items-center no-wrap"
                        ).style(
                            "background-color: var(--surface-subtle); "
                            "color: var(--sand); "
                            "border-bottom: 1px solid var(--border-hairline);"
                        ):
                            ui.label("Code").classes("w-28")
                            ui.label("Company Name").classes("flex-1 min-w-[200px]")
                            ui.label("Status").classes("w-24 text-center")
                            ui.label("Total Staff").classes("w-24 text-right")
                            ui.label("Active Staff").classes("w-24 text-right")
                            ui.label("Actions").classes("w-64 text-right")

                        for row in filtered:
                            is_active = bool(row.get("is_active"))
                            pill_style = (
                                "background-color: var(--color-approved-bg); color: #3F5E45; "
                                "border: 1px solid rgba(22, 101, 52, 0.22);"
                                if is_active
                                else "background-color: var(--surface-subtle); color: var(--sand); "
                                "border: 1px solid rgba(120, 113, 108, 0.22);"
                            )
                            toggle_style = (
                                "color: #8A3A32; border-color: rgba(138, 58, 50, 0.35);"
                                if is_active
                                else "color: #3F5E45; border-color: rgba(63, 94, 69, 0.35);"
                            )
                            with ui.row().classes(
                                "w-full px-3 py-3 items-center no-wrap transition-colors"
                            ).style(
                                "border-bottom: 1px solid var(--border-hairline);"
                            ):
                                ui.label(str(row.get("code", ""))).classes(
                                    "w-28 text-sm rag-mono font-semibold"
                                ).style("color: var(--espresso);")
                                ui.label(str(row.get("name", ""))).classes(
                                    "flex-1 min-w-[200px] text-sm truncate"
                                ).style("color: var(--walnut);")
                                with ui.row().classes("w-24 justify-center"):
                                    ui.label("Active" if is_active else "Inactive").classes(
                                        "rag-status-pill"
                                    ).style(pill_style)
                                ui.label(str(row.get("employee_count", 0))).classes(
                                    "w-24 text-right text-sm rag-tabular"
                                ).style("color: var(--walnut);")
                                ui.label(str(row.get("active_employee_count", 0))).classes(
                                    "w-24 text-right text-sm font-semibold rag-tabular"
                                ).style("color: var(--espresso);")
                                with ui.row().classes("w-64 justify-end gap-1.5 no-wrap"):
                                    reset_btn = (
                                        ui.button(
                                            "Reset Admin",
                                            icon="vpn_key",
                                            on_click=make_reset_handler(row),
                                        )
                                        .props("dense outline no-caps size=sm")
                                        .classes("rounded-lg px-2")
                                        .style(
                                            "color: var(--bronze); "
                                            "border-color: rgba(154, 107, 67, 0.42);"
                                        )
                                    )
                                    if not is_active:
                                        reset_btn.disable()
                                        with reset_btn:
                                            ui.tooltip(
                                                "Activate tenant before issuing a reset code"
                                            )
                                    ui.button(
                                        "Deactivate" if is_active else "Activate",
                                        icon="block" if is_active else "check_circle",
                                        on_click=make_toggle_handler(row),
                                    ).props("dense outline no-caps size=sm").classes(
                                        "rounded-lg px-2"
                                    ).style(toggle_style)

                render_table()
        return None