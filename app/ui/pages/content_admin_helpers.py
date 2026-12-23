from datetime import datetime
from typing import Any

from nicegui import ui

from app.ui.api_client import ApiResult
from app.ui.session_ui import clear_ui_session

DOC_TYPE_OPTIONS: list[str] = [
    "sop",
    "drawing",
    "manual",
    "specification",
    "report",
    "clinical_record",
    "policy",
    "other",
]

FEEDBACK_TYPE_OPTIONS: list[str] = [
    "field_observation",
    "correction",
    "outdated_doc",
    "missing_info",
    "ai_answer_issue",
    "safety_note",
    "general",
]


def bounce_if_unauthorized(result: ApiResult) -> bool:
    """Clear browser session and navigate to / if an API call returns HTTP 401."""
    if result.status_code == 401:
        clear_ui_session()
        ui.navigate.to("/")
        return True
    return False


def format_timestamp(raw: Any) -> str:
    """Format an ISO-8601 timestamp string into a concise readable label."""
    if not raw:
        return "—"
    try:
        dt = datetime.fromisoformat(str(raw))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(raw)[:16]


def format_file_size(num_bytes: Any) -> str:
    """Format raw byte counts as B, KB, or MB."""
    try:
        size = float(num_bytes or 0)
    except (TypeError, ValueError):
        return "—"
    if size < 1024:
        return f"{int(size)} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def build_dept_lookup(departments: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map department UUID strings to department dicts."""
    return {str(d["id"]): d for d in departments}


def build_role_lookup(roles: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map role UUID strings to role dicts."""
    return {str(r["id"]): r for r in roles}


def role_display_label(role: dict[str, Any], dept_map: dict[str, dict[str, Any]]) -> str:
    """Include department name on duplicate titles (e.g. two Procurement Manager rows)."""
    dept_id = role.get("department_id")
    dept_label = dept_map[str(dept_id)]["name"] if dept_id and str(dept_id) in dept_map else "Tenant-Wide"
    return f"{role.get('name', '')} — {dept_label} ({role.get('role_tier', '')})"