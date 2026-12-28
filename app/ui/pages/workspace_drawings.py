import base64
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from nicegui import ui

from app.ui.api_client import api_download_bytes, api_request
from app.ui.pages.content_admin_helpers import bounce_if_unauthorized
from app.ui.pages.workspace_helpers import (
    MAX_INLINE_IMAGE_BYTES,
    build_interactive_svg_content,
    can_user_download,
    can_user_upload,
    is_image_mime,
    make_blueprint_grid_data_uri,
    make_image_data_uri,
)
from app.ui.session_ui import get_ui_token

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MAX_UNDO_STEPS = 50
_DEFAULT_PAGE = 1
_COALESCE_FIELDS = frozenset({"field:label", "field:note", "field:tags", "field:color"})

_ACTION_LABELS: dict[str, str] = {
    "click": "pin placement",
    "field:type": "annotation type",
    "field:label": "annotation label",
    "field:note": "annotation note",
    "field:x": "X coordinate",
    "field:y": "Y coordinate",
    "field:color": "annotation color",
    "field:tags": "tags",
}


def _is_image_asset(asset: dict[str, Any]) -> bool:
    """Return True only for image assets supported by Blueprint Canvas (no PDFs)."""
    mime = str(asset.get("mime_type") or "").split(";", 1)[0].strip().lower()
    if mime == "application/pdf":
        return False
    if is_image_mime(mime):
        return True
    filename = str(asset.get("original_filename") or "")
    if Path(filename).suffix.lower() in _IMAGE_EXTS and mime in {"", "application/octet-stream"}:
        return True
    return bool(asset.get("is_image")) and mime == ""


def _parse_unit_coord(raw: Any, default: float = 0.5) -> float:
    """Parse a normalized coordinate into [0.0, 1.0] without swallowing 0.0."""
    if raw is None or raw == "":
        return default
    return max(0.0, min(1.0, float(raw)))


def build_drawings_panel(
    session: dict[str, Any],
    state: dict[str, Any],
    reload_assets: Callable[[], Awaitable[None]],
) -> Callable[[str], Awaitable[None]]:
    """Render image-only Blueprint Canvas with role-gated editing and annotation CRUD."""
    allow_download = can_user_download(session)
    can_annotate = can_user_upload(session)

    canvas_state: dict[str, Any] = {
        "selected_asset": None,
        "annotations": [],
        "source_uri": "",
        "width": 1000,
        "height": 700,
        "pending_x": 0.5,
        "pending_y": 0.5,
        "has_click": False,
        "zoom": 1.0,
        "pan_x": 0.0,
        "pan_y": 0.0,
        "tool": "pin" if can_annotate else "pan",
    }
    undo_stack: list[tuple[str, dict[str, Any]]] = []
    guard: dict[str, Any] = {
        "restoring": False,
        "last_action": "",
        "last_snap": None,
    }
    ui_refs: dict[str, Any] = {"undo_btn": None, "undo_tip": None}
    edit_ctx: dict[str, Any] = {"ann": None}
    form_refs: dict[str, Any] = {}

    def _current_snapshot() -> dict[str, Any]:
        if not can_annotate:
            return {
                "pending_x": float(canvas_state["pending_x"]),
                "pending_y": float(canvas_state["pending_y"]),
                "has_click": bool(canvas_state["has_click"]),
            }
        try:
            x_val = _parse_unit_coord(form_refs["x_in"].value, float(canvas_state["pending_x"]))
        except (TypeError, ValueError):
            x_val = float(canvas_state["pending_x"])
        try:
            y_val = _parse_unit_coord(form_refs["y_in"].value, float(canvas_state["pending_y"]))
        except (TypeError, ValueError):
            y_val = float(canvas_state["pending_y"])
        return {
            "pending_x": float(canvas_state["pending_x"]),
            "pending_y": float(canvas_state["pending_y"]),
            "has_click": bool(canvas_state["has_click"]),
            "ann_type": str(form_refs["ann_type_in"].value or "pin"),
            "ann_label": str(form_refs["ann_label_in"].value or ""),
            "ann_note": str(form_refs["ann_note_in"].value or ""),
            "x": x_val,
            "y": y_val,
            "color": str(form_refs["color_in"].value or "#E11D48"),
            "tags": str(form_refs["ann_tags_in"].value or ""),
        }

    def _sync_undo_btn() -> None:
        btn = ui_refs.get("undo_btn")
        tip = ui_refs.get("undo_tip")
        if btn is None:
            return
        if undo_stack:
            last_key, _ = undo_stack[-1]
            step_name = _ACTION_LABELS.get(last_key, "last change")
            btn.enable()
            if tip is not None:
                tip.set_text(f"Undo {step_name} ({len(undo_stack)} unsaved step(s))")
        else:
            btn.disable()
            if tip is not None:
                tip.set_text("No unsaved changes to undo")

    def _reset_undo_history() -> None:
        undo_stack.clear()
        guard["last_action"] = ""
        guard["last_snap"] = _current_snapshot()
        _sync_undo_btn()

    def _push_undo(action_key: str, prev_snap: dict[str, Any] | None = None) -> None:
        if not can_annotate or guard["restoring"]:
            return
        snap_before = prev_snap if prev_snap is not None else guard["last_snap"]
        curr_snap = _current_snapshot()
        if snap_before is None:
            guard["last_snap"] = curr_snap
            return
        if curr_snap == snap_before:
            return
        if (
            action_key in _COALESCE_FIELDS
            and undo_stack
            and undo_stack[-1][0] == action_key
            and guard["last_action"] == action_key
        ):
            guard["last_snap"] = curr_snap
            _sync_undo_btn()
            return

        undo_stack.append((action_key, snap_before))
        if len(undo_stack) > _MAX_UNDO_STEPS:
            undo_stack.pop(0)
        guard["last_action"] = action_key
        guard["last_snap"] = curr_snap
        _sync_undo_btn()

    def _on_field_change(action_key: str) -> None:
        if not can_annotate or guard["restoring"]:
            return
        if action_key in {"field:x", "field:y"}:
            prev_snap = guard["last_snap"]
            raw_val = form_refs["x_in"].value if action_key == "field:x" else form_refs["y_in"].value
            try:
                coord = _parse_unit_coord(raw_val)
            except (TypeError, ValueError):
                return
            if action_key == "field:x":
                canvas_state["pending_x"] = round(coord, 4)
            else:
                canvas_state["pending_y"] = round(coord, 4)
            canvas_state["has_click"] = True
            _push_undo(action_key, prev_snap)
            if isinstance(canvas_state["selected_asset"], dict):
                render_canvas_area.refresh()
            return
        _push_undo(action_key)

    def _apply_snapshot(snap: dict[str, Any]) -> None:
        if not can_annotate:
            return
        guard["restoring"] = True
        try:
            canvas_state["pending_x"] = float(snap["pending_x"])
            canvas_state["pending_y"] = float(snap["pending_y"])
            canvas_state["has_click"] = bool(snap["has_click"])
            form_refs["ann_type_in"].value = str(snap["ann_type"])
            form_refs["ann_label_in"].value = str(snap["ann_label"])
            form_refs["ann_note_in"].value = str(snap["ann_note"])
            form_refs["x_in"].value = float(snap["x"])
            form_refs["y_in"].value = float(snap["y"])
            form_refs["color_in"].value = str(snap["color"])
            form_refs["ann_tags_in"].value = str(snap["tags"])
        finally:
            guard["restoring"] = False
        guard["last_action"] = ""
        guard["last_snap"] = _current_snapshot()
        render_canvas_area.refresh()
        _sync_undo_btn()

    def undo_last_change() -> None:
        if not undo_stack:
            ui.notify("Nothing to undo.", type="info")
            return
        action_key, prev_snap = undo_stack.pop()
        _apply_snapshot(prev_snap)
        label = _ACTION_LABELS.get(action_key, "last change")
        ui.notify(f"Undid {label}.", type="info")

    # --- Edit Annotation Dialog (only mounted for roles that can annotate) ---
    edit_dialog: ui.dialog | None = None
    ed_label: ui.input | None = None
    ed_note: ui.textarea | None = None
    ed_status: ui.select | None = None
    if can_annotate:
        with ui.dialog() as edit_dialog, ui.card().classes("w-full max-w-md p-6 glass-warm rounded-[16px]"):
            ui.label("Edit Annotation").classes("text-lg font-bold").style("color: var(--espresso);")
            ed_label = ui.input(label="Label").props("outlined dense bg-color=white").classes("w-full")
            ed_note = ui.textarea(label="Note").props("outlined dense rows=3 bg-color=white").classes("w-full")
            ed_status = (
                ui.select(options={"open": "Open", "resolved": "Resolved"}, label="Status")
                .props("outlined dense bg-color=white")
                .classes("w-full")
            )

            async def confirm_edit() -> None:
                ann = edit_ctx["ann"]
                if ann is None or ed_label is None or ed_note is None or ed_status is None:
                    if edit_dialog is not None:
                        edit_dialog.close()
                    return
                lbl = (ed_label.value or "").strip()
                if not lbl:
                    ui.notify("Label cannot be empty.", type="warning")
                    return
                ed_save_btn.disable()
                try:
                    res = await api_request(
                        "PATCH",
                        f"/api/drawings/annotations/{ann['id']}",
                        token=get_ui_token(),
                        json={
                            "label": lbl,
                            "note": (ed_note.value or "").strip(),
                            "status": str(ed_status.value or "open"),
                        },
                    )
                finally:
                    ed_save_btn.enable()
                if bounce_if_unauthorized(res):
                    return
                if not res.ok:
                    ui.notify(res.detail, type="negative")
                    return
                if edit_dialog is not None:
                    edit_dialog.close()
                ui.notify("Annotation updated.", type="positive")
                await reload_annotations()

            with ui.row().classes("w-full justify-end gap-2 mt-4"):
                ui.button("Cancel", on_click=edit_dialog.close).props("flat no-caps").style(
                    "color: var(--sand);"
                )
                ed_save_btn = (
                    ui.button("Save", on_click=confirm_edit)
                    .props("unelevated no-caps")
                    .classes("text-white rounded-lg px-4 font-semibold")
                    .style("background-color: var(--bronze);")
                )

    async def reload_annotations() -> None:
        asset = canvas_state["selected_asset"]
        if not isinstance(asset, dict):
            return
        res = await api_request(
            "GET",
            f"/api/drawings/versions/{asset['document_version_id']}/annotations",
            token=get_ui_token(),
            params={"page_number": _DEFAULT_PAGE},
        )
        if bounce_if_unauthorized(res):
            return
        if not res.ok:
            ui.notify(res.detail or "Could not load annotations.", type="negative")
            return
        if isinstance(res.data, list):
            canvas_state["annotations"] = res.data
            render_canvas_area.refresh()
            render_annotations_list.refresh()

    def _clear_selection() -> None:
        canvas_state["selected_asset"] = None
        canvas_state["annotations"] = []
        canvas_state["source_uri"] = ""
        canvas_state["has_click"] = False
        _reset_undo_history()
        render_asset_bar.refresh()
        render_canvas_area.refresh()
        render_annotations_list.refresh()

    async def select_asset_by_version_id(ver_id: str) -> None:
        assets = [a for a in (state.get("drawing_assets") or []) if _is_image_asset(a)]
        asset = next((a for a in assets if str(a.get("document_version_id")) == ver_id), None)
        if asset is None:
            res = await api_request(
                "GET",
                f"/api/drawings/versions/{ver_id}/asset",
                token=get_ui_token(),
            )
            if bounce_if_unauthorized(res):
                return
            if not res.ok or not isinstance(res.data, dict):
                ui.notify(res.detail or "Image asset not found.", type="negative")
                return
            asset = res.data

        if not _is_image_asset(asset):
            ui.notify(
                "Only image files (PNG, JPG, WEBP) can be viewed in Blueprint Canvas.",
                type="warning",
            )
            return

        canvas_state["selected_asset"] = asset
        canvas_state["zoom"] = 1.0
        canvas_state["pan_x"] = 0.0
        canvas_state["pan_y"] = 0.0

        if can_annotate:
            guard["restoring"] = True
            try:
                form_refs["x_in"].value = 0.5
                form_refs["y_in"].value = 0.5
            finally:
                guard["restoring"] = False

        token = get_ui_token()
        mime = str(asset.get("mime_type", ""))
        size_bytes = int(asset.get("file_size_bytes") or 0)
        can_inline = (
            is_image_mime(mime)
            and size_bytes <= MAX_INLINE_IMAGE_BYTES
            and bool(token)
        )
        if can_inline:
            img_res = await api_download_bytes(
                f"/api/documents/{asset['document_id']}/preview",
                token=token,
                params={"version_id": asset["document_version_id"]},
            )
            if img_res.ok and isinstance(img_res.data, bytes):
                canvas_state["width"] = int(asset.get("image_width") or 1000)
                canvas_state["height"] = int(asset.get("image_height") or 700)
                canvas_state["source_uri"] = make_image_data_uri(img_res.data, mime)
            else:
                canvas_state["width"] = 1000
                canvas_state["height"] = 700
                canvas_state["source_uri"] = make_blueprint_grid_data_uri(
                    1000,
                    700,
                    str(asset.get("title", "Image")),
                    "Preview unavailable",
                )
        else:
            canvas_state["width"] = 1000
            canvas_state["height"] = 700
            canvas_state["source_uri"] = make_blueprint_grid_data_uri(
                1000,
                700,
                str(asset.get("title", "Image")),
                "Image too large for inline preview",
            )

        _reset_undo_history()
        render_asset_bar.refresh()
        await reload_annotations()

    async def download_original() -> None:
        asset = canvas_state["selected_asset"]
        token = get_ui_token()
        if not isinstance(asset, dict) or not token:
            return
        res = await api_download_bytes(
            f"/api/documents/{asset['document_id']}/download",
            token=token,
            params={"version_id": asset["document_version_id"]},
        )
        if bounce_if_unauthorized(res):
            return
        if not res.ok:
            ui.notify(res.detail, type="negative")
            return
        ui.download(res.data, str(asset.get("original_filename", "image.png")))

    async def download_overlay_svg() -> None:
        asset = canvas_state["selected_asset"]
        token = get_ui_token()
        if not isinstance(asset, dict) or not token:
            return
        res = await api_download_bytes(
            f"/api/drawings/versions/{asset['document_version_id']}/overlay.svg",
            token=token,
            params={"page_number": _DEFAULT_PAGE},
        )
        if bounce_if_unauthorized(res):
            return
        if not res.ok:
            ui.notify(res.detail, type="negative")
            return
        ui.download(res.data, f"overlay_rev{asset.get('revision_number', 1)}_p{_DEFAULT_PAGE}.svg")

    async def save_as_new_revision() -> None:
        asset = canvas_state["selected_asset"]
        token = get_ui_token()
        if not isinstance(asset, dict) or not token or not can_annotate:
            return
        if not canvas_state["annotations"]:
            ui.notify("Add at least one pin before saving a new revision.", type="warning")
            return
        if not str(canvas_state["source_uri"]).startswith("data:image/"):
            ui.notify("Preview image not loaded — cannot flatten revision.", type="warning")
            return

        w = int(canvas_state["width"])
        h = int(canvas_state["height"])
        overlay_svg = build_interactive_svg_content(
            canvas_state["annotations"],
            w,
            h,
            pending_point=None,
            suggestions=[],
        )
        full_svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
            f'width="{w}" height="{h}">{overlay_svg}</svg>'
        )

        js = f"""
        return await new Promise((resolve, reject) => {{
            const base = new Image();
            base.onload = () => {{
                const canvas = document.createElement('canvas');
                canvas.width = {w};
                canvas.height = {h};
                const ctx = canvas.getContext('2d');
                ctx.drawImage(base, 0, 0, {w}, {h});
                const svgBlob = new Blob([{json.dumps(full_svg)}], {{ type: 'image/svg+xml;charset=utf-8' }});
                const svgUrl = URL.createObjectURL(svgBlob);
                const overlay = new Image();
                overlay.onload = () => {{
                    ctx.drawImage(overlay, 0, 0, {w}, {h});
                    URL.revokeObjectURL(svgUrl);
                    resolve(canvas.toDataURL('image/png'));
                }};
                overlay.onerror = () => {{ URL.revokeObjectURL(svgUrl); reject('SVG overlay failed to render'); }};
                overlay.src = svgUrl;
            }};
            base.onerror = () => reject('Base image failed to load');
            base.src = {json.dumps(str(canvas_state["source_uri"]))};
        }});
        """
        data_url = await ui.run_javascript(js, timeout=15.0)
        if not isinstance(data_url, str) or "," not in data_url:
            ui.notify("Could not flatten annotated image.", type="negative")
            return

        png_bytes = base64.b64decode(data_url.split(",", 1)[1])
        stem = Path(str(asset.get("original_filename") or "blueprint.png")).stem
        new_rev_num = int(asset.get("revision_number") or 1) + 1
        new_filename = f"{stem}_annotated_rev{new_rev_num}.png"
        notes = (
            f"Annotated revision with {len(canvas_state['annotations'])} pin(s) "
            "from Blueprint Canvas"
        )

        res = await api_request(
            "POST",
            f"/api/documents/{asset['document_id']}/revisions",
            token=token,
            data={"change_notes": notes},
            files={"file": (new_filename, png_bytes, "image/png")},
            timeout=90.0,
        )
        if bounce_if_unauthorized(res):
            return
        if not res.ok:
            ui.notify(res.detail, type="negative")
            return

        ui.notify(
            "Saved as new revision (queued for approval if you are not Content Admin).",
            type="positive",
        )
        await reload_assets()
        render_asset_bar.refresh()

    # --- Header & Main Blueprint Workspace Card ---
    with ui.card().classes("w-full p-6 rag-card gap-4"):
        with ui.column().classes("gap-0.5"):
            ui.label("Blueprint Canvas").classes("text-2xl font-bold").style(
                "color: var(--espresso);"
            )
            subtitle = (
                "Edit, annotate, and manage image-based blueprints or engineering drawings."
                if can_annotate
                else "Read-only view of authorized image blueprints and saved annotations."
            )
            ui.label(subtitle).classes("text-sm").style("color: var(--sand);")

        if not can_annotate:
            with ui.row().classes(
                "w-full px-3.5 py-2 rounded-xl items-center gap-2"
            ).style(
                "background-color: var(--bronze-soft); "
                "border: 1px solid rgba(181, 116, 0, 0.28);"
            ):
                ui.icon("lock", size="xs").style("color: var(--bronze);")
                ui.label(
                    "Read-only access: you can view authorized images and annotations, "
                    "but cannot download files or add, edit, or delete pins."
                ).classes("text-xs").style("color: var(--walnut);")

        # --- Asset Picker Toolbar ---
        @ui.refreshable
        def render_asset_bar() -> None:
            image_assets = [
                a for a in (state.get("drawing_assets") or []) if _is_image_asset(a)
            ]
            opts = {
                str(a["document_version_id"]): (
                    f"{a['title']} (Rev {a['revision_number']}, "
                    f"{a.get('annotation_count', 0)} notes)"
                )
                for a in image_assets
            }
            cur_id = (
                str(canvas_state["selected_asset"]["document_version_id"])
                if isinstance(canvas_state["selected_asset"], dict)
                else None
            )
            with ui.row().classes("w-full items-center gap-3 wrap"):

                async def on_pick(e: Any) -> None:
                    picked = str(e.value) if e.value else ""
                    if not picked:
                        if canvas_state["selected_asset"] is not None:
                            _clear_selection()
                        return
                    if picked == cur_id:
                        return
                    await select_asset_by_version_id(picked)

                picker_label = (
                    "Search image asset..."
                    if image_assets
                    else "No image assets available (PNG, JPG, WEBP)"
                )
                ui.select(
                    options=opts,
                    value=cur_id if cur_id in opts else None,
                    label=picker_label,
                    with_input=True,
                    clearable=True,
                    on_change=on_pick,
                ).props("outlined dense bg-color=white").classes("flex-1 min-w-[260px]")

                if can_annotate:
                    undo_btn = (
                        ui.button("Undo Changes", icon="undo", on_click=undo_last_change)
                        .props("outline dense no-caps")
                        .classes("px-3 rounded-lg font-semibold")
                        .style(
                            "border-color: var(--border-hairline); color: var(--espresso); "
                            "height: 40px;"
                        )
                    )
                    with undo_btn:
                        undo_tip = ui.tooltip("No unsaved changes to undo")
                    ui_refs["undo_btn"] = undo_btn
                    ui_refs["undo_tip"] = undo_tip
                    _sync_undo_btn()

                if can_annotate and isinstance(canvas_state["selected_asset"], dict):
                    ui.button(
                        "Save as New Revision",
                        icon="save",
                        on_click=save_as_new_revision,
                    ).props("unelevated dense no-caps").classes(
                        "px-3.5 rounded-lg font-semibold text-white"
                    ).style("background-color: var(--bronze); height: 40px;")

                if allow_download and isinstance(canvas_state["selected_asset"], dict):
                    ui.button("Original", icon="download", on_click=download_original).props(
                        "outline dense size=sm no-caps"
                    ).classes("px-2.5 rounded-lg").style(
                        "color: var(--espresso); border-color: var(--border-hairline);"
                    )
                    ui.button(
                        "SVG Overlay", icon="layers", on_click=download_overlay_svg
                    ).props("outline dense size=sm no-caps").classes(
                        "px-2.5 rounded-lg"
                    ).style(
                        "color: var(--bronze); border-color: rgba(181, 116, 0, 0.42);"
                    )

        render_asset_bar()

        # --- Main Canvas (~70%) + Side Inspector (~30%) ---
        with ui.row().classes("w-full gap-4 items-start wrap lg:no-wrap"):
            with (
                ui.card()
                .classes("flex-1 min-w-[320px] p-4 shadow-none rounded-xl rag-graph-grid")
                .style("border: 1px solid var(--border-hairline); min-height: 480px;")
            ):

                @ui.refreshable
                def render_canvas_area() -> None:
                    asset = canvas_state["selected_asset"]
                    if not isinstance(asset, dict):
                        with ui.column().classes(
                            "w-full items-center justify-center py-24 gap-2"
                        ):
                            ui.icon("architecture", size="xl").style(
                                "color: var(--bronze); opacity: 0.7;"
                            )
                            ui.label("No Image Selected").classes("text-lg font-bold").style(
                                "color: var(--espresso);"
                            )
                            ui.label(
                                "Select an image asset from the dropdown above to open the annotation canvas."
                            ).classes("text-sm text-center max-w-sm").style(
                                "color: var(--sand);"
                            )
                        return

                    w = int(canvas_state["width"])
                    h = int(canvas_state["height"])
                    pending_pt = (
                        (float(canvas_state["pending_x"]), float(canvas_state["pending_y"]))
                        if can_annotate and canvas_state["has_click"]
                        else None
                    )
                    overlay_svg = build_interactive_svg_content(
                        canvas_state["annotations"],
                        w,
                        h,
                        pending_point=pending_pt,
                        suggestions=[],
                    )
                    hint = (
                        f"{asset.get('title')} · Click anywhere on the image to set pin "
                        "coordinates."
                        if can_annotate
                        else f"{asset.get('title')} · Read-only view."
                    )
                    ui.label(hint).classes("text-xs mb-2").style("color: var(--sand);")

                    def _set_zoom(next_zoom: float) -> None:
                        clamped = round(max(0.5, min(3.0, next_zoom)), 2)
                        canvas_state["zoom"] = clamped
                        if clamped <= 1.0:
                            canvas_state["pan_x"] = 0.0
                            canvas_state["pan_y"] = 0.0
                        zoom_label.set_text(f"Zoom: {int(clamped * 100)}%")
                        ui.run_javascript(
                            f"window.__ragCanvasSetTransform && "
                            f"window.__ragCanvasSetTransform({clamped}, "
                            f"{canvas_state['pan_x']}, {canvas_state['pan_y']});"
                        )

                    def _set_tool(mode: str) -> None:
                        canvas_state["tool"] = mode
                        render_canvas_area.refresh()

                    # Viewport that clips zoomed/panned content
                    with (
                        ui.element("div")
                        .classes(
                            "rag-canvas-viewport w-full rounded-lg relative overflow-hidden"
                        )
                        .style(
                            "border: 1px solid var(--border-hairline); "
                            "background-color: #FFFFFF; "
                            f"cursor: {'grab' if canvas_state['tool'] == 'pan' else 'crosshair'};"
                        ),
                        ui.element("div")
                        .classes("rag-canvas-stage w-full")
                        .style(
                            f"transform-origin: center center; "
                            f"transform: translate({canvas_state['pan_x']}px, "
                            f"{canvas_state['pan_y']}px) scale({canvas_state['zoom']});"
                        ),
                    ):
                        if can_annotate and canvas_state["tool"] == "pin":

                                def handle_click(e: Any) -> None:
                                    prev_snap = _current_snapshot()
                                    ix = float(getattr(e, "image_x", w * 0.5))
                                    iy = float(getattr(e, "image_y", h * 0.5))
                                    new_x = round(max(0.0, min(1.0, ix / max(1, w))), 4)
                                    new_y = round(max(0.0, min(1.0, iy / max(1, h))), 4)
                                    guard["restoring"] = True
                                    try:
                                        canvas_state["pending_x"] = new_x
                                        canvas_state["pending_y"] = new_y
                                        canvas_state["has_click"] = True
                                        form_refs["x_in"].value = new_x
                                        form_refs["y_in"].value = new_y
                                    finally:
                                        guard["restoring"] = False
                                    _push_undo("click", prev_snap)
                                    render_canvas_area.refresh()

                                ui.interactive_image(
                                    source=canvas_state["source_uri"],
                                    content=overlay_svg,
                                    size=(w, h),
                                    events=["click"],
                                    on_mouse=handle_click,
                                    cross=True,
                                ).classes("w-full block")
                        else:
                                ui.interactive_image(
                                    source=canvas_state["source_uri"],
                                    content=overlay_svg,
                                    size=(w, h),
                                    events=[],
                                    cross=False,
                                ).classes("w-full block")

                    # Bottom status strip with live zoom/pan/tool controls
                    with ui.row().classes(
                        "w-full items-center justify-between gap-2 mt-3 px-3 py-1.5 "
                        "rounded-lg text-[11px] rag-mono wrap"
                    ).style(
                        "background-color: rgba(255, 255, 255, 0.92); "
                        "border: 1px solid var(--border-hairline); "
                        "color: var(--sand);"
                    ):
                        with ui.row().classes("items-center gap-1.5 no-wrap"):
                            ui.button(
                                icon="remove",
                                on_click=lambda: _set_zoom(float(canvas_state["zoom"]) - 0.25),
                            ).props("flat round dense size=xs").style("color: var(--espresso);")
                            zoom_label = ui.label(f"Zoom: {int(canvas_state['zoom'] * 100)}%")
                            ui.button(
                                icon="add",
                                on_click=lambda: _set_zoom(float(canvas_state["zoom"]) + 0.25),
                            ).props("flat round dense size=xs").style("color: var(--espresso);")
                            ui.button(
                                "Reset",
                                on_click=lambda: _set_zoom(1.0),
                            ).props("flat dense size=xs no-caps").style("color: var(--bronze);")

                        ui.label(
                            f"Coordinates: X: {canvas_state['pending_x']:.2f}, "
                            f"Y: {canvas_state['pending_y']:.2f}"
                        )

                        with ui.row().classes("items-center gap-1 no-wrap"):
                            if can_annotate:
                                ui.button(
                                    "Pin",
                                    icon="push_pin",
                                    on_click=lambda: _set_tool("pin"),
                                ).props("flat dense size=xs no-caps").style(
                                    "color: var(--bronze); font-weight: 700;"
                                    if canvas_state["tool"] == "pin"
                                    else "color: var(--sand);"
                                )
                            ui.button(
                                "Pan",
                                icon="pan_tool",
                                on_click=lambda: _set_tool("pan"),
                            ).props("flat dense size=xs no-caps").style(
                                "color: var(--bronze); font-weight: 700;"
                                if canvas_state["tool"] == "pan"
                                else "color: var(--sand);"
                            )

                    # Bind smooth client-side drag-to-pan and Ctrl/Cmd+wheel zoom
                    ui.run_javascript(
                        f"""
                        (function() {{
                          const vp = document.querySelector('.rag-canvas-viewport');
                          const stage = document.querySelector('.rag-canvas-stage');
                          if (!vp || !stage) return;
                          let z = {float(canvas_state['zoom'])};
                          let px = {float(canvas_state['pan_x'])};
                          let py = {float(canvas_state['pan_y'])};
                          const apply = () => {{
                            stage.style.transform = `translate(${{px}}px, ${{py}}px) scale(${{z}})`;
                          }};
                          window.__ragCanvasSetTransform = (nz, nx, ny) => {{
                            z = nz; px = nx; py = ny; apply();
                          }};
                          if (vp.dataset.panBound === '1') return;
                          vp.dataset.panBound = '1';
                          let dragging = false, sx = 0, sy = 0;
                          const canPan = {json.dumps(canvas_state['tool'] == 'pan')};
                          vp.addEventListener('mousedown', (e) => {{
                            if (!canPan && e.button !== 1) return;
                            dragging = true; sx = e.clientX - px; sy = e.clientY - py;
                            vp.style.cursor = 'grabbing';
                          }});
                          window.addEventListener('mousemove', (e) => {{
                            if (!dragging) return;
                            px = e.clientX - sx; py = e.clientY - sy; apply();
                          }});
                          window.addEventListener('mouseup', () => {{
                            if (!dragging) return;
                            dragging = false;
                            vp.style.cursor = canPan ? 'grab' : 'crosshair';
                          }});
                          vp.addEventListener('wheel', (e) => {{
                            if (!e.ctrlKey && !e.metaKey) return;
                            e.preventDefault();
                            z = Math.max(0.5, Math.min(3.0, Math.round((z + (e.deltaY < 0 ? 0.15 : -0.15)) * 100) / 100));
                            if (z <= 1.0) {{ px = 0; py = 0; }}
                            apply();
                          }}, {{ passive: false }});
                        }})();
                        """
                    )

                render_canvas_area()

            # --- Right Column: Add Annotation (gated) + Saved Annotations ---
            with ui.column().classes("w-full lg:w-[340px] xl:w-[360px] shrink-0 gap-4"):
                if can_annotate:
                    with (
                        ui.card()
                        .classes("w-full p-4 bg-white shadow-none rounded-xl gap-2")
                        .style("border: 1px solid var(--border-hairline);")
                    ):
                        ui.label("Add Annotation").classes("text-base font-bold").style(
                            "color: var(--espresso);"
                        )
                        ann_type_in = (
                            ui.select(
                                options=["pin", "box", "callout", "arrow", "note"],
                                value="pin",
                                label="Type",
                                on_change=lambda _: _on_field_change("field:type"),
                            )
                            .props("outlined dense bg-color=white")
                            .classes("w-full")
                        )
                        ann_label_in = (
                            ui.input(
                                placeholder="Label (short title)",
                                on_change=lambda _: _on_field_change("field:label"),
                            )
                            .props("outlined dense bg-color=white")
                            .classes("w-full")
                        )
                        ann_note_in = (
                            ui.textarea(
                                placeholder="Note",
                                on_change=lambda _: _on_field_change("field:note"),
                            )
                            .props("outlined dense rows=2 bg-color=white")
                            .classes("w-full")
                        )
                        with ui.row().classes("w-full gap-2 no-wrap"):
                            x_in = (
                                ui.number(
                                    label="X (0–1)",
                                    value=0.5,
                                    min=0.0,
                                    max=1.0,
                                    step=0.01,
                                    on_change=lambda _: _on_field_change("field:x"),
                                )
                                .props("outlined dense bg-color=white")
                                .classes("flex-1 min-w-0 rag-tabular")
                            )
                            y_in = (
                                ui.number(
                                    label="Y (0–1)",
                                    value=0.5,
                                    min=0.0,
                                    max=1.0,
                                    step=0.01,
                                    on_change=lambda _: _on_field_change("field:y"),
                                )
                                .props("outlined dense bg-color=white")
                                .classes("flex-1 min-w-0 rag-tabular")
                            )
                            color_in = (
                                ui.input(
                                    label="Hex",
                                    value="#E11D48",
                                    on_change=lambda _: _on_field_change("field:color"),
                                )
                                .props("outlined dense bg-color=white")
                                .classes("w-24 shrink-0 rag-mono")
                            )
                        ann_tags_in = (
                            ui.input(
                                placeholder="Tags (comma-separated, optional)",
                                on_change=lambda _: _on_field_change("field:tags"),
                            )
                            .props("outlined dense bg-color=white")
                            .classes("w-full")
                        )
                        form_refs.update(
                            {
                                "ann_type_in": ann_type_in,
                                "ann_label_in": ann_label_in,
                                "ann_note_in": ann_note_in,
                                "x_in": x_in,
                                "y_in": y_in,
                                "color_in": color_in,
                                "ann_tags_in": ann_tags_in,
                            }
                        )

                        async def save_annotation() -> None:
                            asset = canvas_state["selected_asset"]
                            if not isinstance(asset, dict):
                                ui.notify("Select an image asset first.", type="warning")
                                return
                            lbl = (ann_label_in.value or "").strip()
                            if not lbl:
                                ui.notify("Enter a label.", type="warning")
                                return
                            color_val = (color_in.value or "#E11D48").strip()
                            if not _HEX_COLOR_RE.match(color_val):
                                ui.notify(
                                    "Enter a valid 6-digit hex color (e.g. #E11D48).",
                                    type="warning",
                                )
                                return
                            try:
                                x_val = _parse_unit_coord(x_in.value, 0.5)
                                y_val = _parse_unit_coord(y_in.value, 0.5)
                            except (TypeError, ValueError):
                                ui.notify(
                                    "X and Y must be numbers between 0 and 1.", type="warning"
                                )
                                return

                            chosen_type = str(ann_type_in.value or "pin")
                            coords: dict[str, Any] = {
                                "x": x_val,
                                "y": y_val,
                                "page_number": _DEFAULT_PAGE,
                            }
                            if chosen_type == "box":
                                coords["width"] = round(min(0.2, 1.0 - x_val) or 0.1, 4)
                                coords["height"] = round(min(0.15, 1.0 - y_val) or 0.1, 4)
                            if chosen_type == "arrow":
                                coords["x2"] = round(min(1.0, x_val + 0.15), 4)
                                coords["y2"] = round(min(1.0, y_val + 0.08), 4)
                            tags = [
                                t.strip().lower()
                                for t in (ann_tags_in.value or "").split(",")
                                if t.strip()
                            ]

                            save_btn.disable()
                            try:
                                ver_id = asset["document_version_id"]
                                res = await api_request(
                                    "POST",
                                    f"/api/drawings/versions/{ver_id}/annotations",
                                    token=get_ui_token(),
                                    json={
                                        "annotation_type": chosen_type,
                                        "label": lbl,
                                        "note": (ann_note_in.value or "").strip(),
                                        "color": color_val,
                                        "coordinates": coords,
                                        "tags": tags[:10],
                                    },
                                )
                            finally:
                                save_btn.enable()
                            if bounce_if_unauthorized(res):
                                return
                            if not res.ok:
                                ui.notify(res.detail, type="negative")
                                return

                            guard["restoring"] = True
                            try:
                                ann_label_in.value = ""
                                ann_note_in.value = ""
                                ann_tags_in.value = ""
                                canvas_state["has_click"] = False
                            finally:
                                guard["restoring"] = False
                            _reset_undo_history()
                            ui.notify("Annotation saved.", type="positive")
                            await reload_annotations()
                            await reload_assets()
                            render_asset_bar.refresh()

                        save_btn = (
                            ui.button(
                                "Save Pin",
                                icon="push_pin",
                                on_click=save_annotation,
                            )
                            .props("dense unelevated no-caps")
                            .classes("w-full text-white px-3 rounded-lg mt-1 font-semibold")
                            .style("background-color: var(--bronze); height: 38px;")
                        )

                # --- Saved Annotations List ---
                with (
                    ui.card()
                    .classes("w-full p-4 bg-white shadow-none rounded-xl")
                    .style("border: 1px solid var(--border-hairline);")
                ):
                    def make_open_edit(ann: dict[str, Any]) -> Callable[[], None]:
                        def _handler() -> None:
                            if (
                                edit_dialog is None
                                or ed_label is None
                                or ed_note is None
                                or ed_status is None
                            ):
                                return
                            edit_ctx["ann"] = ann
                            ed_label.value = str(ann.get("label", ""))
                            ed_note.value = str(ann.get("note", ""))
                            ed_status.value = str(ann.get("status", "open"))
                            edit_dialog.open()

                        return _handler

                    def make_delete_ann(ann_id: str) -> Callable[[], Awaitable[None]]:
                        async def _handler() -> None:
                            res = await api_request(
                                "DELETE",
                                f"/api/drawings/annotations/{ann_id}",
                                token=get_ui_token(),
                            )
                            if bounce_if_unauthorized(res):
                                return
                            if not res.ok:
                                ui.notify(res.detail, type="negative")
                                return
                            ui.notify("Annotation deleted.", type="positive")
                            await reload_annotations()
                            await reload_assets()
                            render_asset_bar.refresh()

                        return _handler

                    @ui.refreshable
                    def render_annotations_list() -> None:
                        anns: list[dict[str, Any]] = canvas_state["annotations"]
                        ui.label(f"Saved Annotations ({len(anns)})").classes(
                            "text-base font-bold mb-2 rag-tabular"
                        ).style("color: var(--espresso);")
                        if not anns:
                            ui.label(
                                "Annotations will appear here once an image is loaded and pinned."
                            ).classes("text-xs").style("color: var(--sand);")
                            return
                        for idx, ann in enumerate(anns, start=1):
                            st = str(ann.get("status", "open"))
                            st_style = (
                                "background-color: var(--color-approved-bg); color: var(--color-approved-text);"
                                if st == "resolved"
                                else "background-color: var(--color-pending-bg); color: var(--color-pending-text);"
                            )
                            with ui.card().classes(
                                "w-full p-2.5 mb-2 shadow-none rounded-lg"
                            ).style(
                                "background-color: var(--bg-app); "
                                "border: 1px solid var(--border-hairline);"
                            ):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-1"
                                ):
                                    ui.label(f"{idx}. {ann.get('label')}").classes(
                                        "text-xs font-bold"
                                    ).style("color: var(--espresso);")
                                    ui.label(st).classes("rag-status-pill").style(st_style)
                                if ann.get("note"):
                                    ui.label(str(ann["note"])).classes(
                                        "text-xs mt-1"
                                    ).style("color: var(--walnut);")
                                ui.label(
                                    f"{ann.get('created_by_code', '')} · "
                                    f"{ann.get('annotation_type', '')}"
                                    + (" · AI" if ann.get("ai_generated") else "")
                                ).classes("text-[10px] rag-mono mt-1").style("color: var(--sand);")
                                if can_annotate and ann.get("can_edit"):
                                    with ui.row().classes("gap-1 mt-1"):
                                        ui.button(
                                            "Edit",
                                            icon="edit",
                                            on_click=make_open_edit(ann),
                                        ).props("flat dense size=xs no-caps").style(
                                            "color: var(--bronze);"
                                        )
                                        ui.button(
                                            "Delete",
                                            icon="delete",
                                            on_click=make_delete_ann(str(ann["id"])),
                                        ).props("flat dense size=xs no-caps").style(
                                            "color: #991B1B;"
                                        )

                    render_annotations_list()

    guard["last_snap"] = _current_snapshot()
    return select_asset_by_version_id