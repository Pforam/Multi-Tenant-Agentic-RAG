import base64
import html
import re
from typing import Any

IMAGE_MIMES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/webp"})
MAX_INLINE_IMAGE_BYTES = 8 * 1024 * 1024
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def safe_hex_color(raw: Any, default: str = "#E11D48") -> str:
    """Validate a #RRGGBB color value to prevent SVG attribute injection."""
    if isinstance(raw, str) and _HEX_COLOR_RE.fullmatch(raw.strip()):
        return raw.strip().upper()
    return default


def is_image_mime(mime_type: Any) -> bool:
    """Return True when the MIME type can be rendered inline as a raster image."""
    return str(mime_type or "").lower() in IMAGE_MIMES


def can_user_upload(session: dict[str, Any]) -> bool:
    """Return True only if the employee holds documents:upload and a home department."""
    perms = set(session.get("effective_permissions") or [])
    return "documents:upload" in perms and bool(session.get("department_id"))


def can_user_download(session: dict[str, Any]) -> bool:
    """Return True if the employee holds documents:download."""
    perms = set(session.get("effective_permissions") or [])
    return "documents:download" in perms


def build_feedback_department_options(session: dict[str, Any]) -> dict[str, str]:
    """Return deduplicated departments where this employee can submit feedback."""
    opts: dict[str, str] = {}
    home_id = session.get("department_id")
    if home_id:
        home_name = str(session.get("department_name") or session.get("department_code") or home_id)
        opts[str(home_id)] = f"{home_name} (Home)"
    for grant in session.get("cross_department_grants") or []:
        tid = grant.get("target_department_id")
        if tid and str(tid) not in opts:
            tname = str(grant.get("target_department_name") or grant.get("target_department_code") or tid)
            opts[str(tid)] = f"{tname} (Granted)"
    return opts


def compute_thread_tokens(messages: list[dict[str, Any]]) -> tuple[int, int]:
    """Sum (input_tokens, output_tokens) across all saved messages in one chat thread."""
    inp = sum(int(m.get("input_tokens") or 0) for m in messages)
    out = sum(int(m.get("output_tokens") or 0) for m in messages)
    return inp, out


def make_image_data_uri(image_bytes: bytes, mime_type: str) -> str:
    """Encode authenticated raster image bytes into a browser-safe base64 data URI."""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def make_blueprint_grid_data_uri(width: int, height: int, title: str, subtitle: str) -> str:
    """Build a crisp SVG coordinate-grid placeholder canvas for PDFs or large files."""
    safe_title = html.escape(title[:80], quote=True)
    safe_sub = html.escape(subtitle[:110], quote=True)
    lines: list[str] = []
    for x in range(0, width + 1, 100):
        lines.append(f'<line x1="{x}" y1="0" x2="{x}" y2="{height}" stroke="#CBD5E1" stroke-width="1" />')
    for y in range(0, height + 1, 100):
        lines.append(f'<line x1="0" y1="{y}" x2="{width}" y2="{y}" stroke="#CBD5E1" stroke-width="1" />')
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">'
        '<rect width="100%" height="100%" fill="#F8FAFC" />'
        + "".join(lines)
        + f'<text x="{width / 2}" y="{height / 2 - 12}" text-anchor="middle" '
        'fill="#334155" font-family="sans-serif" font-size="22" font-weight="bold">'
        f"{safe_title}</text>"
        f'<text x="{width / 2}" y="{height / 2 + 20}" text-anchor="middle" '
        'fill="#64748B" font-family="sans-serif" font-size="14">'
        f"{safe_sub}</text></svg>"
    )
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def build_interactive_svg_content(
    annotations: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    pending_point: tuple[float, float] | None = None,
    suggestions: list[dict[str, Any]] | None = None,
) -> str:
    """Build XSS-escaped SVG overlay shapes for NiceGUI interactive_image."""
    parts: list[str] = []
    defs: list[str] = []

    for idx, ann in enumerate(annotations, start=1):
        coords = ann.get("coordinates") if isinstance(ann.get("coordinates"), dict) else {}
        ann_type = str(ann.get("annotation_type") or "pin")
        color = safe_hex_color(ann.get("color"))
        label = html.escape(str(ann.get("label") or "")[:40], quote=True)
        cx = round(float(coords.get("x", 0.5)) * width, 2)
        cy = round(float(coords.get("y", 0.5)) * height, 2)
        stroke_dash = ' stroke-dasharray="6,4"' if str(ann.get("status")) == "resolved" else ""

        if ann_type == "box" and coords.get("width") and coords.get("height"):
            bw = round(float(coords["width"]) * width, 2)
            bh = round(float(coords["height"]) * height, 2)
            parts.append(
                f'<rect x="{cx}" y="{cy}" width="{bw}" height="{bh}" '
                f'fill="{color}" fill-opacity="0.10" stroke="{color}" '
                f'stroke-width="2.5"{stroke_dash} rx="3" />'
                f'<text x="{cx}" y="{max(16.0, cy - 6.0)}" fill="{color}" '
                'font-family="sans-serif" font-size="13" font-weight="bold">'
                f"{idx}. {label}</text>"
            )
        elif ann_type == "arrow" and coords.get("x2") is not None and coords.get("y2") is not None:
            x2 = round(float(coords["x2"]) * width, 2)
            y2 = round(float(coords["y2"]) * height, 2)
            mid = f"ui-arrow-{idx}"
            defs.append(
                f'<marker id="{mid}" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto">'
                f'<path d="M0,0 L0,6 L9,3 z" fill="{color}" /></marker>'
            )
            parts.append(
                f'<line x1="{cx}" y1="{cy}" x2="{x2}" y2="{y2}" stroke="{color}" '
                f'stroke-width="2.5"{stroke_dash} marker-end="url(#{mid})" />'
                f'<text x="{cx + 6}" y="{max(16.0, cy - 6.0)}" fill="{color}" '
                'font-family="sans-serif" font-size="13" font-weight="bold">'
                f"{idx}. {label}</text>"
            )
        else:
            parts.append(
                f'<circle cx="{cx}" cy="{cy}" r="12" fill="{color}" '
                f'stroke="#FFFFFF" stroke-width="2"{stroke_dash} />'
                f'<text x="{cx}" y="{cy + 4}" text-anchor="middle" fill="#FFFFFF" '
                f'font-family="sans-serif" font-size="11" font-weight="bold">{idx}</text>'
                f'<text x="{cx + 16}" y="{cy + 4}" fill="{color}" '
                'font-family="sans-serif" font-size="13" font-weight="bold">'
                f"{label}</text>"
            )

    for s_idx, sug in enumerate(suggestions or [], start=1):
        sx = round(float(sug.get("x", 0.5)) * width, 2)
        sy = round(float(sug.get("y", 0.5)) * height, 2)
        s_label = html.escape(str(sug.get("label") or "")[:36], quote=True)
        parts.append(
            f'<circle cx="{sx}" cy="{sy}" r="12" fill="#7C3AED" fill-opacity="0.85" '
            'stroke="#FFFFFF" stroke-width="2" stroke-dasharray="4,3" />'
            f'<text x="{sx}" y="{sy + 4}" text-anchor="middle" fill="#FFFFFF" '
            f'font-family="sans-serif" font-size="10" font-weight="bold">AI{s_idx}</text>'
            f'<text x="{sx + 16}" y="{sy + 4}" fill="#6D28D9" '
            'font-family="sans-serif" font-size="12" font-weight="bold">'
            f"{s_label}</text>"
        )

    if pending_point is not None:
        px = round(pending_point[0] * width, 2)
        py = round(pending_point[1] * height, 2)
        parts.append(
            f'<circle cx="{px}" cy="{py}" r="9" fill="none" stroke="#0F766E" '
            'stroke-width="2.5" stroke-dasharray="3,2" />'
            f'<circle cx="{px}" cy="{py}" r="3" fill="#0F766E" />'
        )

    defs_block = "<defs>" + "".join(defs) + "</defs>" if defs else ""
    return defs_block + "".join(parts)