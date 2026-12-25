# -*- coding: utf-8 -*-
"""Interactive slice and 1D curve calibration (three-point momentum or three-line axis)."""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np
from PyQt5.QtCore import QPoint, QRect, Qt
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QWidget

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
    Handle2D,
    Line2D,
    OverlayStyle,
    Polygon2D,
)
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.ui import theme
from bandscope.ui.vector_icons import slanted_ruler_icon

from . import snapshot as snapshot_lib
from .slice_geometry import (
    AXIS_HORIZONTAL,
    AXIS_VERTICAL,
    CURVE_1D_PAGE_KINDS,
    CURVE_PAGE_ONLY_NOTICE,
    CURVE_PAGE_ROLLBACK_FAILED_NOTICE,
    CURVE_PAGE_SERVICE_ID,
    MODE_THREE_LINE,
    MODE_THREE_POINT,
    SINGLE_CURVE_PAGE_KINDS,
    SliceCalibrationContext,
    build_curve_context,
    build_path_slice_context,
    build_slice_context,
    choose_calibration_mode,
    curve_page_from_service,
    curve_page_from_snapshot,
    curve_snapshot_axis_key,
    default_target_unit,
    is_axis_slice_snapshot,
    is_curve_1d_snapshot,
    is_path_slice_snapshot,
)
from .slice_popups import CoordinateBubble, SliceSpacingPopup, SliceZeroPopup

TOOL_SLICE_CALIBRATION = "builtin.calibration:slice_tool"
SLOT_SLICE_CALIBRATION = "builtin.calibration:slice_calibration"
LAYER_SLICE_CALIBRATION = "builtin.calibration:slice_overlay"

HANDLE_P1 = "cal:p1"
HANDLE_P2 = "cal:p2"
HANDLE_ZERO_PT = "cal:zero_pt"
HANDLE_L1 = "cal:l1"
HANDLE_L2 = "cal:l2"
HANDLE_ZERO_LINE = "cal:zero_line"
HANDLE_ZERO_ARROW = "cal:zero_arrow"

LINE_DASHED_LINK = "cal:link"
LINE_REF_1 = "cal:line_1"
LINE_REF_2 = "cal:line_2"
LINE_ZERO = "cal:line_zero"
POLY_ZERO_ARROW = "cal:zero_arrow_poly"

_COLOR_REF = "#3B82F6"
_COLOR_REF_OUTLINE = "#FFFFFF"
_COLOR_ZERO = "#F59E0B"


_UNIT_LABEL_RE = re.compile(r"\(([^()]*)\)\s*$")


def _apply_unit_to_label(label: Any, unit: Any) -> str:
    """保留标签文字，只替换或去掉末尾括号中的单位（与曲线页服务写入口径一致）。"""
    text = str(label or "").rstrip()
    match = _UNIT_LABEL_RE.search(text)
    base = (text[: match.start()] if match else text).rstrip()
    unit_text = str(unit or "").strip()
    if not unit_text:
        return base
    if not base:
        return unit_text
    return f"{base} ({unit_text})"


def _fmt(value: float) -> str:
    v = float(value)
    if abs(v) < 1e-12:
        v = 0.0
    return f"{v:.6g}"


def _parse_float(text: str) -> Optional[float]:
    raw = str(text or "").strip().replace("−", "-")
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


@dataclass
class _ThreePointDraft:
    p1_src: Tuple[float, float]
    p2_src: Tuple[float, float]
    zero_src: Tuple[float, float]
    confirmed_zero_src: Tuple[float, float]
    distance_text: str = ""
    distance_baseline_text: str = ""
    distance_touched: bool = False
    unit_text: str = ""
    unit_touched: bool = False
    zero_h_text: str = ""
    zero_v_text: str = ""
    zero_touched: bool = False
    spacing_open: bool = True
    zero_open: bool = True


@dataclass
class _AxisLineDraft:
    l1_src: float
    l2_src: float
    zero_src: float
    confirmed_zero_src: float
    distance_text: str = ""
    distance_baseline_text: str = ""
    distance_touched: bool = False
    unit_text: str = ""
    unit_touched: bool = False
    zero_text: str = ""
    zero_touched: bool = False
    spacing_open: bool = True
    zero_open: bool = True


class SliceCalibrationSession:
    """Per-activation state for one focused slice or curve page."""

    def __init__(
        self,
        view_id: str,
        page_id: str,
        context: SliceCalibrationContext,
        *,
        visible_x: Optional[Tuple[float, float]] = None,
    ) -> None:
        self.view_id = str(view_id)
        self.page_id = str(page_id)
        self.context = context
        # 单轴页恒用三线，确认后即使单位改变也保持进入工具时的模式。
        self.mode = (
            choose_calibration_mode(context.plane, context.h_unit, context.v_unit)
            if context.can_three_point else MODE_THREE_LINE
        )
        self.active_axis = AXIS_HORIZONTAL if context.h_enabled and not context.v_enabled else AXIS_VERTICAL
        self.three_point: Optional[_ThreePointDraft] = None
        self.axis_drafts: Dict[str, _AxisLineDraft] = {}
        self.drag_target: Optional[str] = None
        if self.mode == MODE_THREE_POINT:
            self.three_point = self._three_point_draft()
        else:
            self._init_line_drafts(visible_x)

    def _three_point_draft(self) -> _ThreePointDraft:
        ctx = self.context
        x_min, x_max, y_min, y_max = ctx.display_bounds()
        hx0, hx1 = x_min + 0.28 * (x_max - x_min), x_min + 0.72 * (x_max - x_min)
        hy0, hy1 = y_min + 0.30 * (y_max - y_min), y_min + 0.70 * (y_max - y_min)
        p1 = ctx.display_data_to_source_index(hx0, hy0)
        p2 = ctx.display_data_to_source_index(hx1, hy1)
        zh = ctx.effective_zero_source_index(AXIS_HORIZONTAL)
        zv = ctx.effective_zero_source_index(AXIS_VERTICAL)
        _, phys_dist = ctx.measure_three_point(p1, p2)
        common_unit = default_target_unit(ctx.h_role, ctx.h_unit or ctx.v_unit)
        dist_text = _fmt(phys_dist)
        return _ThreePointDraft(
            p1_src=p1,
            p2_src=p2,
            zero_src=(zh, zv),
            confirmed_zero_src=(zh, zv),
            distance_text=dist_text,
            distance_baseline_text=dist_text,
            unit_text=common_unit,
            zero_h_text=_fmt(ctx.source_index_to_physical(AXIS_HORIZONTAL, zh)),
            zero_v_text=_fmt(ctx.source_index_to_physical(AXIS_VERTICAL, zv)),
        )

    def _init_line_drafts(self, visible_x: Optional[Tuple[float, float]]) -> None:
        ctx = self.context
        axes = (AXIS_HORIZONTAL,) if ctx.curve_page is not None else (AXIS_HORIZONTAL, AXIS_VERTICAL)
        for axis_key in axes:
            lo_idx, hi_idx = ctx.range_for(axis_key)
            if axis_key == AXIS_HORIZONTAL and visible_x is not None:
                # 缩放后进入定标，两条间距线仍应落在可见的能量区间内。
                lo_idx, hi_idx = sorted(ctx.display_data_to_source_index(x, 0.0)[0] for x in visible_x)
            span = hi_idx - lo_idx if ctx.curve_page is not None else max(hi_idx - lo_idx, 1)
            l1 = float(lo_idx) + 0.25 * span
            l2 = float(lo_idx) + 0.75 * span
            z = ctx.effective_zero_source_index(axis_key)
            if ctx.curve_page is not None and min(abs(z - l1), abs(z - l2)) < 0.05 * span:
                # 零点靠近默认间距线时，整体平移参考线，保留间距与真实零点。
                shift = 0.125 * span if z < (lo_idx + hi_idx) / 2 else -0.125 * span
                l1 += shift
                l2 += shift
            _, gap_phys = ctx.measure_axis_lines(axis_key, l1, l2)
            gap_text = _fmt(gap_phys)
            unit = default_target_unit(ctx.role_for(axis_key), ctx.unit_for(axis_key))
            self.axis_drafts[axis_key] = _AxisLineDraft(
                l1_src=l1,
                l2_src=l2,
                zero_src=z,
                confirmed_zero_src=z,
                distance_text=gap_text,
                distance_baseline_text=gap_text,
                unit_text=unit,
                zero_text=_fmt(ctx.source_index_to_physical(axis_key, z)),
            )

    def current_line_draft(self) -> _AxisLineDraft:
        return self.axis_drafts[self.active_axis]

    def update_context(self, new_context: SliceCalibrationContext) -> None:
        """Refresh coordinates after confirmation or rotation change while keeping drafts."""
        self.context = new_context
        if self.three_point is not None:
            draft = self.three_point
            if not draft.distance_touched:
                _, phys = new_context.measure_three_point(draft.p1_src, draft.p2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
            if not draft.zero_touched:
                draft.zero_h_text = _fmt(new_context.source_index_to_physical(AXIS_HORIZONTAL, draft.zero_src[0]))
                draft.zero_v_text = _fmt(new_context.source_index_to_physical(AXIS_VERTICAL, draft.zero_src[1]))
        for axis_key, draft in self.axis_drafts.items():
            if not draft.distance_touched:
                _, phys = new_context.measure_axis_lines(axis_key, draft.l1_src, draft.l2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
            if not draft.zero_touched:
                draft.zero_text = _fmt(new_context.source_index_to_physical(axis_key, draft.zero_src))
        # Ensure active axis stays enabled if the other is disabled by rotation.
        if self.mode == MODE_THREE_LINE and not new_context.enabled_for(self.active_axis):
            other = AXIS_HORIZONTAL if self.active_axis == AXIS_VERTICAL else AXIS_VERTICAL
            if new_context.enabled_for(other):
                self.active_axis = other


class SliceCalibrationTool:
    """``CanvasTool`` implementation routed by ``builtin.canvas``."""

    cursor_shape = "cross"

    def __init__(self, controller: "SliceCalibrationController") -> None:
        self.controller = controller
        self.tool_id = TOOL_SLICE_CALIBRATION
        self.title = "切片定标"
        self.anchor_id = SLOT_SLICE_CALIBRATION
        self.exclusivity_group = DEFAULT_EXCLUSIVITY_GROUP
        self.owner_plugin_id = "builtin.calibration"

    def on_activate(self, view_id: str) -> None:
        self.controller.on_tool_activated(str(view_id))

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        self.controller.on_tool_deactivated(str(view_id), reason=str(reason or "preempted"))

    def on_pointer_event(self, event: Any) -> EventAction:
        return self.controller.handle_pointer_event(event)


class SliceCalibrationToolProvider:
    """``ext.canvas_tools`` contribution for slice calibration."""

    tool_id = TOOL_SLICE_CALIBRATION
    title = "切片定标"
    anchor_id = SLOT_SLICE_CALIBRATION
    owner_plugin_id = "builtin.calibration"

    def __init__(self, controller: "SliceCalibrationController") -> None:
        self.controller = controller
        self._tool = SliceCalibrationTool(controller)

    @property
    def tool(self) -> Optional[SliceCalibrationTool]:
        if not self.controller.can_activate_on_focused_view():
            return None
        return self._tool


class SliceCalibrationController:
    """Owns the active slice calibration session, overlay layer, popups, and bubble."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self._buttons: List[Any] = []
        self._session: Optional[SliceCalibrationSession] = None
        self._layer: Any = None
        self._spacing_popup: Optional[SliceSpacingPopup] = None
        self._zero_popup: Optional[SliceZeroPopup] = None
        self._bubble: Optional[CoordinateBubble] = None
        self._closed = False
        self._syncing_buttons = False

    # ------------------------------------------------------------------ toolbar button
    def register_button(self, button: Any) -> None:
        if button is not None and button not in self._buttons:
            self._buttons.append(button)
            self._sync_button_state()

    def _first_button(self) -> Optional[QWidget]:
        alive = []
        for btn in self._buttons:
            try:
                _ = btn.isVisible()
                alive.append(btn)
            except RuntimeError:
                continue
        self._buttons = alive
        return alive[0] if alive else None

    def _set_buttons_checked(self, checked: bool) -> None:
        self._syncing_buttons = True
        try:
            for btn in list(self._buttons):
                try:
                    btn.setChecked(bool(checked))
                except RuntimeError:
                    continue
        finally:
            self._syncing_buttons = False

    def _sync_button_state(self) -> None:
        active = self._session is not None
        self._set_buttons_checked(active)

    def _view_host_info(self) -> Tuple[Optional[QWidget], Optional[QRect]]:
        btn = self._first_button()
        if isinstance(btn, QWidget):
            toolbar = btn.window()
            target = getattr(toolbar, "target_widget", None)
            owner = toolbar.parentWidget() or toolbar
            rect = None
            if isinstance(target, QWidget):
                rect = QRect(target.mapToGlobal(target.rect().topLeft()), target.size())
            return owner, rect
        return self.runtime._main_window_parent(), None

    def _safe_popup_owner(self, owner: Any) -> Optional[QWidget]:
        """浮框宿主只接受普通窗口控件；禁止把浮框自身或无主窗口回退到的浮窗当作父控件。"""
        if not isinstance(owner, QWidget):
            return None
        try:
            for widget in (self._spacing_popup, self._zero_popup, self._bubble):
                if widget is None:
                    continue
                if owner is widget or widget.isAncestorOf(owner):
                    return None
            flags = owner.windowFlags()
            if bool(flags & Qt.Popup) or bool(flags & Qt.Tool):
                return None
        except Exception:
            return None
        return owner

    def _ensure_popups(self) -> Tuple[SliceSpacingPopup, SliceZeroPopup, CoordinateBubble]:
        owner, _ = self._view_host_info()
        owner = self._safe_popup_owner(owner)
        if self._spacing_popup is None:
            sp = SliceSpacingPopup(owner)
            sp.confirm_requested.connect(self.confirm_spacing)
            sp.reset_requested.connect(self.reset_spacing)
            sp.axis_toggle_requested.connect(self.toggle_axis)
            sp.distance_edited.connect(self._on_distance_edited)
            sp.unit_edited.connect(self._on_unit_edited)
            self._spacing_popup = sp
        elif owner is not None and self._spacing_popup.parentWidget() is not owner:
            self._spacing_popup.setParent(owner, self._spacing_popup.windowFlags())
        if self._zero_popup is None:
            zp = SliceZeroPopup(owner)
            zp.confirm_requested.connect(self.confirm_zero)
            zp.reset_requested.connect(self.reset_zero)
            zp.primary_edited.connect(self._on_zero_primary_edited)
            zp.secondary_edited.connect(self._on_zero_secondary_edited)
            self._zero_popup = zp
        elif owner is not None and self._zero_popup.parentWidget() is not owner:
            self._zero_popup.setParent(owner, self._zero_popup.windowFlags())
        if self._bubble is None:
            self._bubble = CoordinateBubble(owner)
        elif owner is not None and self._bubble.parentWidget() is not owner:
            self._bubble.setParent(owner, self._bubble.windowFlags())
        return self._spacing_popup, self._zero_popup, self._bubble

    # ------------------------------------------------------------------ eligibility
    def _view_page_record(self, view_id: str, view: Any = None) -> Tuple[str, Any]:
        workspace = getattr(self.runtime, "_workspace", None)
        page_id = str(getattr(view, "page_id", "") or "") if view is not None else ""
        if not page_id and workspace is not None:
            try:
                for record in workspace.list_views() or ():
                    if str(getattr(record, "view_id", "") or "") == str(view_id):
                        page_id = str(getattr(record, "page_id", "") or "")
                        break
            except Exception:
                page_id = ""
        if not page_id and workspace is not None:
            try:
                active = workspace.active_view()
                if active is not None and str(getattr(active, "view_id", "") or "") == str(view_id):
                    page_id = str(getattr(active, "page_id", "") or "")
            except Exception:
                page_id = ""
        page = None
        if page_id and workspace is not None:
            try:
                page = workspace.get_page(page_id)
            except Exception:
                page = None
        return page_id, page

    def _optional_service(self, service_id: str) -> Any:
        ctx = getattr(self.runtime, "_ctx", None)
        if ctx is None:
            return None
        getter = getattr(ctx, "get_service", None)
        if not callable(getter):
            return None
        try:
            return getter(service_id, required=False)
        except Exception:
            return None

    def _read_curve_axes_payload(self, page_id: str) -> Optional[Dict[str, Any]]:
        if not page_id:
            return None
        service = self._optional_service(CURVE_PAGE_SERVICE_ID)
        if service is None:
            return None
        reader = getattr(service, "read_curve_axes", None)
        if not callable(reader):
            return None
        try:
            payload = reader(str(page_id))
        except Exception as exc:
            return {"ok": False, "code": "service_error", "message": str(exc)}
        if not isinstance(payload, Mapping):
            return {"ok": False, "code": "service_error", "message": "曲线页服务返回了无效结果。"}
        return dict(payload)

    def _curve_snapshot(self, view_id: str) -> Any:
        canvas = getattr(self.runtime, "_canvas", None)
        if canvas is None:
            return None
        try:
            return canvas.capture_view_snapshot(str(view_id))
        except Exception:
            return None

    def _can_activate_curve_page(self, view_id: str, page_id: str, page_kind: str) -> bool:
        snap = self._curve_snapshot(view_id)
        if is_curve_1d_snapshot(snap):
            key = curve_snapshot_axis_key(snap)
            if key:
                return key == "E"
        payload = self._read_curve_axes_payload(page_id)
        if payload is not None and bool(payload.get("ok")):
            if str(payload.get("x_axis_key") or "").strip().upper() != "E":
                return False
            if not list(payload.get("curves") or ()):
                return False
            return True
        return False

    def can_activate_on_focused_view(self) -> bool:
        if self._closed:
            return False
        workspace = self.runtime._workspace
        canvas = self.runtime._canvas
        if workspace is None or canvas is None:
            return False
        try:
            view = workspace.active_view()
            if view is None or not getattr(view, "view_id", None):
                return False
            view_id = str(view.view_id)
            page_id, page = self._view_page_record(view_id, view)
            page_kind = str(getattr(page, "page_kind", "") or "")
            if page_kind in CURVE_1D_PAGE_KINDS:
                return self._can_activate_curve_page(view_id, page_id, page_kind)
            snap = canvas.capture_view_snapshot(view_id)
            return is_axis_slice_snapshot(snap, page_kind=page_kind) or is_path_slice_snapshot(
                snap, page_kind=page_kind
            )
        except Exception:
            return False

    def _curve_source_snapshot(self, page_id: str, source_id: str) -> Any:
        if not source_id:
            return None
        snap = None
        try:
            snap = self.runtime._source_snapshot(page_id=page_id or None, source_id=source_id)
        except Exception:
            snap = None
        if snap is not None:
            resolved = str(getattr(snap, "source_id", "") or "")
            if resolved and resolved != str(source_id):
                try:
                    alt = self.runtime._source_snapshot(source_id=source_id)
                except Exception:
                    alt = None
                if alt is not None:
                    snap = alt
        return snap

    def _build_1d_context(
        self,
        view_id: str,
        page_id: str,
        page_kind: str,
        *,
        page: Any = None,
        view_snap: Any = None,
    ) -> SliceCalibrationContext:
        page_params = self.runtime._page_params(page) if page is not None else {}
        single = page_kind in SINGLE_CURVE_PAGE_KINDS
        payload = self._read_curve_axes_payload(page_id)
        descriptor = payload if payload is not None and bool(payload.get("ok")) else None
        snap = view_snap if view_snap is not None else self._curve_snapshot(view_id)
        if single:
            if is_curve_1d_snapshot(snap):
                binding = curve_page_from_snapshot(
                    snap,
                    page_kind=page_kind,
                    recomputable=bool(descriptor.get("recomputable", False)) if descriptor else False,
                    x_unit=str(descriptor.get("x_unit") or "") if descriptor else "",
                    source_id=str(descriptor.get("source_id") or "") if descriptor else None,
                    x_match_policy=str(descriptor.get("x_match_policy") or "shared") if descriptor else "shared",
                    base_curve_id=str(descriptor.get("base_curve_id") or "") if descriptor else None,
                )
            elif descriptor is not None:
                binding = curve_page_from_service(
                    descriptor,
                    page_kind=page_kind,
                    single_curve=True,
                )
            elif payload is not None and not bool(payload.get("ok")):
                raise ValueError(str(payload.get("message") or "无法读取曲线页横轴信息。"))
            elif isinstance(snap, DataSnapshot) and getattr(snap, "kind", None) is DataKind.CURVE_1D:
                raise ValueError("当前页横轴不是能量轴，无法定标。")
            else:
                raise ValueError("无法读取当前曲线页的曲线数据。")
        else:
            if descriptor is None:
                if payload is not None and not bool(payload.get("ok")):
                    raise ValueError(str(payload.get("message") or "无法读取曲线页横轴信息。"))
                raise ValueError("曲线页服务不可用，无法定标该页面。")
            binding = curve_page_from_service(
                descriptor,
                page_kind=page_kind,
                single_curve=False,
            )
        source_id = str(binding.get("source_id") or "")
        source_snap = self._curve_source_snapshot(page_id, source_id)
        return build_curve_context(
            binding,
            source_snap,
            view_id=str(view_id),
            page_id=page_id,
            page_params=page_params,
        )

    def _build_context_for_view(self, view_id: str) -> SliceCalibrationContext:
        workspace = self.runtime._workspace
        canvas = self.runtime._canvas
        if workspace is None or canvas is None:
            raise ValueError("工作区或画布服务不可用。")
        view_snap = canvas.capture_view_snapshot(str(view_id))
        page_id = str(getattr(view_snap, "page_id", "") or "")
        page = None
        if not page_id:
            page_id, page = self._view_page_record(view_id)
        elif page_id:
            try:
                page = workspace.get_page(page_id)
            except Exception:
                page = None
        page_kind = str(getattr(page, "page_kind", "") or "")
        if page_kind in CURVE_1D_PAGE_KINDS:
            return self._build_1d_context(
                str(view_id), page_id, page_kind, page=page, view_snap=view_snap
            )
        source_id = str(getattr(view_snap, "source_id", "") or "")
        if not source_id and page is not None:
            source_id = str(getattr(page, "source_id", "") or "")
        source_snap = self.runtime._source_snapshot(page_id=page_id or None, source_id=source_id or None)
        if is_path_slice_snapshot(view_snap, page_kind=page_kind):
            return build_path_slice_context(
                view_snap,
                source_snap,
                view_id=str(view_id),
                page_id=page_id,
            )
        return build_slice_context(
            view_snap,
            source_snap,
            view_id=str(view_id),
            page_id=page_id,
            page_kind=page_kind,
        )

    # ------------------------------------------------------------------ lifecycle
    def on_toolbar_toggled(self, checked: bool) -> None:
        if self._syncing_buttons or self._closed:
            return
        workspace = self.runtime._workspace
        canvas = self.runtime._canvas
        if workspace is None or canvas is None:
            self._set_buttons_checked(False)
            return
        view = workspace.active_view()
        if view is None or not getattr(view, "view_id", None):
            self._set_buttons_checked(False)
            return
        view_id = str(view.view_id)
        if checked:
            ok = False
            try:
                ok = bool(canvas.activate_tool(view_id, TOOL_SLICE_CALIBRATION))
            except Exception:
                ok = False
            if not ok:
                self._set_buttons_checked(False)
                self.runtime._notify("warning", "当前视图不支持切片定标。")
        else:
            try:
                canvas.deactivate_tool(view_id, reason="toolbar_toggle")
            except Exception:
                self.on_tool_deactivated(view_id, reason="toolbar_toggle")

    def on_tool_activated(self, view_id: str) -> None:
        if self._closed:
            return
        try:
            ctx = self._build_context_for_view(view_id)
        except Exception as exc:
            self.runtime._notify("warning", f"无法启用切片定标：{exc}")
            self._set_buttons_checked(False)
            return
        self._release_layer()
        visible_x = self._overlay_bounds(ctx)[:2] if ctx.curve_page is not None else None
        self._session = SliceCalibrationSession(view_id, ctx.page_id, ctx, visible_x=visible_x)
        try:
            self._layer = self.runtime._canvas.acquire_overlay_layer(
                str(view_id), LAYER_SLICE_CALIBRATION, z_order=85
            )
        except Exception:
            self._layer = None
        self._sync_button_state()
        self._render_overlay()
        self._sync_popups(show_if_open=True)

    def on_tool_deactivated(self, view_id: str, reason: str = "preempted") -> None:
        # Always clear unconfirmed drafts when exiting tool or switching view!
        if self._session is not None and (not view_id or self._session.view_id == str(view_id)):
            self._session = None
        self._release_layer()
        self._hide_popups()
        self._sync_button_state()

    def on_workspace_focus_changed(self, _payload: Any = None) -> None:
        session = self._session
        if session is None:
            return
        workspace = self.runtime._workspace
        if workspace is None:
            return
        active = workspace.active_view()
        active_vid = str(getattr(active, "view_id", "") or "") if active is not None else ""
        if active_vid != session.view_id:
            try:
                self.runtime._canvas.deactivate_tool(session.view_id, reason="view_unfocused")
            except Exception:
                pass
            self.on_tool_deactivated(session.view_id, reason="view_unfocused")

    def on_workspace_page_updated(self, payload: Any = None) -> None:
        session = self._session
        if session is None:
            return
        pid = str((payload or {}).get("page_id") or "") if isinstance(payload, dict) else ""
        if pid and pid != session.page_id:
            return
        try:
            ctx = self._build_context_for_view(session.view_id)
        except Exception:
            return
        session.update_context(ctx)
        self._render_overlay()
        self._sync_popups(show_if_open=False)

    def on_curve_zoom_changed(self, payload: Any) -> None:
        session = self._session
        if session is None or session.context.curve_page is None:
            return
        if isinstance(payload, Mapping) and payload.get("view_id") == session.view_id:
            self._render_overlay()

    def handle_escape(self, view_id: str = "") -> bool:
        session = self._session
        if session is None:
            return False
        any_visible = bool(
            (self._spacing_popup is not None and self._spacing_popup.isVisible())
            or (self._zero_popup is not None and self._zero_popup.isVisible())
        )
        if any_visible:
            self._hide_popups()
            return True
        return False

    def _release_layer(self) -> None:
        layer, self._layer = self._layer, None
        if layer is not None:
            try:
                layer.clear()
                layer.release()
            except Exception:
                pass

    def _hide_popups(self) -> None:
        for widget in (self._spacing_popup, self._zero_popup, self._bubble):
            if widget is not None:
                try:
                    widget.hide()
                except Exception:
                    pass

    def dispose(self) -> None:
        self._closed = True
        self._session = None
        self._release_layer()
        for attr in ("_spacing_popup", "_zero_popup", "_bubble"):
            widget = getattr(self, attr, None)
            setattr(self, attr, None)
            if widget is not None:
                try:
                    cleanup = getattr(widget, "cleanup", None)
                    if callable(cleanup):
                        cleanup()
                    else:
                        widget.hide()
                        widget.deleteLater()
                except Exception:
                    pass
        self._buttons.clear()

    # ------------------------------------------------------------------ properties for tests
    @property
    def session(self) -> Optional[SliceCalibrationSession]:
        return self._session

    @property
    def spacing_popup(self) -> Optional[SliceSpacingPopup]:
        return self._spacing_popup

    @property
    def zero_popup(self) -> Optional[SliceZeroPopup]:
        return self._zero_popup

    @property
    def bubble(self) -> Optional[CoordinateBubble]:
        return self._bubble

    # ------------------------------------------------------------------ axis toggle
    def toggle_axis(self) -> bool:
        session = self._session
        if session is None or session.mode != MODE_THREE_LINE:
            return False
        other = AXIS_HORIZONTAL if session.active_axis == AXIS_VERTICAL else AXIS_VERTICAL
        if not session.context.enabled_for(other):
            reason = session.context.disabled_reason_for(other) or "该轴当前不可定标。"
            self.runtime._notify("warning", reason)
            return False
        session.active_axis = other
        self._render_overlay()
        self._sync_popups(show_if_open=False)
        return True

    # ------------------------------------------------------------------ popup sync
    def _sync_popups(self, *, show_if_open: bool = False) -> None:
        session = self._session
        if session is None:
            self._hide_popups()
            return
        sp, zp, _bubble = self._ensure_popups()
        ctx = session.context
        _, view_rect = self._view_host_info()
        if view_rect is not None and view_rect.isValid():
            sp_default = QPoint(view_rect.left() + 18, view_rect.top() + 18)
            zp_default = QPoint(view_rect.left() + 18, view_rect.top() + 72)
        else:
            sp_default = QPoint(120, 120)
            zp_default = QPoint(120, 174)
        bubble_rect = None
        if self._bubble is not None and self._bubble.isVisible():
            bubble_rect = QRect(self._bubble.pos(), self._bubble.size())

        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            sp.set_axis_toggle(visible=False)
            sp.set_values(draft.distance_text, draft.unit_text)
            sp.set_error("")
            sp.place_in_view(view_rect, sp_default, avoid=bubble_rect)
            zp.configure_fields(
                primary_label=ctx.h_label,
                primary_value=draft.zero_h_text,
                secondary_visible=True,
                secondary_label=ctx.v_label,
                secondary_value=draft.zero_v_text,
            )
            zp.set_error("")
            zp.place_in_view(view_rect, zp_default, avoid=bubble_rect)
            if show_if_open or draft.spacing_open:
                sp.show_overlay() if draft.spacing_open else sp.hide()
            else:
                sp.hide()
            if show_if_open or draft.zero_open:
                zp.show_overlay() if draft.zero_open else zp.hide()
            else:
                zp.hide()
        else:
            axis_key = session.active_axis
            other = AXIS_HORIZONTAL if axis_key == AXIS_VERTICAL else AXIS_VERTICAL
            other_enabled = ctx.enabled_for(other)
            current_name = "横轴" if axis_key == AXIS_HORIZONTAL else "纵轴"
            other_name = "横轴" if other == AXIS_HORIZONTAL else "纵轴"
            tooltip = (
                f"当前定标{current_name}（{ctx.label_for(axis_key)}），点击切换到{other_name}"
                if other_enabled
                else f"当前定标{current_name}（{ctx.label_for(axis_key)}）；{other_name}已禁用：{ctx.disabled_reason_for(other)}"
            )
            draft = session.current_line_draft()
            sp.set_axis_toggle(
                visible=ctx.curve_page is None,
                axis=axis_key,
                enabled=other_enabled,
                tooltip=tooltip,
            )
            sp.set_values(draft.distance_text, draft.unit_text)
            sp.set_error("")
            sp.place_in_view(view_rect, sp_default, avoid=bubble_rect)
            zp.configure_fields(
                primary_label=ctx.label_for(axis_key),
                primary_value=draft.zero_text,
                secondary_visible=False,
            )
            zp.set_error("")
            zp.place_in_view(view_rect, zp_default, avoid=bubble_rect)
            if draft.spacing_open:
                sp.show_overlay()
            else:
                sp.hide()
            if draft.zero_open:
                zp.show_overlay()
            else:
                zp.hide()

    # ------------------------------------------------------------------ editing callbacks
    def _on_distance_edited(self, text: str) -> None:
        session = self._session
        if session is None:
            return
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            session.three_point.distance_text = str(text)
            session.three_point.distance_touched = True
        else:
            draft = session.current_line_draft()
            draft.distance_text = str(text)
            draft.distance_touched = True

    def _on_unit_edited(self, text: str) -> None:
        session = self._session
        if session is None:
            return
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            session.three_point.unit_text = str(text)
            session.three_point.unit_touched = True
        else:
            draft = session.current_line_draft()
            draft.unit_text = str(text)
            draft.unit_touched = True

    def _on_zero_primary_edited(self, text: str) -> None:
        session = self._session
        if session is None:
            return
        ctx = session.context
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            draft.zero_h_text = str(text)
            draft.zero_touched = True
            value = _parse_float(text)
            if value is not None:
                zh = ctx.physical_to_source_index(AXIS_HORIZONTAL, value)
                draft.zero_src = (zh, draft.zero_src[1])
                self._render_overlay()
        else:
            axis_key = session.active_axis
            draft = session.current_line_draft()
            draft.zero_text = str(text)
            draft.zero_touched = True
            value = _parse_float(text)
            if value is not None:
                draft.zero_src = ctx.physical_to_source_index(axis_key, value)
                self._render_overlay()

    def _on_zero_secondary_edited(self, text: str) -> None:
        session = self._session
        if session is None or session.mode != MODE_THREE_POINT or session.three_point is None:
            return
        ctx = session.context
        draft = session.three_point
        draft.zero_v_text = str(text)
        draft.zero_touched = True
        value = _parse_float(text)
        if value is not None:
            zv = ctx.physical_to_source_index(AXIS_VERTICAL, value)
            draft.zero_src = (draft.zero_src[0], zv)
            self._render_overlay()

    # ------------------------------------------------------------------ confirm / reset
    def confirm_spacing(self) -> Dict[str, Any]:
        session = self._session
        if session is None:
            return {"ok": False, "code": "inactive", "message": "定标工具未激活。"}
        ctx = session.context
        sp, _zp, _b = self._ensure_popups()
        try:
            if session.mode == MODE_THREE_POINT and session.three_point is not None:
                if not ctx.can_three_point:
                    raise ValueError("当前旋转状态下无法同时定标横纵轴。")
                draft = session.three_point
                target = _parse_float(draft.distance_text)
                if target is None or target <= 0.0:
                    raise ValueError("间距必须是有限的正数。")
                coords, units, meta = snapshot_lib.slice_spacing_three_point(
                    ctx.h_values,
                    ctx.v_values,
                    draft.p1_src,
                    draft.p2_src,
                    target,
                    unit=str(draft.unit_text or "").strip(),
                    h_role=ctx.h_role,
                    v_role=ctx.v_role,
                    zero_point=draft.confirmed_zero_src,
                )
            else:
                axis_key = session.active_axis
                if not ctx.enabled_for(axis_key):
                    raise ValueError(ctx.disabled_reason_for(axis_key) or "当前轴不可定标。")
                draft = session.current_line_draft()
                target = _parse_float(draft.distance_text)
                if target is None or target <= 0.0:
                    raise ValueError("间距必须是有限的正数。")
                coords, units, meta = snapshot_lib.slice_spacing_single_axis(
                    ctx.values_for(axis_key),
                    draft.l1_src,
                    draft.l2_src,
                    target,
                    unit=str(draft.unit_text or "").strip(),
                    role=ctx.role_for(axis_key),
                    zero_index=draft.confirmed_zero_src,
                )
        except Exception as exc:
            msg = str(exc or "间距定标参数无效。")
            sp.set_error(msg)
            return {"ok": False, "code": "invalid_params", "message": msg}

        if ctx.curve_page is not None:
            outcome = self._commit_curve_axis(
                ctx,
                kind="slice_spacing",
                new_axis=np.asarray(coords.get("E"), dtype=np.float64),
                units=units,
                metadata=meta,
                message="间距定标已应用。",
            )
        else:
            outcome = self.runtime.apply_axes_in_place(
                source_id=ctx.source_id,
                page_id=ctx.page_id,
                kind="slice_spacing",
                x=coords.get("X"),
                y=coords.get("Y"),
                e=coords.get("E"),
                units=units,
                metadata=meta,
                expected_data_generation=ctx.data_generation,
                message="间距定标已应用。",
            )
        if not outcome.get("ok"):
            msg = str(outcome.get("message") or "提交间距定标失败。")
            sp.set_error(msg)
            return outcome

        # Refresh context keeping markers at exact source indices & mode locked!
        try:
            new_ctx = self._build_context_for_view(session.view_id)
        except Exception:
            new_ctx = ctx
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            session.three_point.distance_touched = False
            session.three_point.unit_touched = False
            session.three_point.spacing_open = False
        else:
            draft = session.current_line_draft()
            draft.distance_touched = False
            draft.unit_touched = False
            draft.spacing_open = False
        session.update_context(new_ctx)
        self._render_overlay()
        self._sync_popups(show_if_open=False)
        return outcome

    def reset_spacing(self) -> None:
        session = self._session
        if session is None:
            return
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            draft.distance_text = draft.distance_baseline_text
            draft.distance_touched = False
            draft.spacing_open = False
        else:
            draft = session.current_line_draft()
            draft.distance_text = draft.distance_baseline_text
            draft.distance_touched = False
            draft.spacing_open = False
        self._sync_popups(show_if_open=False)

    def confirm_zero(self) -> Dict[str, Any]:
        session = self._session
        if session is None:
            return {"ok": False, "code": "inactive", "message": "定标工具未激活。"}
        ctx = session.context
        _sp, zp, _b = self._ensure_popups()
        try:
            if session.mode == MODE_THREE_POINT and session.three_point is not None:
                if not ctx.can_three_point:
                    raise ValueError("当前旋转状态下无法同时定标横纵轴零点。")
                draft = session.three_point
                coords, units, meta = snapshot_lib.slice_zero_three_point(
                    ctx.h_values,
                    ctx.v_values,
                    draft.zero_src,
                    h_role=ctx.h_role,
                    v_role=ctx.v_role,
                    h_unit=ctx.h_unit,
                    v_unit=ctx.v_unit,
                )
            else:
                axis_key = session.active_axis
                if not ctx.enabled_for(axis_key):
                    raise ValueError(ctx.disabled_reason_for(axis_key) or "当前轴不可定标。")
                draft = session.current_line_draft()
                coords, units, meta = snapshot_lib.slice_zero_single_axis(
                    ctx.values_for(axis_key),
                    draft.zero_src,
                    role=ctx.role_for(axis_key),
                    unit=ctx.unit_for(axis_key),
                )
        except Exception as exc:
            msg = str(exc or "零点定标参数无效。")
            zp.set_error(msg)
            return {"ok": False, "code": "invalid_params", "message": msg}

        if ctx.curve_page is not None:
            outcome = self._commit_curve_axis(
                ctx,
                kind="slice_zero",
                new_axis=np.asarray(coords.get("E"), dtype=np.float64),
                units=units,
                metadata=meta,
                message="零点定标已应用。",
            )
        else:
            outcome = self.runtime.apply_axes_in_place(
                source_id=ctx.source_id,
                page_id=ctx.page_id,
                kind="slice_zero",
                x=coords.get("X"),
                y=coords.get("Y"),
                e=coords.get("E"),
                units=units,
                metadata=meta,
                expected_data_generation=ctx.data_generation,
                message="零点定标已应用。",
            )
        if not outcome.get("ok"):
            msg = str(outcome.get("message") or "提交零点定标失败。")
            zp.set_error(msg)
            return outcome

        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            session.three_point.confirmed_zero_src = session.three_point.zero_src
            session.three_point.zero_touched = False
            session.three_point.zero_open = False
        else:
            draft = session.current_line_draft()
            draft.confirmed_zero_src = draft.zero_src
            draft.zero_touched = False
            draft.zero_open = False
        try:
            new_ctx = self._build_context_for_view(session.view_id)
        except Exception:
            new_ctx = ctx
        session.update_context(new_ctx)
        self._render_overlay()
        self._sync_popups(show_if_open=False)
        return outcome

    def reset_zero(self) -> None:
        session = self._session
        if session is None:
            return
        ctx = session.context
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            draft.zero_src = draft.confirmed_zero_src
            draft.zero_h_text = _fmt(ctx.source_index_to_physical(AXIS_HORIZONTAL, draft.zero_src[0]))
            draft.zero_v_text = _fmt(ctx.source_index_to_physical(AXIS_VERTICAL, draft.zero_src[1]))
            draft.zero_touched = False
            draft.zero_open = False
        else:
            axis_key = session.active_axis
            draft = session.current_line_draft()
            draft.zero_src = draft.confirmed_zero_src
            draft.zero_text = _fmt(ctx.source_index_to_physical(axis_key, draft.zero_src))
            draft.zero_touched = False
            draft.zero_open = False
        self._render_overlay()
        self._sync_popups(show_if_open=False)

    # ------------------------------------------------------------------ pointer drag
    def handle_pointer_event(self, event: Any) -> EventAction:
        session = self._session
        if session is None or self._closed:
            return EventAction.PASS_THROUGH
        phase = str(getattr(event, "phase", "") or "")
        button = str(getattr(event, "button", "none") or "none")
        hit_handle = getattr(event, "hit_handle_id", None)
        hit_overlay = getattr(event, "hit_overlay_id", None)
        data_xy = getattr(event, "data_xy", None)

        if phase == "cancel":
            session.drag_target = None
            if self._bubble is not None:
                self._bubble.hide()
            return EventAction.PASS_THROUGH

        if phase == "press" and button == "left":
            target = self._pick_target(session, hit_handle, hit_overlay)
            if target is None:
                return EventAction.PASS_THROUGH
            session.drag_target = target
            self._open_popup_for_target(session, target)
            if data_xy is not None:
                self._update_drag(session, target, data_xy)
            else:
                self._show_bubble_for_target(session, target)
            return EventAction.CONSUME

        if phase == "move" and session.drag_target is not None:
            if data_xy is not None:
                self._update_drag(session, session.drag_target, data_xy)
            return EventAction.CONSUME

        if phase == "release" and session.drag_target is not None:
            target = session.drag_target
            if data_xy is not None:
                self._update_drag(session, target, data_xy)
            session.drag_target = None
            if self._bubble is not None:
                self._bubble.hide()
            return EventAction.CONSUME

        return EventAction.PASS_THROUGH

    @staticmethod
    def _pick_target(session: SliceCalibrationSession, hit_handle: Any, hit_overlay: Any) -> Optional[str]:
        if session.mode == MODE_THREE_POINT:
            if hit_handle in (HANDLE_P1, HANDLE_P2, HANDLE_ZERO_PT, HANDLE_ZERO_ARROW):
                return HANDLE_ZERO_PT if hit_handle == HANDLE_ZERO_ARROW else str(hit_handle)
            if hit_overlay == POLY_ZERO_ARROW:
                return HANDLE_ZERO_PT
            return None
        if hit_handle in (HANDLE_L1, HANDLE_L2, HANDLE_ZERO_LINE, HANDLE_ZERO_ARROW):
            return HANDLE_ZERO_LINE if hit_handle == HANDLE_ZERO_ARROW else str(hit_handle)
        if hit_overlay == LINE_REF_1:
            return HANDLE_L1
        if hit_overlay == LINE_REF_2:
            return HANDLE_L2
        if hit_overlay in (LINE_ZERO, POLY_ZERO_ARROW):
            return HANDLE_ZERO_LINE
        return None

    def _open_popup_for_target(self, session: SliceCalibrationSession, target: str) -> None:
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            if target in (HANDLE_P1, HANDLE_P2):
                session.three_point.spacing_open = True
            else:
                session.three_point.zero_open = True
        else:
            draft = session.current_line_draft()
            if target in (HANDLE_L1, HANDLE_L2):
                draft.spacing_open = True
            else:
                draft.zero_open = True
        self._sync_popups(show_if_open=False)

    def _update_drag(self, session: SliceCalibrationSession, target: str, data_xy: Tuple[float, float]) -> None:
        ctx = session.context
        cx, cy = ctx.clamp_display_point(float(data_xy[0]), float(data_xy[1]))
        src_h, src_v = ctx.display_data_to_source_index(cx, cy)

        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            if target == HANDLE_P1:
                draft.p1_src = (src_h, src_v)
                _, phys = ctx.measure_three_point(draft.p1_src, draft.p2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
                draft.distance_touched = False
            elif target == HANDLE_P2:
                draft.p2_src = (src_h, src_v)
                _, phys = ctx.measure_three_point(draft.p1_src, draft.p2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
                draft.distance_touched = False
            elif target == HANDLE_ZERO_PT:
                draft.zero_src = (src_h, src_v)
                draft.zero_h_text = _fmt(ctx.source_index_to_physical(AXIS_HORIZONTAL, src_h))
                draft.zero_v_text = _fmt(ctx.source_index_to_physical(AXIS_VERTICAL, src_v))
                draft.zero_touched = False
        else:
            axis_key = session.active_axis
            draft = session.current_line_draft()
            coord = src_h if axis_key == AXIS_HORIZONTAL else src_v
            if target == HANDLE_L1:
                draft.l1_src = coord
                _, phys = ctx.measure_axis_lines(axis_key, draft.l1_src, draft.l2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
                draft.distance_touched = False
            elif target == HANDLE_L2:
                draft.l2_src = coord
                _, phys = ctx.measure_axis_lines(axis_key, draft.l1_src, draft.l2_src)
                txt = _fmt(phys)
                draft.distance_text = txt
                draft.distance_baseline_text = txt
                draft.distance_touched = False
            elif target == HANDLE_ZERO_LINE:
                draft.zero_src = coord
                draft.zero_text = _fmt(ctx.source_index_to_physical(axis_key, coord))
                draft.zero_touched = False

        self._render_overlay()
        self._show_bubble_for_target(session, target)
        self._sync_popups(show_if_open=False)

    def _show_bubble_for_target(self, session: SliceCalibrationSession, target: str) -> None:
        _, _, bubble = self._ensure_popups()
        ctx = session.context
        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            pt = (
                draft.p1_src
                if target == HANDLE_P1
                else (draft.p2_src if target == HANDLE_P2 else draft.zero_src)
            )
            ph = ctx.source_index_to_physical(AXIS_HORIZONTAL, pt[0])
            pv = ctx.source_index_to_physical(AXIS_VERTICAL, pt[1])
            uh = f" {ctx.h_unit}" if ctx.h_unit else ""
            uv = f" {ctx.v_unit}" if ctx.v_unit else ""
            text = f"{ctx.h_label}: {_fmt(ph)}{uh}\n{ctx.v_label}: {_fmt(pv)}{uv}"
        else:
            axis_key = session.active_axis
            draft = session.current_line_draft()
            val = (
                draft.l1_src
                if target == HANDLE_L1
                else (draft.l2_src if target == HANDLE_L2 else draft.zero_src)
            )
            phys = ctx.source_index_to_physical(axis_key, val)
            unit = ctx.unit_for(axis_key)
            suffix = f" {unit}" if unit else ""
            text = f"{ctx.label_for(axis_key)}: {_fmt(phys)}{suffix}"
        _, view_rect = self._view_host_info()
        bubble_rect = bubble.show_text_at(text, QCursor.pos(), view_rect=view_rect)
        if self._spacing_popup is not None:
            self._spacing_popup.avoid_bubble(bubble_rect)
        if self._zero_popup is not None:
            self._zero_popup.avoid_bubble(bubble_rect)

    # ------------------------------------------------------------------ 1D curve commit
    def _update_page_params(
        self, page_id: str, updates: Mapping[str, Any], *, recompute: bool = True
    ) -> Dict[str, Any]:
        workspace = getattr(self.runtime, "_workspace", None)
        updater = getattr(workspace, "update_page_params", None) if workspace is not None else None
        if not callable(updater):
            return {"ok": False, "code": "workspace_unavailable", "message": "工作区不支持更新页面参数。"}
        if not str(page_id or "").strip():
            return {"ok": False, "code": "page_not_found", "message": "缺少目标页面标识。"}
        try:
            receipt = updater(str(page_id), dict(updates), recompute=bool(recompute))
        except Exception as exc:
            return {"ok": False, "code": "page_write_failed", "message": str(exc)}
        if isinstance(receipt, Mapping):
            ok = bool(receipt.get("ok"))
            code = str(receipt.get("code") or "")
            msg = str(receipt.get("message") or "")
        else:
            ok = bool(getattr(receipt, "ok", False))
            code = str(getattr(receipt, "code", "") or "")
            msg = str(getattr(receipt, "message", "") or "")
        return {"ok": ok, "code": code or ("ok" if ok else "page_write_failed"), "message": msg}

    def _read_single_curve_base(self, page_id: str) -> Optional[Dict[str, Any]]:
        workspace = getattr(self.runtime, "_workspace", None)
        getter = getattr(workspace, "get_page", None) if workspace is not None else None
        if not callable(getter) or not str(page_id or "").strip():
            return None
        try:
            page = getter(str(page_id))
        except Exception:
            return None
        provenance = getattr(page, "provenance", None)
        if not isinstance(provenance, Mapping):
            return None
        params = provenance.get("params")
        if not isinstance(params, Mapping):
            return None
        base = params.get("base_curve")
        if not isinstance(base, Mapping):
            return None
        return copy.deepcopy(dict(base))

    def _write_single_curve_x(
        self, ctx: SliceCalibrationContext, page_x: Any, unit: str = ""
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        old_base = self._read_single_curve_base(ctx.page_id)
        if old_base is None:
            return None, {
                "ok": False,
                "code": "page_curve_missing",
                "message": "页面缺少可写入的曲线数据。",
            }
        updated = dict(old_base)
        values = np.asarray(page_x, dtype=np.float64).reshape(-1)
        updated["x_data"] = [float(v) for v in values]
        unit_text = str(unit or "").strip()
        updated["x_unit"] = unit_text
        if unit_text or "xlabel" in updated:
            updated["xlabel"] = _apply_unit_to_label(updated.get("xlabel"), unit_text)
        result = self._update_page_params(ctx.page_id, {"base_curve": updated}, recompute=True)
        if not result.get("ok"):
            return old_base, {
                "ok": False,
                "code": str(result.get("code") or "page_write_failed"),
                "message": str(result.get("message") or "写入本页横轴失败。"),
            }
        return old_base, None

    @staticmethod
    def _write_curve_x(
        writer: Any, page_id: str, curves: List[Dict[str, Any]], x_unit: str
    ) -> Dict[str, Any]:
        try:
            result = writer(str(page_id), [dict(item) for item in curves], str(x_unit or ""))
        except Exception as exc:
            return {"ok": False, "code": "service_error", "message": str(exc)}
        if isinstance(result, Mapping):
            return {
                "ok": bool(result.get("ok")),
                "code": str(result.get("code") or ""),
                "message": str(result.get("message") or ""),
            }
        return {"ok": False, "code": "service_error", "message": "曲线页服务返回了无效结果。"}

    def _apply_source_axis(
        self,
        ctx: SliceCalibrationContext,
        *,
        kind: str,
        new_axis: Any,
        units: Optional[Mapping[str, Optional[str]]],
        metadata: Optional[Mapping[str, Any]],
        message: str,
    ) -> Dict[str, Any]:
        return self.runtime.apply_axes_in_place(
            source_id=ctx.source_id,
            page_id=ctx.page_id,
            kind=kind,
            e=np.asarray(new_axis, dtype=np.float64).reshape(-1),
            units=units,
            metadata=metadata,
            expected_data_generation=ctx.data_generation,
            message=message,
        )

    @staticmethod
    def _curve_synced_x(
        curve: Mapping[str, Any], full_axis: np.ndarray, common_x: np.ndarray
    ) -> Optional[np.ndarray]:
        curve_x = np.asarray(curve.get("x_data"), dtype=np.float64).reshape(-1)
        match_range = curve.get("matched_range")
        if match_range is not None:
            try:
                low, high = int(match_range[0]), int(match_range[1])
            except (TypeError, ValueError, IndexError):
                low, high = -1, -1
            if 0 <= low <= high < full_axis.size and (high - low + 1) == curve_x.size:
                return full_axis[low : high + 1]
        if common_x.size == curve_x.size:
            return common_x
        return None

    def _commit_curve_axis(
        self,
        ctx: SliceCalibrationContext,
        *,
        kind: str,
        new_axis: Any,
        units: Optional[Mapping[str, Optional[str]]],
        metadata: Optional[Mapping[str, Any]],
        message: str,
    ) -> Dict[str, Any]:
        page = ctx.curve_page if isinstance(ctx.curve_page, Mapping) else {}
        axis_array = np.asarray(new_axis, dtype=np.float64).reshape(-1)
        if bool(page.get("single_curve")):
            return self._commit_single_curve_axis(
                ctx,
                page,
                kind=kind,
                axis_array=axis_array,
                units=units,
                metadata=metadata,
                message=message,
            )
        return self._commit_collection_curve_axis(
            ctx,
            page,
            kind=kind,
            axis_array=axis_array,
            units=units,
            metadata=metadata,
            message=message,
        )

    def _commit_single_curve_axis(
        self,
        ctx: SliceCalibrationContext,
        page: Mapping[str, Any],
        *,
        kind: str,
        axis_array: np.ndarray,
        units: Optional[Mapping[str, Optional[str]]],
        metadata: Optional[Mapping[str, Any]],
        message: str,
    ) -> Dict[str, Any]:
        source_id = str(ctx.source_id or "")
        matched = bool(page.get("base_matches_source")) and bool(source_id)
        recomputable = bool(page.get("recomputable"))
        unit_text = str((units or {}).get("E") or ctx.h_unit or "")
        if recomputable and source_id:
            return self._apply_source_axis(
                ctx, kind=kind, new_axis=axis_array, units=units, metadata=metadata, message=message
            )
        if matched:
            match_range = page.get("base_match_range") or (0, axis_array.size - 1)
            low, high = int(match_range[0]), int(match_range[1])
            page_x = axis_array[max(low, 0) : min(high + 1, axis_array.size)]
            old_base, failed = self._write_single_curve_x(ctx, page_x, unit_text)
            if failed is not None:
                return failed
            outcome = self._apply_source_axis(
                ctx, kind=kind, new_axis=axis_array, units=units, metadata=metadata, message=message
            )
            if not outcome.get("ok"):
                rollback_ok = True
                if old_base is not None:
                    try:
                        rollback = self._update_page_params(
                            ctx.page_id, {"base_curve": old_base}, recompute=True
                        )
                        rollback_ok = bool(rollback.get("ok"))
                    except Exception:
                        rollback_ok = False
                if not rollback_ok:
                    self.runtime._notify("warning", CURVE_PAGE_ROLLBACK_FAILED_NOTICE)
                return outcome
            return outcome
        _old_base, failed = self._write_single_curve_x(ctx, axis_array, unit_text)
        if failed is not None:
            return failed
        self.runtime._notify("warning", CURVE_PAGE_ONLY_NOTICE)
        return {"ok": True, "code": "ok", "message": CURVE_PAGE_ONLY_NOTICE, "page_only": True}

    def _commit_collection_curve_axis(
        self,
        ctx: SliceCalibrationContext,
        page: Mapping[str, Any],
        *,
        kind: str,
        axis_array: np.ndarray,
        units: Optional[Mapping[str, Optional[str]]],
        metadata: Optional[Mapping[str, Any]],
        message: str,
    ) -> Dict[str, Any]:
        service = self._optional_service(CURVE_PAGE_SERVICE_ID)
        writer = getattr(service, "write_curve_x", None) if service is not None else None
        if not callable(writer):
            return {"ok": False, "code": "service_unavailable", "message": "曲线页服务不可用，无法写回横轴。"}
        curves = [curve for curve in list(page.get("curves") or ()) if isinstance(curve, Mapping)]
        base = next((curve for curve in curves if curve.get("is_base")), curves[0] if curves else None)
        if base is None:
            return {"ok": False, "code": "page_curve_missing", "message": "页面缺少可写入的曲线数据。"}
        policy = str(page.get("x_match_policy") or "shared")
        unit_text = str((units or {}).get("E") or ctx.h_unit or "")
        original_unit = (
            str(page["page_x_unit"])
            if page.get("page_x_unit") is not None
            else str(page.get("x_unit") or ctx.h_unit or "")
        )
        source_id = str(ctx.source_id or "")
        matched = bool(page.get("base_matches_source")) and bool(source_id)
        recomputable = bool(page.get("recomputable"))
        if matched and recomputable:
            return self._apply_source_axis(
                ctx, kind=kind, new_axis=axis_array, units=units, metadata=metadata, message=message
            )
        if matched:
            match_range = page.get("base_match_range") or (0, axis_array.size - 1)
            low, high = int(match_range[0]), int(match_range[1])
            common_x = axis_array[max(low, 0) : min(high + 1, axis_array.size)]
            targets = [base] if policy == "per_curve" else curves
            write_curves = []
            old_curves = []
            for curve in targets:
                target_x = self._curve_synced_x(curve, axis_array, common_x)
                if target_x is None:
                    continue
                curve_id = str(curve.get("curve_id") or "")
                write_curves.append({"curve_id": curve_id, "x_data": [float(v) for v in target_x]})
                old_values = np.asarray(curve.get("x_data"), dtype=np.float64).reshape(-1)
                old_curves.append({"curve_id": curve_id, "x_data": [float(v) for v in old_values]})
            if not write_curves:
                return {"ok": False, "code": "page_curve_missing", "message": "页面缺少可写入的曲线数据。"}
            result = self._write_curve_x(writer, ctx.page_id, write_curves, unit_text)
            if not result.get("ok"):
                return {
                    "ok": False,
                    "code": str(result.get("code") or "page_write_failed"),
                    "message": str(result.get("message") or "写入本页横轴失败。"),
                }
            outcome = self._apply_source_axis(
                ctx, kind=kind, new_axis=axis_array, units=units, metadata=metadata, message=message
            )
            if not outcome.get("ok"):
                rollback_ok = True
                try:
                    rollback = self._write_curve_x(
                        writer, ctx.page_id, old_curves, original_unit
                    )
                    rollback_ok = bool(rollback.get("ok"))
                except Exception:
                    rollback_ok = False
                if not rollback_ok:
                    self.runtime._notify("warning", CURVE_PAGE_ROLLBACK_FAILED_NOTICE)
                return outcome
            return outcome
        targets = [base] if policy == "per_curve" else curves
        write_curves = []
        for curve in targets:
            curve_x = np.asarray(curve.get("x_data"), dtype=np.float64).reshape(-1)
            if curve is base or curve_x.size == axis_array.size:
                target_x = axis_array
            else:
                continue
            write_curves.append(
                {
                    "curve_id": str(curve.get("curve_id") or ""),
                    "x_data": [float(v) for v in target_x],
                }
            )
        if not write_curves:
            return {"ok": False, "code": "page_curve_missing", "message": "页面缺少可写入的曲线数据。"}
        result = self._write_curve_x(writer, ctx.page_id, write_curves, unit_text)
        if not result.get("ok"):
            return {
                "ok": False,
                "code": str(result.get("code") or "page_write_failed"),
                "message": str(result.get("message") or "写入本页横轴失败。"),
            }
        self.runtime._notify("warning", CURVE_PAGE_ONLY_NOTICE)
        return {"ok": True, "code": "ok", "message": CURVE_PAGE_ONLY_NOTICE, "page_only": True}

    # ------------------------------------------------------------------ overlay rendering
    def _overlay_bounds(self, ctx: SliceCalibrationContext) -> Tuple[float, float, float, float]:
        """竖线覆盖可见纵轴，横向定位仍以基准曲线的采样范围为限。"""
        bounds = ctx.display_bounds()
        if ctx.curve_page is None:
            return bounds
        state = self._optional_service("builtin.canvas.state")
        if state is None:
            return bounds
        try:
            limits = state.viewport_snapshot(ctx.view_id)["limits"]
            left, right = sorted(map(float, limits["xlim"]))
            bottom, top = sorted(map(float, limits["ylim"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            return bounds
        if not all(math.isfinite(v) for v in (left, right, bottom, top)) or bottom == top:
            return bounds
        x_min, x_max = max(left, bounds[0]), min(right, bounds[1])
        if x_min >= x_max:
            x_min, x_max = bounds[:2]
        return x_min, x_max, bottom, top

    def _render_overlay(self) -> None:
        layer = self._layer
        session = self._session
        if layer is None or session is None:
            return
        ctx = session.context
        x_min, x_max, y_min, y_max = self._overlay_bounds(ctx)
        dx_span = max(x_max - x_min, 1e-6)
        dy_span = max(y_max - y_min, 1e-6)
        items: List[Any] = []

        if session.mode == MODE_THREE_POINT and session.three_point is not None:
            draft = session.three_point
            d1 = ctx.source_index_to_display_data(*draft.p1_src)
            d2 = ctx.source_index_to_display_data(*draft.p2_src)
            dz = ctx.source_index_to_display_data(*draft.zero_src)
            items.append(
                Line2D(
                    id=LINE_DASHED_LINK,
                    start=d1,
                    end=d2,
                    style=OverlayStyle(color=_COLOR_REF, line_width=1.8, line_style="dashed", z_order=80),
                )
            )
            for hid, pos in ((HANDLE_P1, d1), (HANDLE_P2, d2)):
                items.append(
                    Handle2D(
                        hit_id=hid,
                        data_xy=pos,
                        hit_radius_px=10.0,
                        style=OverlayStyle(
                            color=_COLOR_REF,
                            outline_color=_COLOR_REF_OUTLINE,
                            fill=True,
                            line_width=1.6,
                            z_order=85,
                        ),
                    )
                )
            inside = (x_min <= dz[0] <= x_max) and (y_min <= dz[1] <= y_max)
            if inside:
                cross_x = 0.03 * dx_span
                cross_y = 0.03 * dy_span
                items.append(
                    Line2D(
                        id="cal:zero_cross_h",
                        start=(dz[0] - cross_x, dz[1]),
                        end=(dz[0] + cross_x, dz[1]),
                        style=OverlayStyle(color=_COLOR_ZERO, line_width=1.8, z_order=84),
                    )
                )
                items.append(
                    Line2D(
                        id="cal:zero_cross_v",
                        start=(dz[0], dz[1] - cross_y),
                        end=(dz[0], dz[1] + cross_y),
                        style=OverlayStyle(color=_COLOR_ZERO, line_width=1.8, z_order=84),
                    )
                )
                items.append(
                    Handle2D(
                        hit_id=HANDLE_ZERO_PT,
                        data_xy=dz,
                        hit_radius_px=10.0,
                        style=OverlayStyle(
                            color=_COLOR_ZERO,
                            outline_color="#111827",
                            fill=True,
                            square_handle=True,
                            z_order=86,
                        ),
                    )
                )
            else:
                items.extend(self._edge_arrow_items(dz[0], dz[1], x_min, x_max, y_min, y_max))
        else:
            axis_key = session.active_axis
            draft = session.current_line_draft()
            h_mid = 0.5 * (ctx.h_range[0] + ctx.h_range[1])
            v_mid = 0.5 * (ctx.v_range[0] + ctx.v_range[1])
            if axis_key == AXIS_VERTICAL:
                for line_id, hid, idx_val, color, dash in (
                    (LINE_REF_1, HANDLE_L1, draft.l1_src, _COLOR_REF, "solid"),
                    (LINE_REF_2, HANDLE_L2, draft.l2_src, _COLOR_REF, "solid"),
                    (LINE_ZERO, HANDLE_ZERO_LINE, draft.zero_src, _COLOR_ZERO, "dashed"),
                ):
                    _, dy = ctx.source_index_to_display_data(h_mid, idx_val)
                    if y_min <= dy <= y_max:
                        items.append(
                            Line2D(
                                id=line_id,
                                start=(x_min, dy),
                                end=(x_max, dy),
                                style=OverlayStyle(color=color, line_width=1.9, line_style=dash, z_order=82),
                            )
                        )
                        items.append(
                            Handle2D(
                                hit_id=hid,
                                data_xy=(0.5 * (x_min + x_max), dy),
                                hit_radius_px=10.0,
                                style=OverlayStyle(
                                    color=color,
                                    outline_color=_COLOR_REF_OUTLINE,
                                    fill=True,
                                    square_handle=(hid == HANDLE_ZERO_LINE),
                                    z_order=86,
                                ),
                            )
                        )
                    elif hid == HANDLE_ZERO_LINE:
                        items.extend(
                            self._edge_arrow_items(0.5 * (x_min + x_max), dy, x_min, x_max, y_min, y_max)
                        )
            else:
                for line_id, hid, idx_val, color, dash in (
                    (LINE_REF_1, HANDLE_L1, draft.l1_src, _COLOR_REF, "solid"),
                    (LINE_REF_2, HANDLE_L2, draft.l2_src, _COLOR_REF, "solid"),
                    (LINE_ZERO, HANDLE_ZERO_LINE, draft.zero_src, _COLOR_ZERO, "dashed"),
                ):
                    dx, _ = ctx.source_index_to_display_data(idx_val, v_mid)
                    if x_min <= dx <= x_max:
                        items.append(
                            Line2D(
                                id=line_id,
                                start=(dx, y_min),
                                end=(dx, y_max),
                                style=OverlayStyle(color=color, line_width=1.9, line_style=dash, z_order=82),
                            )
                        )
                        items.append(
                            Handle2D(
                                hit_id=hid,
                                data_xy=(dx, 0.5 * (y_min + y_max)),
                                hit_radius_px=10.0,
                                style=OverlayStyle(
                                    color=color,
                                    outline_color=_COLOR_REF_OUTLINE,
                                    fill=True,
                                    square_handle=(hid == HANDLE_ZERO_LINE),
                                    z_order=86,
                                ),
                            )
                        )
                    elif hid == HANDLE_ZERO_LINE:
                        items.extend(
                            self._edge_arrow_items(dx, 0.5 * (y_min + y_max), x_min, x_max, y_min, y_max)
                        )
        try:
            layer.set_items(items)
        except Exception:
            pass

    @staticmethod
    def _edge_arrow_items(
        zx: float,
        zy: float,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
    ) -> List[Any]:
        """Build a draggable triangular arrow pinned to the viewport edge pointing toward zero."""
        dx_span = max(x_max - x_min, 1e-6)
        dy_span = max(y_max - y_min, 1e-6)
        ax = min(max(float(zx), x_min), x_max)
        ay = min(max(float(zy), y_min), y_max)
        vx = float(zx) - ax
        vy = float(zy) - ay
        norm = math.hypot(vx, vy)
        if norm <= 1e-12:
            vx, vy = 0.0, 1.0
        else:
            vx, vy = vx / norm, vy / norm
        # Direction in normalized box coordinates so arrow stays visually balanced.
        nx = vx / dx_span
        ny = vy / dy_span
        nlen = max(math.hypot(nx, ny), 1e-12)
        ux, uy = nx / nlen, ny / nlen
        px, py = -uy, ux
        size = 0.038
        tip = (ax + ux * size * dx_span * 0.25, ay + uy * size * dy_span * 0.25)
        b1 = (ax - ux * size * dx_span + px * size * 0.65 * dx_span, ay - uy * size * dy_span + py * size * 0.65 * dy_span)
        b2 = (ax - ux * size * dx_span - px * size * 0.65 * dx_span, ay - uy * size * dy_span - py * size * 0.65 * dy_span)
        handle_pos = (
            min(max(ax - ux * size * 0.45 * dx_span, x_min), x_max),
            min(max(ay - uy * size * 0.45 * dy_span, y_min), y_max),
        )
        return [
            Polygon2D(
                id=POLY_ZERO_ARROW,
                points=(tip, b1, b2),
                style=OverlayStyle(color=_COLOR_ZERO, fill=True, line_width=1.0, z_order=87),
            ),
            Handle2D(
                hit_id=HANDLE_ZERO_ARROW,
                data_xy=handle_pos,
                hit_radius_px=12.0,
                style=OverlayStyle(
                    color=_COLOR_ZERO,
                    outline_color="#111827",
                    fill=False,
                    alpha=0.0,
                    z_order=88,
                ),
            ),
        ]


def create_slice_calibration_button(parent: Optional[QWidget], ctx: Any) -> QWidget:
    """Floating-toolbar icon-only button factory for slice calibration."""
    from PyQt5.QtCore import QSize, Qt

    from bandscope.ui.ui_controls import ActionButton
    from bandscope.ui.vector_icons import set_button_vector_icon

    from .registry import runtime_for_context

    parent_widget = parent if isinstance(parent, QWidget) else None
    btn = ActionButton(parent_widget)
    btn.setObjectName("slice_calibration_toolbar_button")
    btn.setAccessibleName("切片定标")
    btn.setToolTip("切片定标")
    btn.setProperty("compactIconButton", True)
    btn.setProperty("workspaceChecked", True)
    btn.setText("")
    btn.setCheckable(True)
    btn.setFocusPolicy(Qt.StrongFocus)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setFixedSize(28, 26)
    set_button_vector_icon(btn, "slanted_ruler", 16, color_role="TEXT_2")
    btn.setIconSize(QSize(16, 16))
    theme.style_push_button(btn, "quiet")
    runtime = runtime_for_context(ctx)
    if runtime is not None and getattr(runtime, "slice_controller", None) is not None:
        controller = runtime.slice_controller
        controller.register_button(btn)
        btn.toggled.connect(lambda checked, c=controller: c.on_toolbar_toggled(bool(checked)))
    return btn


__all__ = [
    "HANDLE_L1",
    "HANDLE_L2",
    "HANDLE_P1",
    "HANDLE_P2",
    "HANDLE_ZERO_ARROW",
    "HANDLE_ZERO_LINE",
    "HANDLE_ZERO_PT",
    "LAYER_SLICE_CALIBRATION",
    "SLOT_SLICE_CALIBRATION",
    "TOOL_SLICE_CALIBRATION",
    "SliceCalibrationController",
    "SliceCalibrationSession",
    "SliceCalibrationTool",
    "SliceCalibrationToolProvider",
    "create_slice_calibration_button",
]
