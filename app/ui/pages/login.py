from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import ui

from app.ui.api_client import api_request
from app.ui.session_ui import fetch_live_session, save_ui_session
from app.ui.theme import apply_page_theme

_BRAND_PANEL_STYLE = (
    "background-image: radial-gradient(rgba(250, 247, 242, 0.14) 1px, transparent 1px);"
    "background-size: 20px 20px;"
)


def register_login_page() -> None:
    """Register the public login and self-service password activation page at /."""

    @ui.page("/")
    async def login_page() -> RedirectResponse | None:
        live = await fetch_live_session()
        if live is not None:
            return RedirectResponse(str(live.get("workspace_route") or "/"), status_code=303)

        apply_page_theme()
        feedback: dict[str, Any] = {"tone": "", "message": ""}

        with (
            ui.element("div").classes(
                "w-full min-h-screen flex items-center justify-center p-4 sm:p-8"
            ),
            ui.element("div").classes(
                "w-full max-w-[920px] grid grid-cols-1 md:grid-cols-12 "
                "rounded-[16px] overflow-hidden"
            ).style(
                "box-shadow: 0 20px 50px rgba(44, 33, 25, 0.14); "
                "border: 1px solid rgba(208, 194, 175, 0.55);"
            ),
        ):
            # --- Left Brand Panel (42% / 5 cols) ---
                # --- Left Brand Panel (42% / 5 cols) ---
                with ui.column().classes(
                    "md:col-span-5 glass-espresso p-8 sm:p-10 justify-between gap-8"
                ).style(_BRAND_PANEL_STYLE):
                    with ui.row().classes("items-center gap-3 no-wrap"):
                        with ui.element("div").classes(
                            "w-9 h-9 rounded-lg flex items-center justify-center shrink-0"
                        ).style(
                            "background-color: rgba(154, 107, 67, 0.24); "
                            "border: 1px solid rgba(154, 107, 67, 0.5);"
                        ):
                            ui.icon("verified_user", size="xs").style("color: #F5ECE3;")
                        ui.label("Agentic RAG").classes(
                            "text-sm font-semibold tracking-wide"
                        ).style("color: #FAF7F2;")

                    with ui.column().classes("gap-3"):
                        ui.label("Multi-Tenant\nKnowledge Workspace").classes(
                            "text-2xl sm:text-3xl font-bold leading-tight whitespace-pre-line"
                        ).style("color: #FAF7F2;")
                        ui.label(
                            "Where your organization's knowledge comes together—clear, grounded, and always within reach."
                        ).classes("text-sm leading-relaxed").style(
                            "color: rgba(250, 247, 242, 0.72);"
                        )

                    ui.label("Workspace").classes(
                        "text-[11px] rag-mono"
                    ).style("color: rgba(245, 236, 227, 0.55);")

                # --- Right Auth Form Panel (58% / 7 cols) ---
                with (
                    ui.column().classes(
                        "md:col-span-7 glass-warm p-6 sm:p-10 items-center justify-center"
                    ),
                    ui.column().classes("w-full max-w-[360px] gap-0"),
                ):

                    @ui.refreshable
                    def render_alert() -> None:
                        msg = feedback["message"]
                        if not msg:
                            return
                            tone = feedback["tone"]
                            if tone == "error":
                                bg, fg, bd, icon = (
                                    "#F9ECEA",
                                    "#8A3A32",
                                    "rgba(138, 58, 50, 0.28)",
                                    "error_outline",
                                )
                            else:
                                bg, fg, bd, icon = (
                                    "#EDF3EE",
                                    "#3F5E45",
                                    "rgba(63, 94, 69, 0.28)",
                                    "check_circle",
                                )
                            with ui.row().classes(
                                "w-full p-3 mb-3 rounded-lg items-start gap-2 no-wrap"
                            ).style(
                                f"background-color: {bg}; color: {fg}; border: 1px solid {bd};"
                            ):
                                ui.icon(icon, size="xs").classes("mt-0.5 shrink-0")
                                ui.label(msg).classes("text-xs leading-snug")

                        def set_alert(tone: str, message: str) -> None:
                            feedback["tone"] = tone
                            feedback["message"] = message
                            render_alert.refresh()

                        with ui.tabs().classes("w-full mb-4").props(
                            "dense align=justify indicator-color=secondary active-color=primary"
                        ).style("border-bottom: 1px solid var(--border-hairline);") as tabs:
                            sign_in_tab = ui.tab("Sign In", icon="login").props("no-caps")
                            activate_tab = ui.tab("Activate / Reset", icon="vpn_key").props(
                                "no-caps"
                            )

                        render_alert()

                        with ui.tab_panels(tabs, value=sign_in_tab).classes(
                            "w-full bg-transparent"
                        ):
                            # --- Panel 1: Sign In ---
                            with ui.tab_panel(sign_in_tab).classes("p-0 gap-3"):
                                ui.label(
                                    "Leave Tenant Code blank for the Platform Operator, or enter "
                                    "your company code."
                                ).classes("text-xs leading-relaxed").style("color: var(--sand);")

                                tenant_input = (
                                    ui.input(
                                        label="Tenant Code",
                                    )
                                    .props("outlined dense clearable bg-color=white")
                                    .classes("w-full rag-mono")
                                )
                                code_input = (
                                    ui.input(
                                        label="Employee ID / Operator Code",
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full rag-mono")
                                )
                                password_input = (
                                    ui.input(
                                        label="Password",
                                        password=True,
                                        password_toggle_button=True,
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full")
                                )

                                sign_in_btn = (
                                    ui.button("Sign In", icon="login")
                                    .props("unelevated no-caps")
                                    .classes("w-full rounded-lg font-semibold py-2 mt-1 text-white")
                                    .style("background-color: var(--espresso);")
                                )

                                async def handle_login() -> None:
                                    emp_code = (code_input.value or "").strip()
                                    pwd = password_input.value or ""
                                    if not emp_code or not pwd:
                                        set_alert(
                                            "error", "Enter both your Employee ID and password."
                                        )
                                        return

                                    payload: dict[str, Any] = {
                                        "employee_code": emp_code,
                                        "password": pwd,
                                    }
                                    raw_tenant = (tenant_input.value or "").strip()
                                    if raw_tenant:
                                        payload["tenant_code"] = raw_tenant.upper()

                                    set_alert("", "")
                                    sign_in_btn.disable()
                                    sign_in_btn.props(add="loading")
                                    try:
                                        result = await api_request(
                                            "POST", "/api/auth/login", json=payload
                                        )
                                    finally:
                                        sign_in_btn.props(remove="loading")
                                        sign_in_btn.enable()

                                    if not result.ok or not isinstance(result.data, dict):
                                        set_alert("error", result.detail or "Sign-in failed.")
                                        return

                                    access_token = str(result.data.get("access_token", ""))
                                    session_data = result.data.get("session")
                                    if not access_token or not isinstance(session_data, dict):
                                        set_alert(
                                            "error", "Unexpected authentication response format."
                                        )
                                        return

                                    save_ui_session(access_token, session_data)
                                    ui.navigate.to(str(session_data.get("workspace_route") or "/"))

                                sign_in_btn.on("click", handle_login)
                                tenant_input.on("keydown.enter", handle_login)
                                code_input.on("keydown.enter", handle_login)
                                password_input.on("keydown.enter", handle_login)

                            # --- Panel 2: First-Time Activation / Password Reset ---
                            with ui.tab_panel(activate_tab).classes("p-0 gap-3"):
                                ui.label(
                                    "Redeem the one-time code issued by your admin to set your "
                                    "private password (8+ characters)."
                                ).classes("text-xs leading-relaxed").style("color: var(--sand);")

                                act_tenant = (
                                    ui.input(
                                        label="Tenant Code",
                                        placeholder="e.g. COMP003",
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full rag-mono")
                                )
                                act_emp_code = (
                                    ui.input(
                                        label="Employee ID",
                                        placeholder="e.g. AST_NEW01",
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full rag-mono")
                                )
                                act_otp = (
                                    ui.input(
                                        label="One-Time Activation / Reset Code",
                                        placeholder="XXXX-XXXX",
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full rag-mono")
                                )
                                act_new_pwd = (
                                    ui.input(
                                        label="New Password (min 8 chars)",
                                        password=True,
                                        password_toggle_button=True,
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full")
                                )
                                act_confirm_pwd = (
                                    ui.input(
                                        label="Confirm New Password",
                                        password=True,
                                        password_toggle_button=True,
                                    )
                                    .props("outlined dense bg-color=white")
                                    .classes("w-full")
                                )

                                @ui.refreshable
                                def render_pwd_checks() -> None:
                                    p = act_new_pwd.value or ""
                                    c = act_confirm_pwd.value or ""
                                    if not p and not c:
                                        return
                                    ok_len = len(p) >= 8
                                    ok_match = bool(p) and p == c
                                    with ui.row().classes("w-full gap-4 text-[11px]"):
                                        for passed, text in (
                                            (ok_len, "8+ characters"),
                                            (ok_match, "Passwords match"),
                                        ):
                                            color = "#3F5E45" if passed else "#857567"
                                            icon = (
                                                "check_circle"
                                                if passed
                                                else "radio_button_unchecked"
                                            )
                                            with ui.row().classes("items-center gap-1 no-wrap"):
                                                ui.icon(icon, size="14px").style(f"color: {color};")
                                                ui.label(text).style(f"color: {color};")

                                render_pwd_checks()
                                act_new_pwd.on("update:model-value", lambda _: render_pwd_checks.refresh())
                                act_confirm_pwd.on(
                                    "update:model-value", lambda _: render_pwd_checks.refresh()
                                )

                                activate_btn = (
                                    ui.button("Activate Password & Sign In", icon="check_circle")
                                    .props("unelevated no-caps")
                                    .classes("w-full rounded-lg font-semibold py-2 mt-1 text-white")
                                    .style("background-color: var(--bronze);")
                                )

                                async def handle_activate() -> None:
                                    t_code = (act_tenant.value or "").strip().upper()
                                    e_code = (act_emp_code.value or "").strip()
                                    otp = (act_otp.value or "").strip()
                                    new_pwd = act_new_pwd.value or ""
                                    confirm_pwd = act_confirm_pwd.value or ""

                                    if not (t_code and e_code and otp and new_pwd):
                                        set_alert("error", "All activation fields are required.")
                                        return
                                    if len(new_pwd) < 8:
                                        set_alert(
                                            "error", "New password must be at least 8 characters."
                                        )
                                        return
                                    if new_pwd != confirm_pwd:
                                        set_alert("error", "Passwords do not match.")
                                        return

                                    set_alert("", "")
                                    activate_btn.disable()
                                    activate_btn.props(add="loading")
                                    try:
                                        result = await api_request(
                                            "POST",
                                            "/api/auth/activate",
                                            json={
                                                "tenant_code": t_code,
                                                "employee_code": e_code,
                                                "activation_code": otp,
                                                "new_password": new_pwd,
                                            },
                                        )
                                    finally:
                                        activate_btn.props(remove="loading")
                                        activate_btn.enable()

                                    if not result.ok or not isinstance(result.data, dict):
                                        set_alert("error", result.detail or "Activation failed.")
                                        return

                                    access_token = str(result.data.get("access_token", ""))
                                    session_data = result.data.get("session")
                                    if not access_token or not isinstance(session_data, dict):
                                        set_alert(
                                            "error", "Unexpected activation response format."
                                        )
                                        return

                                    save_ui_session(access_token, session_data)
                                    ui.navigate.to(str(session_data.get("workspace_route") or "/"))

                                activate_btn.on("click", handle_activate)
                                act_confirm_pwd.on("keydown.enter", handle_activate)

        return None