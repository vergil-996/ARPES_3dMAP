# -*- coding: utf-8 -*-
"""「EDC 瀑布图」2.0 插件入口。

* 贡献 ``canvas.context_menu``（``anchor:ctx.analysis_submenu``，``order=20.0``）；
* 注册自定义派生页型 ``edc_waterfall:waterfall``（参数更新、配方序列化与导出）；
* 贡献插件设置页（分类 ``anchor:settings.plugins``）；
* 只调用冻结契约声明的服务方法，不改动原始强度数组。
"""
from __future__ import annotations

import copy
import weakref
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np
from PyQt5.QtWidgets import QAction, QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import BandScopeError, ContractError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SettingsPageSpec, SlotContribution, VisibilityPredicate
from bandscope.ui.plugin_text import PluginText

from . import edc
from .edc import (
    AxisView,
    Input2D,
    MODE_AUTO,
    Source2D,
    compute_waterfall,
    result_to_page_params,
)
from .settings_page import SETTINGS_PAGE_ID, EdcSettingsPage
from .waterfall_page import (
    PAGE_KIND,
    WaterfallPageProvider,
)

PLUGIN_ID = "edc_waterfall"
PLUGIN_VERSION = "2.0.4"
ACTION_CREATE = "create"
ACTION_LABEL = "EDC瀑布图"
ACTION_ORDER = 20.0
SLOT_CREATE_ACTION = "edc_waterfall:create_action"
COMMAND_CREATE = "edc_waterfall:create"
DEFAULT_SETTINGS = {"k_step_mode": MODE_AUTO, "k_step": 0.01}
#: 允许生成 EDC 瀑布图的来源页型（X / Y 轴积分结果页，含矩形裁剪积分页）。
WATERFALL_SOURCE_PAGE_KINDS = (
    "builtin:axis_integral",
    "builtin:axis_integral_crop",
    "axis_integral",
    "axis_integral_crop",
)

_RUNTIMES: Dict[str, "EdcWaterfallRuntime"] = {}


def _params_axis_index(params: Any) -> Optional[int]:
    """解析轴积分页的 axis_index；缺失、非法或超出 (0,1) 返回 None。"""
    if not isinstance(params, Mapping):
        return None
    raw = params.get("axis_index")
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip().upper()
        if text in ("X", "Y"):
            return ("X", "Y").index(text)
        try:
            raw = int(text)
        except ValueError:
            return None
    try:
        index = int(raw)
    except (TypeError, ValueError):
        return None
    return index if index in (0, 1) else None


def _regions_have_erase(regions: Any) -> bool:
    for region in regions or ():
        if isinstance(region, Mapping):
            if str(region.get("operation") or "crop").strip().lower() == "erase":
                return True
        elif str(getattr(region, "operation", "crop") or "crop").strip().lower() == "erase":
            return True
    return False


def _source_params_have_erase(params: Any) -> bool:
    if not isinstance(params, Mapping):
        return False
    if _regions_have_erase(params.get("crop_regions")):
        return True
    source_3d = params.get("source_3d")
    if isinstance(source_3d, Mapping) and _regions_have_erase(source_3d.get("crop_regions")):
        return True
    return False


def waterfall_source_page_allowed(page_kind: Any, params: Any) -> bool:
    """仅合法的 X / Y 积分页（含裁剪积分页）、显式 axis_index 且无擦除区域可生成瀑布图。"""
    kind = str(page_kind or "")
    if kind not in WATERFALL_SOURCE_PAGE_KINDS:
        return False
    if _params_axis_index(params) not in (0, 1):
        return False
    if _source_params_have_erase(params):
        return False
    return True


def _validate_source_page(page: Any) -> None:
    kind = str(getattr(page, "page_kind", "") or "")
    if kind not in WATERFALL_SOURCE_PAGE_KINDS:
        raise ValueError("EDC 瀑布图需要 X / Y 积分结果页（builtin:axis_integral / builtin:axis_integral_crop）。")
    params = _page_params(page)
    if _source_params_have_erase(params):
        raise ValueError("当前积分结果页包含擦除区域，不能生成 EDC 瀑布图。")
    if _params_axis_index(params) is None:
        raise ValueError("EDC 瀑布图需要 X / Y 积分结果页（缺少有效的 axis_index）。")


def edc_waterfall_menu_visible(context: Any) -> bool:
    """右键菜单可见性：与输入校验共用同一判定（G6-073/076）。"""
    return waterfall_source_page_allowed(
        getattr(context, "page_kind", ""),
        getattr(context, "page_params", {}) or {},
    )


def _runtime_for(ctx: Any) -> Optional["EdcWaterfallRuntime"]:
    token = str(getattr(ctx, "instance_token", "") or "")
    runtime = _RUNTIMES.get(token)
    if runtime is not None:
        return runtime
    plugin_id = str(getattr(ctx, "plugin_id", "") or "")
    for candidate in _RUNTIMES.values():
        if candidate.plugin_id == plugin_id:
            return candidate
    return None


def edc_waterfall_action_factory(ctx: PluginContext):
    """模块级动作工厂：``canvas.context_menu · after(anchor:ctx.analysis_submenu)``。"""
    runtime = _runtime_for(ctx)
    action = QAction()
    action.setProperty("i18nScope", PLUGIN_ID)
    action.setObjectName(SLOT_CREATE_ACTION)
    text = runtime.text if runtime is not None else PluginText()
    text.bind(action, ACTION_LABEL, tooltip="从当前 X/Y 积分二维结果页生成 EDC 瀑布图")
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.create_waterfall() if rt is not None else None)
    return action


def create_edc_waterfall_settings_page(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    parent_widget = parent if isinstance(parent, QWidget) else None
    runtime = _runtime_for(ctx)
    page = EdcSettingsPage(parent_widget, runtime)
    state = runtime.settings if runtime is not None else DEFAULT_SETTINGS
    try:
        page.panel.restore(state)
    except Exception:
        pass
    return page


def _axis_view(spec: Any, key: str, fallback_label: str) -> AxisView:
    values = np.asarray(getattr(spec, "values", ()), dtype=np.float64).reshape(-1)
    unit = str(getattr(spec, "unit", "") or "")
    label = str(getattr(spec, "label", "") or fallback_label)
    return AxisView(
        key=str(getattr(spec, "role", "") or key),
        label=label,
        values=values,
        unit=unit,
        source="file" if unit else "index",
    )


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _normalize_crop_rect(raw: Any) -> Optional[Tuple[int, int, int, int]]:
    if isinstance(raw, Mapping):
        keys = ("x_low", "x_up", "y_low", "y_up")
        if all(key in raw for key in keys):
            raw = [raw[key] for key in keys]
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return tuple(int(v) for v in raw)
        except (TypeError, ValueError):
            return None
    return None


def _axis_spec_by_role(snapshot: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for axis in tuple(getattr(snapshot, "axes", ()) or ()):
        role = str(getattr(axis, "role", "") or "").upper()
        if role in ("X", "Y", "E"):
            result[role] = axis
    return result


def build_waterfall_input(
    snapshot: Any,
    page: Any,
    data: Any,
    settings: Mapping[str, Any],
) -> Input2D:
    """从当前二维结果快照构造 ``Input2D``（原始坐标排列，[k, E]）。

    优先识别 ``role == "E"`` 的坐标轴；X/Y 积分页的二维结果按约定是
    ``axes=(k, E)``、数组形状 ``(nE, nk)``，因此这里转置为 ``[k, E]``。
    """
    if snapshot is None:
        raise ValueError("当前没有可读取的二维结果快照。")
    if getattr(snapshot, "kind", None) is not DataKind.MAP_2D:
        raise ValueError("EDC 瀑布图需要二维结果页（MAP_2D 快照）。")
    _validate_source_page(page)
    array = np.asarray(getattr(snapshot, "array", ()), dtype=np.float64)
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if array.ndim != 2 or len(axes) < 2:
        raise ValueError("当前二维结果缺少完整的坐标轴信息。")
    x_spec, y_spec = axes[0], axes[1]
    energy_index: Optional[int] = None
    for index, spec in enumerate((x_spec, y_spec)):
        if str(getattr(spec, "role", "") or "").upper() == "E":
            energy_index = index
            break
    if energy_index is None:
        for index, spec in enumerate((x_spec, y_spec)):
            label = str(getattr(spec, "label", "") or "").strip().lower()
            if label in ("e", "energy") or label.startswith("energy"):
                energy_index = index
                break
    if energy_index is None:
        energy_index = 1
    k_index = 1 - energy_index
    k_spec = axes[k_index]
    e_spec = axes[energy_index]
    if energy_index == 1:
        data_ke = np.ascontiguousarray(array.T)
    else:
        data_ke = np.ascontiguousarray(array)
    k_values = np.asarray(getattr(k_spec, "values", ()), dtype=np.float64).reshape(-1)
    e_values = np.asarray(getattr(e_spec, "values", ()), dtype=np.float64).reshape(-1)
    if data_ke.shape != (k_values.size, e_values.size):
        raise ValueError(
            f"二维结果数组形状 {array.shape} 与动量/能量轴长度（k={k_values.size}, E={e_values.size}）不一致。"
        )
    metadata = dict(getattr(snapshot, "metadata", {}) or {})
    params = _page_params(page)
    axis_index_raw = metadata.get("axis_index")
    if axis_index_raw is None:
        axis_index_raw = params.get("axis_index")
    axis_index = _params_axis_index({"axis_index": axis_index_raw})
    if axis_index is None:
        raise ValueError("EDC 瀑布图需要 X / Y 积分结果页（缺少有效的 axis_index）。")
    integrated_role = "X" if axis_index == 0 else "Y"
    low_raw = metadata.get("low", params.get("low"))
    up_raw = metadata.get("up", params.get("up"))
    mid_raw = metadata.get("mid", params.get("mid"))
    try:
        low = int(low_raw) if low_raw is not None else 0
        up = int(up_raw) if up_raw is not None else max(low, 0)
        mid = int(mid_raw) if mid_raw is not None else (low + up) // 2
    except (TypeError, ValueError):
        low, up, mid = 0, 0, 0
    source_snapshot = None
    source_3d = params.get("source_3d")
    source_page_id = params.get("source_page_id") or (
        source_3d.get("source_page_id") if isinstance(source_3d, Mapping) else None
    )
    if data is not None and source_page_id:
        try:
            source_snapshot = data.capture_view_data(page_id=str(source_page_id), scope="displayed_current")
        except Exception:
            source_snapshot = None
    source_axes = _axis_spec_by_role(source_snapshot) if source_snapshot is not None else {}
    integrated_spec = source_axes.get(integrated_role)
    k_role = str(getattr(k_spec, "role", "") or "").upper()
    e_role = str(getattr(e_spec, "role", "") or "E").upper()
    if integrated_spec is not None:
        integrated_values = np.asarray(getattr(integrated_spec, "values", ()), dtype=np.float64).reshape(-1)
        integrated_label = str(getattr(integrated_spec, "label", "") or integrated_role)
        integrated_unit = str(getattr(integrated_spec, "unit", "") or "")
    else:
        size = max(low, up, mid) + 1
        integrated_values = np.arange(max(size, 1), dtype=np.float64)
        integrated_label = integrated_role
        integrated_unit = ""
    k_full_spec = source_axes.get(k_role) if k_role in ("X", "Y", "E") else None
    e_full_spec = source_axes.get(e_role) if e_role in ("X", "Y", "E") else None
    k_full_values = (
        np.asarray(getattr(k_full_spec, "values", ()), dtype=np.float64).reshape(-1)
        if k_full_spec is not None
        else k_values
    )
    e_full_values = (
        np.asarray(getattr(e_full_spec, "values", ()), dtype=np.float64).reshape(-1)
        if e_full_spec is not None
        else e_values
    )
    crop_rect = _normalize_crop_rect(params.get("crop_rect"))
    source_title = str(getattr(page, "title", "") or metadata.get("title") or "二维结果")
    aggregation = str(metadata.get("aggregation") or "single_volume")
    source_mode = "time_integral" if aggregation == "time_interval_sum" else "frame"
    time_range = metadata.get("time_range")
    time_low = time_up = 0
    if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
        try:
            time_low, time_up = int(time_range[0]), int(time_range[1])
        except (TypeError, ValueError):
            time_low = time_up = 0
    try:
        frame_index = int(metadata.get("frame_index") or 0)
    except (TypeError, ValueError):
        frame_index = 0
    source = Source2D(
        plugin_id=PLUGIN_ID,
        action_id=ACTION_CREATE,
        source_page_id=str(getattr(page, "page_id", "") or metadata.get("source_page_id") or ""),
        source_page_kind=str(getattr(page, "page_kind", "") or ""),
        axis_index=axis_index,
        integral_low=low,
        integral_up=up,
        integral_mid=mid,
        source_mode=source_mode,
        frame_index=frame_index,
        time_low=time_low,
        time_up=time_up,
        time_interval=(
            tuple(float(v) for v in snapshot.time_interval)
            if getattr(snapshot, "time_interval", None) is not None
            else None
        ),
        scope_id="full",
        crop_rect=crop_rect,
        source_title=source_title,
        data_generation=int(getattr(snapshot, "data_generation", 0) or 0),
    )
    k_axis = _axis_view(k_spec, k_role or "Y", "k")
    e_axis = _axis_view(e_spec, e_role, "E")
    k_axis_full = AxisView(
        key=k_axis.key,
        label=k_axis.label,
        values=k_full_values,
        unit=k_axis.unit,
        source=k_axis.source,
    )
    e_axis_full = AxisView(
        key=e_axis.key,
        label=e_axis.label,
        values=e_full_values,
        unit=e_axis.unit,
        source=e_axis.source,
    )
    integrated_axis = AxisView(
        key=integrated_role,
        label=integrated_label,
        values=integrated_values,
        unit=integrated_unit,
        source="file" if integrated_unit else "index",
    )
    return Input2D(
        plugin_id=PLUGIN_ID,
        source=source,
        params=dict(settings or {}),
        data=data_ke,
        k_axis=k_axis,
        e_axis=e_axis,
        k_axis_full=k_axis_full,
        e_axis_full=e_axis_full,
        integrated_axis=integrated_axis,
        source_title=source_title,
        data_generation=int(getattr(snapshot, "data_generation", 0) or 0),
    )


class EdcWaterfallRuntime:
    """插件设置、派生页创建与资源归属。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        shell: Any = None,
        workspace: Any = None,
        data: Any = None,
        canvas: Any = None,
    ) -> None:
        self.ctx = ctx
        self.text = PluginText(ctx)
        self.plugin_id = str(getattr(ctx, "plugin_id", PLUGIN_ID))
        self.shell = shell
        self.workspace = workspace
        self.data = data
        self.canvas = canvas
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.saved_settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self._settings_pages: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._closed = False
        self._load_settings()

    def _load_settings(self) -> None:
        try:
            stored = self.ctx.settings_store().get("settings")
        except Exception:
            stored = None
        if isinstance(stored, Mapping):
            normalized = self._normalize_settings(stored)
            self.settings = normalized
            self.saved_settings = dict(normalized)

    @staticmethod
    def _normalize_settings(state: Any) -> Dict[str, Any]:
        payload = dict(state or {}) if isinstance(state, Mapping) else {}
        mode = str(payload.get("k_step_mode") or MODE_AUTO)
        if mode not in edc.MODE_CHOICES:
            mode = MODE_AUTO
        try:
            step = float(payload.get("k_step", edc.DEFAULT_STEP))
        except (TypeError, ValueError):
            step = edc.DEFAULT_STEP
        step = min(max(step, float(edc.MIN_STEP)), float(edc.MAX_STEP))
        return {"k_step_mode": mode, "k_step": step}

    def update_settings(self, state: Mapping[str, Any], *, persist: bool = True) -> Dict[str, Any]:
        """更新 k 步长设置；`persist=False` 仅更新当前草稿，不写入「新建默认值」（G6-077）。"""
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        normalized = self._normalize_settings(state)
        self.settings = normalized
        if persist:
            self.saved_settings = dict(normalized)
            try:
                self.ctx.settings_store().set("settings", dict(normalized))
            except Exception:
                pass
        return dict(normalized)

    def revert_settings(self) -> Dict[str, Any]:
        """丢弃未保存的设置草稿，回到上次保存为新建默认值的设置。"""
        return self.update_settings(dict(self.saved_settings), persist=False)

    def register_settings_page(self, page: Any) -> None:
        if not self._closed:
            self._settings_pages.add(page)

    def unregister_settings_page(self, page: Any) -> None:
        self._settings_pages.discard(page)

    def _notify(self, message: str, level: str = "info", **values: Any) -> None:
        shell = self.shell
        if shell is None:
            return
        try:
            shell.show_toast(level, self.text.tr(message, **values))
        except Exception:
            pass

    def _active_page(self):
        if self.workspace is None:
            return None
        try:
            return self.workspace.active_page()
        except Exception:
            return None

    def _active_view_id(self) -> str:
        if self.workspace is None:
            return ""
        try:
            view = self.workspace.active_view()
        except Exception:
            return ""
        return str(getattr(view, "view_id", "") or "")

    def capture_snapshot(self, page: Any):
        view_id = self._active_view_id()
        if self.canvas is not None and view_id:
            try:
                snapshot = self.canvas.capture_view_snapshot(view_id)
            except Exception:
                snapshot = None
            if snapshot is not None and getattr(snapshot, "kind", None) is DataKind.MAP_2D:
                return snapshot
        if self.data is not None:
            page_id = str(getattr(page, "page_id", "") or "")
            if page_id:
                try:
                    return self.data.capture_view_data(page_id=page_id, scope="page_raw")
                except Exception:
                    pass
        return None

    def _valid_source_id(self, page: Any, snapshot: Any) -> Optional[str]:
        candidates = [
            getattr(page, "source_id", None) if page is not None else None,
            getattr(snapshot, "source_id", None),
        ]
        known = set()
        if self.workspace is not None:
            try:
                known = {str(item.source_id) for item in (self.workspace.list_sources() or ())}
            except Exception:
                known = set()
        for candidate in candidates:
            text = str(candidate or "").strip()
            if not text:
                continue
            if not known or text in known:
                return text
        return None

    def _capture_source_snapshot(self, source_page_id: str) -> Any:
        if self.data is None or not source_page_id:
            return None
        for scope in ("displayed_current", "page_raw"):
            try:
                snapshot = self.data.capture_view_data(page_id=str(source_page_id), scope=scope)
            except Exception:
                snapshot = None
            if (
                snapshot is not None
                and getattr(snapshot, "kind", None) is DataKind.MAP_2D
                and np.asarray(getattr(snapshot, "array", ())).ndim == 2
            ):
                return snapshot
        return None

    def apply_settings_to_current_page(self, state: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """按给定设置重算当前打开的 EDC 瀑布图页面并写回页面参数（G6-077）。"""
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        settings = self._normalize_settings(state if isinstance(state, Mapping) else self.settings)
        page = self._active_page()
        if page is None or str(getattr(page, "page_kind", "") or "") != PAGE_KIND:
            message = "当前没有打开的 EDC 瀑布图页面。"
            self._notify(message, "warning")
            return {"ok": False, "code": "no_waterfall_page", "message": message}
        page_id = str(getattr(page, "page_id", "") or "")
        old_params = _page_params(page)
        source_info = old_params.get("source")
        source_page_id = (
            str(source_info.get("source_page_id") or "")
            if isinstance(source_info, Mapping)
            else ""
        )
        if not source_page_id or self.workspace is None:
            message = "瀑布图缺少二维积分来源页，无法按新步长重算。"
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        source_page = None
        getter = getattr(self.workspace, "get_page", None)
        if callable(getter):
            try:
                source_page = getter(source_page_id)
            except Exception:
                source_page = None
        if source_page is None:
            message = "二维积分来源页已不存在，无法按新步长重算；已保留原瀑布图。"
            self._notify(message, "warning")
            return {"ok": False, "code": "source_page_missing", "message": message}
        snapshot = self._capture_source_snapshot(source_page_id)
        if snapshot is None:
            message = "无法读取二维积分来源页快照；已保留原瀑布图。"
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        try:
            input2d = build_waterfall_input(snapshot, source_page, self.data, settings)
            result = compute_waterfall(input2d)
            new_params = result_to_page_params(result, input2d)
        except ValueError as exc:
            message = self.text.tr("无法按新设置重算 EDC 瀑布图：{error}", error=self.text.tr(str(exc)))
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": message}
        except Exception as exc:
            message = self.text.tr("无法按新设置重算 EDC 瀑布图：{error}", error=self.text.tr(str(exc)))
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        try:
            previous_offset = float(old_params.get("offset_step") or 0.0)
            if previous_offset > 0.0:
                new_params["offset_step"] = previous_offset
        except (TypeError, ValueError):
            pass
        try:
            receipt = self.workspace.update_page_params(page_id, new_params, recompute=True)
        except BandScopeError as exc:
            message = self.text.tr("更新 EDC 瀑布图页面失败：{error}", error=self.text.tr(exc.message))
            self._notify(message, "warning")
            return {"ok": False, "code": exc.code.value, "message": message}
        except Exception as exc:
            message = self.text.tr("更新 EDC 瀑布图页面失败：{error}", error=self.text.tr(str(exc)))
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.ACTIVATION_FAILED.value, "message": message}
        if not bool(getattr(receipt, "ok", False)):
            message = str(getattr(receipt, "message", "") or "更新 EDC 瀑布图页面参数失败。")
            self._notify(message, "warning")
            return {"ok": False, "code": str(getattr(receipt, "code", "update_failed") or "update_failed"), "message": message}
        return {
            "ok": True,
            "code": "ok",
            "page_id": page_id,
            "settings": dict(settings),
            "sample_count": int(len(new_params.get("k") or [])),
            "message": "已按新设置重算当前 EDC 瀑布图。",
        }

    def create_waterfall(self) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        page = self._active_page()
        if page is None:
            message = "请先打开一张二维积分结果页，再生成 EDC 瀑布图。"
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": message}
        try:
            _validate_source_page(page)
        except ValueError as exc:
            message = str(exc)
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": message}
        snapshot = self.capture_snapshot(page)
        if snapshot is None:
            message = "当前页面没有可读取的二维结果快照。"
            self._notify(message, "warning")
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        try:
            input2d = build_waterfall_input(snapshot, page, self.data, self.settings)
            result = compute_waterfall(input2d)
            params = result_to_page_params(result, input2d)
        except ValueError as exc:
            self._notify("无法生成 EDC 瀑布图：{error}", "warning", error=self.text.tr(str(exc)))
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)}
        except Exception as exc:
            self._notify("无法生成 EDC 瀑布图：{error}", "warning", error=self.text.tr(str(exc)))
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": str(exc)}
        if self.workspace is None:
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": "工作区服务不可用。"}
        source_id = self._valid_source_id(page, snapshot)
        source_page_id = str(getattr(page, "page_id", "") or "")
        try:
            receipt = self.workspace.create_page(
                PAGE_KIND,
                source_id=source_id,
                parent_page_id=source_page_id or None,
                params=params,
                title=result.title,
                open_view=True,
                activate=True,
            )
        except BandScopeError as exc:
            self._notify("无法登记 EDC 瀑布图页面：{error}", "warning", error=self.text.tr(exc.message))
            return {"ok": False, "code": exc.code.value, "message": exc.message}
        except Exception as exc:
            self._notify("无法登记 EDC 瀑布图页面：{error}", "warning", error=self.text.tr(str(exc)))
            return {"ok": False, "code": ErrorCode.ACTIVATION_FAILED.value, "message": str(exc)}
        if receipt is None:
            return {"ok": False, "code": ErrorCode.ACTIVATION_FAILED.value, "message": "建页没有返回回执。"}
        ok = bool(getattr(receipt, "ok", False)) or bool(getattr(receipt, "page_registered", False))
        page_id = getattr(receipt, "page_id", None)
        if ok and page_id:
            return {
                "ok": True,
                "code": str(getattr(receipt, "code", "ok") or "ok"),
                "page_id": str(page_id),
                "view_id": getattr(receipt, "view_id", None),
                "view_opened": bool(getattr(receipt, "view_opened", False)),
                "title": result.title,
            }
        code = str(getattr(receipt, "code", "") or ErrorCode.ACTIVATION_FAILED.value)
        message = str(getattr(receipt, "message", "") or "登记 EDC 瀑布图页面失败。")
        self._notify(message, "warning")
        return {"ok": False, "code": code, "message": message, "page_id": page_id}

    def snapshot_state(self) -> Dict[str, Any]:
        return {"schema_version": 1, "settings": dict(self.settings)}

    def restore_snapshot(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        raw = state.get("settings") if isinstance(state.get("settings"), Mapping) else state
        self.settings = self._normalize_settings(raw)
        for page in list(self._settings_pages):
            try:
                sync = getattr(page, "sync_from_runtime", None)
                if callable(sync):
                    sync(self.settings)
                else:
                    page.panel.restore(self.settings)
            except Exception:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.text.close()
        self._settings_pages.clear()


def make_agent_tools() -> tuple:
    return (
        AgentToolContribution(
            tool_id="edc_waterfall:create",
            title="生成 EDC 瀑布图",
            description_plain="从当前 X/Y 积分二维结果页创建 EDC 瀑布图派生页，冻结来源并按 k 步长最近邻抽样、逐曲线归一化。",
            command_id=COMMAND_CREATE,
            parameters_schema={"type": "object", "properties": {}, "required": []},
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把当前积分结果页生成 EDC 瀑布图",),
        ),
    )


class EdcWaterfallPlugin(BandScopePlugin):
    """EDC 瀑布图 2.0 插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[EdcWaterfallRuntime] = None
        self._provider: Optional[WaterfallPageProvider] = None
        self._commands: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[EdcWaterfallRuntime]:
        return self._runtime

    @property
    def provider(self) -> Optional[WaterfallPageProvider]:
        return self._provider

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        runtime = EdcWaterfallRuntime(
            ctx,
            shell=ctx.get_service(CORE_SHELL, required=False),
            workspace=ctx.get_service(CORE_WORKSPACE, required=False),
            data=ctx.get_service(CORE_DATA, required=False),
            canvas=ctx.get_service(CORE_CANVAS, required=False),
        )
        self._runtime = runtime
        _RUNTIMES[ctx.instance_token] = runtime
        provider = WaterfallPageProvider()
        self._provider = provider
        ctx.contribute(EXT_PAGE_TYPES, provider)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_CREATE_ACTION,
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
                order=ACTION_ORDER,
                when=VisibilityPredicate(
                    has_source=True,
                    page_kinds=WATERFALL_SOURCE_PAGE_KINDS,
                    predicate=edc_waterfall_menu_visible,
                ),
                action_factory=edc_waterfall_action_factory,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id=SETTINGS_PAGE_ID,
                title="EDC 瀑布图",
                category="anchor:settings.plugins",
                factory=create_edc_waterfall_settings_page,
                order=30.0,
            ),
        )
        for tool in make_agent_tools():
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
        self._ensure_commands()

    def _on_kernel_event(self, _payload: Any = None) -> None:
        self._ensure_commands()

    def _ensure_commands(self) -> None:
        ctx = self._ctx
        runtime = self._runtime
        if ctx is None or runtime is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()

        def _create(**_kwargs):
            return runtime.create_waterfall()

        try:
            disposable = shell.register_command(COMMAND_CREATE, "生成 EDC 瀑布图", _create)
        except Exception:
            disposable = None
        if disposable is not None:
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._commands[COMMAND_CREATE] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            _RUNTIMES.pop(ctx.instance_token, None)
        self._provider = None
        if runtime is not None:
            runtime.close()

    def export_state(self) -> Optional[Dict[str, Any]]:
        runtime = self._runtime
        if runtime is None:
            return {"schema_version": 1, "settings": dict(DEFAULT_SETTINGS)}
        return runtime.snapshot_state()

    def restore_state(self, state: Mapping[str, Any]) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.restore_snapshot(state)


__all__ = [
    "ACTION_CREATE",
    "ACTION_LABEL",
    "COMMAND_CREATE",
    "EdcWaterfallPlugin",
    "EdcWaterfallRuntime",
    "PAGE_KIND",
    "SLOT_CREATE_ACTION",
    "WATERFALL_SOURCE_PAGE_KINDS",
    "WaterfallPageProvider",
    "build_waterfall_input",
    "create_edc_waterfall_settings_page",
    "edc_waterfall_action_factory",
    "edc_waterfall_menu_visible",
    "make_agent_tools",
    "waterfall_source_page_allowed",
];
