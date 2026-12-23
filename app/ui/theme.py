from typing import Any

from nicegui import ui

from app.ui.session_ui import logout_and_redirect

_THEME_CSS = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root {
  --header-height: 60px;

  /* Warm Architectural Brown Palette */
  --bg-app: #FAF7F2;
  --surface-solid: #FFFFFF;
  --surface-subtle: #F3ECE1;
  --border-hairline: rgba(208, 194, 175, 0.55);
  --espresso: #2C2119;
  --walnut: #4A3B31;
  --sand: #857567;
  --bronze: #9A6B43;
  --bronze-soft: #F5ECE3;

  /* Legacy variable aliases so existing pages keep working smoothly */
  --color-navy: #2C2119;
  --color-sidebar-card: #362920;
  --color-sidebar-hover: #3F3025;
  --color-purple: #2C2119;
  --color-purple-dark: #1F1711;
  --color-page-bg: #FAF7F2;
  --color-card-bg: #FFFFFF;
  --color-selected-bg: #F5ECE3;
  --color-border: rgba(208, 194, 175, 0.6);
  --color-text-primary: #2C2119;
  --color-text-secondary: #857567;
  --color-white: #FFFFFF;

  /* Muted Semantic Status Pills */
  --color-pending-bg: #FBF2E6;
  --color-pending-text: #8C5A2B;
  --color-approved-bg: #EDF3EE;
  --color-approved-text: #3F5E45;
  --color-denied-bg: #F9ECEA;
  --color-denied-text: #8A3A32;
  --color-info-bg: #F5ECE3;
  --color-info-text: #9A6B43;

  --shadow-card: 0 1px 3px rgba(44, 33, 25, 0.04);
  --shadow-float: 0 8px 30px rgba(44, 33, 25, 0.08);
}

body {
  background-color: var(--bg-app) !important;
  background-image:
    radial-gradient(at 0% 0%, rgba(154, 107, 67, 0.07) 0px, transparent 48%),
    radial-gradient(at 100% 100%, rgba(208, 194, 175, 0.14) 0px, transparent 45%);
  background-attachment: fixed;
  color: var(--walnut);
  font-family: 'Plus Jakarta Sans', 'Inter', Arial, sans-serif;
}

.font-mono,
.rag-mono {
  font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, monospace !important;
  font-variant-numeric: tabular-nums;
}

.rag-tabular {
  font-variant-numeric: tabular-nums;
}

/* Solid card for tables, forms, and dense reading */
.rag-card {
  background-color: var(--surface-solid);
  border: 1px solid var(--border-hairline);
  border-radius: 12px;
  box-shadow: var(--shadow-card);
}

/* Frosted glass strictly for floating bars, drawers, modals, and auth panels */
.glass-warm {
  background: rgba(255, 252, 247, 0.72) !important;
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border: 1px solid rgba(208, 194, 175, 0.55);
  box-shadow: var(--shadow-float);
}

.glass-espresso {
  background: rgba(44, 33, 25, 0.86) !important;
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
  border: 1px solid rgba(154, 107, 67, 0.25);
  color: #FAF7F2;
}

.rag-top-header {
  background: rgba(255, 252, 247, 0.76) !important;
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-bottom: 1px solid var(--border-hairline);
  color: var(--espresso) !important;
  box-shadow: none !important;
}

.rag-top-header-super {
  border-top: 2px solid var(--bronze);
}

.rag-nav-btn {
  width: 100%;
  justify-content: flex-start !important;
  border-radius: 8px;
  padding: 10px 14px;
  color: #E8DFD3 !important;
  background-color: transparent !important;
  font-weight: 500;
  font-size: 14px;
  transition: background-color 150ms cubic-bezier(0.2, 0.8, 0.2, 1);
}

.rag-nav-btn:hover {
  background-color: var(--color-sidebar-hover) !important;
  color: #FAF7F2 !important;
}

.rag-nav-btn-active {
  background-color: var(--bronze) !important;
  color: #FFFFFF !important;
}

.rag-nav-btn-active:hover {
  background-color: var(--bronze) !important;
}

.rag-nav-btn .q-btn__content {
  justify-content: flex-start !important;
  gap: 12px;
}

.rag-status-pill {
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  padding: 3px 10px;
  line-height: 1.2;
  white-space: nowrap;
}

.rag-line-clamp-2 {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.rag-scroll-pane,
.rag-panel-scroll {
  flex: 1 1 0%;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.rag-panel-scroll > * {
  flex-shrink: 0;
}

@media (min-width: 1024px) {
  html:has(body.rag-workspace-locked),
  body.rag-workspace-locked {
    overflow: hidden;
    height: 100vh;
  }

  body.rag-workspace-locked .q-page {
    height: calc(100vh - var(--header-height)) !important;
    min-height: 0 !important;
    overflow: hidden !important;
  }

  body.rag-workspace-locked .nicegui-content {
    padding: 0 !important;
    gap: 0 !important;
    height: 100% !important;
    min-height: 0 !important;
    overflow: hidden !important;
  }

  .rag-workspace-shell {
    height: 100%;
    min-height: 0;
    padding: 20px 24px;
    gap: 16px;
    overflow: hidden;
    flex-wrap: nowrap !important;
  }

  .rag-chat-layout,
  .rag-chat-column {
    height: 100%;
    min-height: 0;
    overflow: hidden;
    flex-wrap: nowrap !important;
  }

  .rag-feedback-rail {
    height: 100%;
    min-height: 0;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    flex-wrap: nowrap !important;
  }
}

@media (max-width: 1023px) {
  .rag-workspace-shell {
    padding: 16px;
    gap: 16px;
  }

  .rag-chat-scroll {
    max-height: 60vh;
    overflow-y: auto;
  }

  .rag-feedback-scroll {
    max-height: 55vh;
    overflow-y: auto;
  }
}

.q-drawer--left {
  background-color: var(--espresso) !important;
}

/* Smooth focus rings in muted bronze */
.q-field--outlined.q-field--focused .q-field__control:after {
  border-color: var(--bronze) !important;
  border-width: 1.5px !important;
}
</style>
"""


def apply_page_theme() -> None:
    """Apply consistent warm architectural palette, fonts, and glass utility classes."""
    ui.colors(
        primary="#2C2119",
        secondary="#9A6B43",
        accent="#9A6B43",
        positive="#3F5E45",
        negative="#8A3A32",
        warning="#8C5A2B",
    )
    ui.add_head_html(_THEME_CSS)


def _role_badge_style(session: dict[str, Any]) -> tuple[str, str]:
    """Return (label, inline CSS style) for the top-bar role pill."""
    role_type = str(session.get("role_type", "employee"))
    if role_type == "super_admin":
        return (
            "PLATFORM ADMIN",
            "background-color: #F5ECE3; color: #9A6B43; border: 1px solid rgba(154,107,67,0.35);",
        )
    if role_type == "content_admin":
        return (
            "Content Admin",
            "background-color: #FBF2E6; color: #8C5A2B; border: 1px solid rgba(140,90,43,0.25);",
        )
    return (
        str(session.get("role_tier", "staff")).title(),
        "background-color: #EDF3EE; color: #3F5E45; border: 1px solid rgba(63,94,69,0.22);",
    )


def render_top_bar(
    session: dict[str, Any],
    subtitle: str,
    *,
    show_user_controls: bool = True,
) -> None:
    """Render the frosted glass authenticated header with Espresso/Bronze role styling."""
    role_type = str(session.get("role_type", "employee"))
    badge_label, badge_style = _role_badge_style(session)
    full_name = str(session.get("full_name", ""))
    emp_code = str(session.get("employee_code", ""))
    tenant_code = str(session.get("tenant_code", ""))
    tenant_name = str(session.get("tenant_name", ""))

    header_row_classes = (
        "w-full max-w-7xl mx-auto items-center justify-between gap-4 wrap"
        if show_user_controls
        else "w-full items-center gap-4 no-wrap"
    )
    super_class = " rag-top-header-super" if role_type == "super_admin" else ""
    header_classes = (
        f"rag-top-header{super_class} px-6 py-2.5"
        if show_user_controls
        else f"rag-top-header{super_class} px-6 py-0 flex items-center"
    )
    header_style = (
        "min-height: 60px;"
        if show_user_controls
        else "height: var(--header-height);"
    )
    title_text = (
        "Multi-Tenant Agentic RAG"
        if show_user_controls
        else "Multi-Tenant Agentic RAG Platform"
    )

    with (
        ui.header().classes(header_classes).style(header_style),
        ui.row().classes(header_row_classes),
    ):
        with ui.row().classes("items-center gap-3 no-wrap"):
            ui.icon("verified_user", size="sm").style("color: var(--bronze);")
            with ui.column().classes("gap-0"):
                ui.label(title_text).classes("text-base font-bold leading-tight").style(
                    "color: var(--espresso);"
                )
                ui.label(subtitle).classes("text-xs").style("color: var(--sand);")

        if show_user_controls:
            with ui.row().classes("items-center gap-3 wrap"):
                if role_type == "super_admin":
                    ui.label("Platform Operator").classes(
                        "text-xs font-semibold px-2.5 py-0.5 rounded-full"
                    ).style(badge_style)
                else:
                    with ui.column().classes("items-end gap-0"):
                        with ui.row().classes("items-center gap-2 no-wrap"):
                            ui.label(f"{full_name} ({emp_code})").classes(
                                "text-xs font-semibold rag-tabular"
                            ).style("color: var(--espresso);")
                            ui.label(badge_label).classes(
                                "text-[10px] font-semibold px-2 py-0.5 rounded-full rag-mono"
                            ).style(badge_style)
                        ui.label(f"{tenant_name} · {tenant_code}").classes(
                            "text-[11px] rag-mono"
                        ).style("color: var(--sand);")

                ui.button(
                    "Logout",
                    icon="logout",
                    on_click=logout_and_redirect,
                ).props("outline dense no-caps").classes(
                    "text-xs rounded-lg px-2.5"
                ).style("color: var(--espresso); border-color: rgba(44, 33, 25, 0.25);")


def render_kpi_card(
    label: str,
    value: str | int,
    icon_name: str,
    icon_color_class: str = "",
) -> None:
    """Render a compact architectural metric card with tabular Espresso numerals."""
    with (
        ui.card().classes("flex-1 min-w-[180px] p-4 rag-card"),
        ui.row().classes("w-full items-center justify-between no-wrap"),
    ):
        with ui.column().classes("gap-0"):
            ui.label(label).classes(
                "text-[11px] font-semibold uppercase tracking-wider"
            ).style("color: var(--sand);")
            ui.label(str(value)).classes(
                "text-2xl font-bold mt-1 rag-tabular"
            ).style("color: var(--espresso);")
        icon = ui.icon(icon_name, size="sm")
        if icon_color_class:
            icon.classes(icon_color_class).style("color: var(--bronze);")
        else:
            icon.style("color: var(--bronze);")