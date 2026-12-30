# -*- coding: utf-8 -*-
"""builtin.calibration 运行时：原位定标事务、显式派生源、对话框生命周期与定标体导出。"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np

from bandscope.contracts.data import (
    DataKind,
    DataScope,
    DataSnapshot,
    NumericVolumeResult,
    Volume3D,
    Volume4D,
)
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import CORE_SHELL

from . import snapshot as snapshot_lib
from .delegation import CalibrationDelegation
from .solvers import CalibrationSolverCatalog

COMMAND_APPLY_CALIBRATION = "builtin.data.apply_calibration"
_ROLES = ("X", "Y", "E")


def _ok(message: str = "ok", **extra: Any) -> Dict[str, Any]:
    payload = {"ok": True, "code": "ok", "message": str(message)}
    payload.update(extra)
    return payload


def _fail(code: Any, message: str, **extra: Any) -> Dict[str, Any]:
    value = code.value if isinstance(code, ErrorCode) else str(code)
    payload = {"ok": False, "code": value, "message": str(message)}
    payload.update(extra)
    return payload


def _float_point(value: Any, name: str) -> List[float]:
    try:
        arr = [float(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是数值序列。") from exc
    if len(arr) != 2:
        raise ValueError(f"{name} 必须包含两个坐标。")
    return arr


def _parse_axis_view(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, np.integer)):
        number = int(value)
        return number if 0 <= number <= 2 else None
    if isinstance(value, str):
        name = value.strip().upper()
        if name in _ROLES:
            return _ROLES.index(name)
    return None


class CalibrationRuntime:
    """插件级运行时：只经冻结契约方法与公开命令访问工作区/数据/画布/外壳。"""

    def __init__(
        self,
        ctx: Any,
        *,
        workspace: Any = None,
        data: Any = None,
        canvas: Any = None,
        shell: Any = None,
    ) -> None:
        self._ctx = ctx
        self._workspace = workspace
        self._data = data
        self._canvas = canvas
        self._shell = shell
        self._logger = getattr(ctx, "logger", None)
        self._closed = False
        self._dialogs: List[Any] = []
        self._active_dialogs: Dict[str, Any] = {}
        self.last_snapshot: Optional[DataSnapshot] = None
        self.events: list = []
        self.notices: list = []
        self.last_error: Optional[str] = None
        from .slice_tool import SliceCalibrationController

        self.slice_controller = SliceCalibrationController(self)
        self.solver_catalog = CalibrationSolverCatalog(ctx)
        self.delegation = CalibrationDelegation(self)
        self.solver_menu_page = None

    # ------------------------------------------------------------------ 基础
    def deactivate(self) -> None:
        self._closed = True
        self.delegation.close()
        controller = getattr(self, "slice_controller", None)
        if controller is not None:
            try:
                controller.dispose()
            except Exception:
                pass
        for dialog in list(self._dialogs):
            try:
                dialog.close()
                dialog.deleteLater()
            except Exception:
                pass
        self._dialogs.clear()
        self._active_dialogs.clear()
        self.last_snapshot = None
        self._ctx = None
        self._workspace = None
        self._data = None
        self._canvas = None
        self._shell = None

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        self.events.append((str(topic), dict(payload)))
        ctx = self._ctx
        if ctx is None:
            return
        try:
            ctx.publish(topic, dict(payload))
        except Exception:
            pass

    def _notify(self, level: str, message: str) -> None:
        text = str(message or "").strip()
        if not text:
            return
        entry = (str(level or "info"), text)
        self.notices.append(entry)
        if entry[0] in ("error", "warning"):
            self.last_error = text
        shell = self._shell
        if shell is None:
            return
        try:
            shell.show_toast(entry[0], entry[1])
        except Exception:
            pass

    # ------------------------------------------------------------------ 上下文
    @staticmethod
    def _page_params(page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
            if isinstance(params, Mapping):
                return dict(params)
        return {}

    def _context_page(self, source_id: Optional[str] = None) -> Any:
        workspace = self._workspace
        if workspace is None:
            return None
        try:
            active = workspace.active_page()
        except Exception:
            active = None
        sid = str(source_id).strip() if source_id else ""
        if not sid:
            try:
                active_source = workspace.active_source_id()
            except Exception:
                active_source = None
            sid = str(active_source or "").strip()
        if active is not None:
            active_source_id = str(getattr(active, "source_id", "") or "")
            if not sid or active_source_id == sid:
                return active
        if not sid:
            return active
        try:
            pages = list(workspace.list_pages(sid) or ())
        except Exception:
            pages = []
        if not pages:
            return None
        for page in pages:
            if str(getattr(page, "page_kind", "") or "") == "builtin:home":
                return page
        return pages[0]

    def _calibration_context(
        self, source_id: Optional[str], snapshot: DataSnapshot
    ) -> Dict[str, Any]:
        """从当前页参数取能量切片 / 扫描帧（G2-020，与 1.x 一致）。"""
        page = self._context_page(source_id)
        params = self._page_params(page) if page is not None else {}
        shape = tuple(int(size) for size in np.asarray(getattr(snapshot, "array", ())).shape)
        if len(shape) == 3:
            nx, ny, ne, nt = shape[0], shape[1], shape[2], 1
        elif len(shape) >= 4:
            nx, ny, ne, nt = shape[0], shape[1], shape[2], shape[3]
        else:
            nx = ny = ne = nt = 1
        energy_index = 0
        info = params.get("home_slice_info") or params.get("slice_info")
        info = info if isinstance(info, Mapping) else {}
        if _parse_axis_view(info.get("axis")) == 2:
            try:
                energy_index = int(info.get("index", 0) or 0)
            except (TypeError, ValueError):
                energy_index = 0
        elif _parse_axis_view(params.get("slice_axis")) == 2:
            try:
                energy_index = int(params.get("slice_index", 0) or 0)
            except (TypeError, ValueError):
                energy_index = 0
        energy_index = max(0, min(energy_index, max(ne - 1, 0)))
        scan_index = 0
        frame_raw = params.get("frame_index")
        if isinstance(frame_raw, (int, np.integer)) and not isinstance(frame_raw, bool):
            scan_index = int(frame_raw)
        else:
            time_range = params.get("time_range")
            if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
                try:
                    scan_index = int(time_range[0])
                except (TypeError, ValueError):
                    scan_index = 0
        scan_index = max(0, min(scan_index, max(nt - 1, 0)))
        normal_index = 0
        slice_role = _parse_axis_view(info.get("axis"))
        if slice_role is None:
            slice_role = _parse_axis_view(params.get("slice_axis"))
        slice_index = params.get("slice_index")
        if slice_role is not None and isinstance(slice_index, (int, np.integer)) and not isinstance(slice_index, bool):
            if slice_role == 1:
                normal_index = int(slice_index)
            elif slice_role == 0:
                normal_index = int(slice_index)
        return {
            "page": page,
            "page_id": str(getattr(page, "page_id", "") or "") or None,
            "params": params,
            "energy_index": energy_index,
            "scan_index": scan_index,
            "normal_index": max(0, min(normal_index, max(max(nx, ny) - 1, 0))),
            "shape": (nx, ny, ne, nt),
        }

    def _main_window_parent(self, explicit: Any = None) -> Any:
        if explicit is not None:
            return explicit
        try:
            from PyQt5.QtWidgets import QApplication

            app = QApplication.instance()
        except Exception:
            app = None
        if app is None:
            return None
        try:
            widgets = list(app.topLevelWidgets())
        except Exception:
            widgets = []
        for widget in widgets:
            try:
                if str(widget.objectName()) == "BandScopeShellWindow":
                    return widget
            except Exception:
                continue
        try:
            return app.activeWindow()
        except Exception:
            return None

    # ------------------------------------------------------------------ 快照
    def _source_snapshot(
        self,
        *,
        view_id: Optional[str] = None,
        page_id: Optional[str] = None,
        source_id: Optional[str] = None,
    ) -> DataSnapshot:
        """定标专用原始快照：source_raw 且不应用源级变换（G2-019）。"""
        if self._data is None:
            raise ValueError("数据服务不可用。")
        kwargs: Dict[str, Any] = {}
        if view_id:
            kwargs["view_id"] = str(view_id)
        if page_id:
            kwargs["page_id"] = str(page_id)
        if not kwargs and self._workspace is not None:
            page = self._context_page(source_id)
            if page is not None and getattr(page, "page_id", None):
                kwargs["page_id"] = str(page.page_id)
        try:
            snapshot = self._data.capture_view_data(
                scope="source_raw", include_source_transforms=False, **kwargs
            )
        except TypeError:
            snapshot = self._data.capture_view_data(scope="source_raw", **kwargs)
        if not isinstance(snapshot, DataSnapshot):
            raise ValueError("数据服务未返回 DataSnapshot。")
        metadata = dict(snapshot.metadata or {})
        metadata["calibration_uses_raw_intensity"] = True
        metadata["source_transforms_applied"] = []
        return DataSnapshot(
            scope=snapshot.scope,
            kind=snapshot.kind,
            source_id=snapshot.source_id,
            array=snapshot.array,
            axes=snapshot.axes,
            data_generation=snapshot.data_generation,
            page_id=snapshot.page_id,
            view_id=snapshot.view_id,
            scan=snapshot.scan,
            frame_index=snapshot.frame_index,
            time_interval=snapshot.time_interval,
            rotation_deg=snapshot.rotation_deg,
            e_flipped=snapshot.e_flipped,
            z_rotated=snapshot.z_rotated,
            mask=snapshot.mask,
            metadata=metadata,
            block_source=snapshot.block_source,
        )

    def transformed_source(self, page_id: str) -> DataSnapshot:
        """A derived volume can explicitly retain the page's completed source transforms."""
        try:
            snapshot = self._data.capture_view_data(
                page_id=page_id, scope="source_raw", include_source_transforms=True)
        except Exception as exc:
            raise ValueError(f"无法读取页面变换结果：{exc}") from exc
        if snapshot.page_id != page_id or not (snapshot.metadata or {}).get("applied_source_transforms"):
            raise ValueError("该页没有已生效的源级变换，请等待计算完成并核对页面后重试。")
        return snapshot

    def _source_label(self, source_id: Optional[str]) -> str:
        workspace = self._workspace
        if workspace is None or not source_id:
            return "data"
        try:
            for record in workspace.list_sources() or ():
                if str(getattr(record, "source_id", "")) == str(source_id):
                    name = str(getattr(record, "display_name", "") or "").strip()
                    if name:
                        return name
                    path = str(getattr(record, "file_path", "") or "")
                    if path:
                        return os.path.splitext(os.path.basename(path))[0]
        except Exception:
            pass
        return "data"

    @staticmethod
    def _safe_stem(text: str) -> str:
        import re

        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(text or "").strip())
        cleaned = cleaned.strip(" .")[:80]
        return cleaned or "data"

    def _activate_workspace_source(self, source_id: Optional[str]) -> None:
        workspace = self._workspace
        if workspace is None or not source_id:
            return
        try:
            if str(workspace.active_source_id() or "") != str(source_id):
                workspace.switch_source(str(source_id))
        except Exception:
            pass

    def _write_page_calibration_state(
        self,
        meta: Mapping[str, Any],
        calibrated_source_id: Optional[str],
        *,
        page_id: Optional[str] = None,
    ) -> None:
        """把已应用的定标记录写回当前/目标页面参数（经工作区契约 update_page_params）。"""
        workspace = self._workspace
        if workspace is None:
            return
        target_id = str(page_id or "") or ""
        if not target_id:
            try:
                page = workspace.active_page()
            except Exception:
                page = None
            target_id = str(getattr(page, "page_id", "") or "") if page is not None else ""
        if not target_id:
            return
        updater = getattr(workspace, "update_page_params", None)
        if not callable(updater):
            return
        record = {
            "kind": str(meta.get("kind") or ""),
            "origin_source_id": str(meta.get("source_id") or ""),
            "calibrated_source_id": str(calibrated_source_id or ""),
        }
        try:
            updater(target_id, {"calibration_applied": record}, recompute=True)
        except Exception:
            pass

    def _refresh_source_views(self, source_id: Optional[str]) -> None:
        canvas = self._canvas
        workspace = self._workspace
        if canvas is None or workspace is None or not source_id:
            return
        view_ids: List[str] = []
        try:
            for record in workspace.list_views() or ():
                owner = str(getattr(record, "source_id", "") or "")
                if owner == str(source_id):
                    view_id = str(getattr(record, "view_id", "") or "")
                    if view_id:
                        view_ids.append(view_id)
        except Exception:
            view_ids = []
        request = getattr(canvas, "request_refresh", None)
        refresh = getattr(canvas, "refresh_view", None)
        for view_id in view_ids:
            try:
                if callable(request):
                    request(
                        view_id,
                        cause="calibration",
                        quality="exact",
                        source_id=str(source_id),
                    )
                elif callable(refresh):
                    refresh(view_id)
            except Exception:
                continue

    def _ensure_source_home(self, source_id: str, *, has_scan: bool, activate: bool = True) -> Optional[str]:
        """派生源登记后确保存在主页（工作区自动建页未触发时的兜底）。"""
        workspace = self._workspace
        if workspace is None or not source_id:
            return None
        try:
            pages = list(workspace.list_pages(source_id) or ())
        except Exception:
            pages = []
        for page in pages:
            if str(getattr(page, "page_kind", "") or "") == "builtin:home":
                return str(getattr(page, "page_id", "") or "") or None
        title = self._source_label(source_id) or "主页"
        if title == "data":
            title = "主页"
        params = {"frame_index": 0} if has_scan else {}
        try:
            receipt = workspace.create_page(
                "builtin:home",
                source_id=source_id,
                params=params,
                title=title,
                open_view=False,
                activate=activate,
            )
        except Exception:
            return None
        if bool(getattr(receipt, "ok", False)):
            return str(getattr(receipt, "page_id", "") or "") or None
        return None

    def _record_applied(
        self,
        *,
        source_id: str,
        calibrated_source_id: str,
        meta: Mapping[str, Any],
        new_snapshot: Optional[DataSnapshot],
        message: str,
        mode: str,
    ) -> Dict[str, Any]:
        self.last_snapshot = new_snapshot
        payload = _ok(
            message,
            source_id=calibrated_source_id,
            calibration=dict(meta),
            mode=mode,
        )
        if calibrated_source_id:
            payload["calibrated_source_id"] = calibrated_source_id
        self._publish(
            "builtin.calibration.applied",
            {
                "source_id": calibrated_source_id,
                "origin_source_id": source_id,
                "calibrated_source_id": calibrated_source_id,
                "kind": str(meta.get("kind") or ""),
                "mode": mode,
            },
        )
        return payload

    def _apply_in_place(
        self,
        result: NumericVolumeResult,
        meta: Mapping[str, Any],
        snapshot: Any,
        *,
        source_id: Optional[str],
        page_id: Optional[str],
        message: str,
    ) -> Dict[str, Any]:
        kind = str(meta.get("kind") or "")
        axes = {str(getattr(axis, "role", "")): axis for axis in (getattr(result.volume, "axes", ()) or ())}
        kwargs: Dict[str, Any] = {"source_id": source_id, "kind": kind, "metadata": dict(meta)}
        if getattr(snapshot, "data_generation", 0) > 0:
            kwargs["expected_data_generation"] = int(snapshot.data_generation)
        units: Dict[str, Optional[str]] = {}
        if kind in ("momentum", "momentum_zero"):
            for role, key in (("X", "x"), ("Y", "y")):
                axis = axes.get(role)
                if axis is None:
                    return _fail(ErrorCode.INVALID_PARAMS, f"定标结果缺少 {role} 轴。")
                kwargs[key] = np.asarray(axis.values, dtype=np.float64).tolist()
                units[role] = str(getattr(axis, "unit", "") or "") or None
        elif kind in ("energy", "energy_zero"):
            axis = axes.get("E")
            if axis is None:
                return _fail(ErrorCode.INVALID_PARAMS, "定标结果缺少 E 轴。")
            kwargs["e"] = np.asarray(axis.values, dtype=np.float64).tolist()
            units["E"] = str(getattr(axis, "unit", "") or "") or None
        else:
            return _fail(ErrorCode.INVALID_PARAMS, f"未知的定标类型：{kind}")
        kwargs["units"] = units
        receipt_payload = self._invoke_data_calibration(kwargs)
        if receipt_payload is None or not receipt_payload.get("ok"):
            code = (receipt_payload or {}).get("code", "invalid_params")
            text = (receipt_payload or {}).get("message", "原位定标失败。")
            return _fail(code, str(text))
        resolved_source = str(receipt_payload.get("source_id") or source_id or "")
        try:
            new_snapshot = self._source_snapshot_for_source(resolved_source)
        except Exception:
            new_snapshot = self._snapshot_from_result(result, resolved_source)
        self._write_page_calibration_state(meta, resolved_source, page_id=page_id)
        self._refresh_source_views(resolved_source)
        return self._record_applied(
            source_id=str(meta.get("source_id") or source_id or resolved_source),
            calibrated_source_id=resolved_source,
            meta=meta,
            new_snapshot=new_snapshot,
            message=message,
            mode="in_place",
        )

    def _invoke_data_calibration(self, kwargs: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        shell = self._shell
        if shell is None:
            getter = getattr(self._ctx, "get_service", None) if self._ctx is not None else None
            if callable(getter):
                try:
                    shell = getter(CORE_SHELL, required=False)
                except Exception:
                    shell = None
        if shell is None:
            return {
                "ok": False,
                "code": "command_unavailable",
                "message": "外壳服务不可用，无法执行原位定标命令。",
            }
        try:
            receipt = shell.execute_command(COMMAND_APPLY_CALIBRATION, **dict(kwargs))
        except Exception as exc:
            return {"ok": False, "code": "command_failed", "message": str(exc)}
        if not bool(getattr(receipt, "ok", False)):
            return {
                "ok": False,
                "code": str(getattr(receipt, "code", "command_failed")),
                "message": str(getattr(receipt, "message", "") or "原位定标命令执行失败。"),
            }
        result = getattr(receipt, "result", None)
        if isinstance(result, Mapping):
            return dict(result)
        if result is not None and hasattr(result, "ok"):
            return {
                "ok": bool(getattr(result, "ok", False)),
                "code": str(getattr(result, "code", "") or ""),
                "message": str(getattr(result, "message", "") or ""),
                "source_id": getattr(result, "source_id", None),
            }
        return {"ok": False, "code": "invalid_result", "message": "原位定标命令未返回回执。"}

    def _register_volume(
        self,
        result: NumericVolumeResult,
        meta: Mapping[str, Any],
        *,
        activate: bool,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._data is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "数据服务不可用。")
        try:
            try:
                receipt = self._data.register_derived_volume(
                    result, activate=bool(activate), auto_open=bool(activate)
                )
            except TypeError:
                receipt = self._data.register_derived_volume(result, activate=bool(activate))
        except Exception as exc:
            return _fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"定标派生体登记失败：{exc}")
        if not getattr(receipt, "ok", False):
            return {
                "ok": False,
                "code": str(getattr(receipt, "code", "output_validation_failed")),
                "message": str(getattr(receipt, "message", "定标派生体登记失败。")),
            }
        new_source_id = str(getattr(receipt, "source_id", "") or "")
        if activate:
            self._activate_workspace_source(new_source_id)
        has_scan = isinstance(getattr(result, "volume", None), Volume4D)
        home_page_id = self._ensure_source_home(
            new_source_id, has_scan=has_scan, activate=activate) if new_source_id else None
        if home_page_id and activate:
            try:
                self._workspace.activate_page(home_page_id)
            except Exception:
                pass
        if home_page_id:
            self._write_page_calibration_state(meta, new_source_id, page_id=home_page_id)
        if new_source_id:
            self._refresh_source_views(new_source_id)
        new_snapshot = self._snapshot_from_result(result, new_source_id)
        base_message = str(getattr(receipt, "message", "") or "定标已派生为新数据源。")
        payload = self._record_applied(
            source_id=str(meta.get("source_id") or source_id or ""),
            calibrated_source_id=new_source_id,
            meta=meta,
            new_snapshot=new_snapshot,
            message=base_message,
            mode="derived",
        )
        payload["file_path"] = getattr(receipt, "file_path", None)
        payload["page_id"] = home_page_id
        payload["page_registered"] = bool(home_page_id)
        payload["exported"] = False
        payload["next_action"] = (
            "派生源已登记，内部存储路径不是用户导出的文件。助手继续读取或导出前，请提示用户在"
            "「数据源」菜单勾选新建的派生来源，再核对对应页面。"
        )
        return payload

    @staticmethod
    def _snapshot_from_result(result: NumericVolumeResult, source_id: Optional[str]) -> Optional[DataSnapshot]:
        volume = getattr(result, "volume", None)
        if isinstance(volume, Volume4D):
            return DataSnapshot(
                scope=DataScope.SOURCE_RAW,
                kind=DataKind.VOLUME_4D,
                source_id=str(source_id or ""),
                array=volume.array,
                axes=tuple(volume.axes),
                data_generation=0,
                scan=volume.scan,
                metadata={"scope": "source_raw", "calibration_uses_raw_intensity": True},
            )
        if isinstance(volume, Volume3D):
            return DataSnapshot(
                scope=DataScope.SOURCE_RAW,
                kind=DataKind.VOLUME_3D,
                source_id=str(source_id or ""),
                array=volume.array,
                axes=tuple(volume.axes),
                data_generation=0,
                metadata={"scope": "source_raw", "calibration_uses_raw_intensity": True},
            )
        return None

    def _apply_result(
        self,
        result: NumericVolumeResult,
        meta: Mapping[str, Any],
        snapshot: Any,
        *,
        source_id: Optional[str],
        page_id: Optional[str],
        activate: bool,
        as_new_source: bool,
        message: str,
    ) -> Dict[str, Any]:
        if as_new_source:
            applied = (snapshot.metadata or {}).get("applied_source_transforms")
            if applied:
                meta = dict(meta, applied_source_transforms=list(applied))
            return self._register_volume(
                result,
                meta,
                activate=activate,
                source_id=source_id,
                page_id=page_id,
            )
        return self._apply_in_place(
            result,
            meta,
            snapshot,
            source_id=source_id,
            page_id=page_id,
            message=message,
        )

    # ------------------------------------------------------------------ 定标动作
    def apply_momentum(
        self,
        point_a: Any,
        point_b: Any,
        target_distance: float,
        unit: str = "",
        *,
        zero_point: Any = None,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        as_new_source: bool = False,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot(page_id=page_id, source_id=source_id)
            data = snapshot_lib.prepare_snapshot(snapshot)
            resolved_source = str(
                getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or source_id or ""
            )
            label = self._source_label(resolved_source)
            target_title = str(title or f"{self._safe_stem(label)}_momentum_calibrated")
            result, meta = snapshot_lib.momentum_result(
                snapshot,
                _float_point(point_a, "point_a"),
                _float_point(point_b, "point_b"),
                float(target_distance),
                unit=str(unit or ""),
                zero_point=None if zero_point is None else _float_point(zero_point, "zero_point"),
                title=target_title,
            )
            meta["source_id"] = resolved_source or meta.get("source_id", "")
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "动量定标失败。"))
        return self._apply_result(
            result,
            meta,
            snapshot,
            source_id=resolved_source,
            page_id=page_id,
            activate=activate,
            as_new_source=as_new_source,
            message="Kx / Ky 定标已应用。",
        )

    def apply_momentum_zero(
        self,
        zero_point: Any,
        *,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        as_new_source: bool = False,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot(page_id=page_id, source_id=source_id)
            data = snapshot_lib.prepare_snapshot(snapshot)
            resolved_source = str(
                getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or source_id or ""
            )
            label = self._source_label(resolved_source)
            target_title = str(title or f"{self._safe_stem(label)}_momentum_zero")
            result, meta = snapshot_lib.momentum_zero_result(
                snapshot,
                _float_point(zero_point, "zero_point"),
                title=target_title,
            )
            meta["source_id"] = resolved_source or meta.get("source_id", "")
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "动量零点标定失败。"))
        return self._apply_result(
            result,
            meta,
            snapshot,
            source_id=resolved_source,
            page_id=page_id,
            activate=activate,
            as_new_source=as_new_source,
            message="Kx / Ky 零点已应用，原有定标比例保持不变。",
        )

    def apply_energy(
        self,
        reference_index: float,
        second_index: float,
        target_spacing: float,
        unit: str = "",
        *,
        zero_index: Any = None,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        as_new_source: bool = False,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot(page_id=page_id, source_id=source_id)
            data = snapshot_lib.prepare_snapshot(snapshot)
            resolved_source = str(
                getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or source_id or ""
            )
            label = self._source_label(resolved_source)
            target_title = str(title or f"{self._safe_stem(label)}_energy_calibrated")
            result, meta = snapshot_lib.energy_result(
                snapshot,
                float(reference_index),
                float(second_index),
                float(target_spacing),
                unit=str(unit or ""),
                zero_index=None if zero_index is None else float(zero_index),
                title=target_title,
            )
            meta["source_id"] = resolved_source or meta.get("source_id", "")
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "能量定标失败。"))
        return self._apply_result(
            result,
            meta,
            snapshot,
            source_id=resolved_source,
            page_id=page_id,
            activate=activate,
            as_new_source=as_new_source,
            message="能量定标已应用。",
        )

    def apply_energy_zero(
        self,
        zero_index: float,
        *,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        as_new_source: bool = False,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot(page_id=page_id, source_id=source_id)
            data = snapshot_lib.prepare_snapshot(snapshot)
            resolved_source = str(
                getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or source_id or ""
            )
            label = self._source_label(resolved_source)
            target_title = str(title or f"{self._safe_stem(label)}_energy_zero")
            result, meta = snapshot_lib.energy_zero_result(
                snapshot, float(zero_index), title=target_title
            )
            meta["source_id"] = resolved_source or meta.get("source_id", "")
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "能量零点标定失败。"))
        return self._apply_result(
            result,
            meta,
            snapshot,
            source_id=resolved_source,
            page_id=page_id,
            activate=activate,
            as_new_source=as_new_source,
            message="能量零点已应用，原有定标比例保持不变。",
        )

    def _source_snapshot_for_source(self, source_id: str) -> DataSnapshot:
        """重新抓取指定数据源的完整 source_raw 快照并校验源 ID 与代数。"""
        sid = str(source_id or "").strip()
        if not sid:
            raise ValueError("缺少数据源标识。")
        workspace = self._workspace
        expected_generation: Optional[int] = None
        if workspace is not None:
            for record in workspace.list_sources() or ():
                if str(getattr(record, "source_id", "") or "") == sid:
                    expected_generation = int(getattr(record, "data_generation", 0))
                    break
        page = self._context_page(sid)
        page_id = str(getattr(page, "page_id", "") or "") or None
        if not page_id and workspace is not None:
            pages = list(workspace.list_pages(sid) or ())
            if pages:
                page_id = str(getattr(pages[0], "page_id", "") or "") or None
        if not page_id:
            raise ValueError("无法找到该数据源的可用页面。")
        snapshot = self._source_snapshot(page_id=page_id, source_id=sid)
        if str(getattr(snapshot, "source_id", "") or "") != sid:
            raise ValueError("快照数据源与目标数据源不一致。")
        if expected_generation is not None and int(getattr(snapshot, "data_generation", -1)) != expected_generation:
            raise ValueError("数据源版本已变化，请重试。")
        return snapshot

    def apply_axes_in_place(
        self,
        *,
        source_id: str,
        page_id: Optional[str] = None,
        kind: str = "slice_spacing",
        x: Any = None,
        y: Any = None,
        e: Any = None,
        units: Optional[Mapping[str, Optional[str]]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        expected_data_generation: Optional[int] = None,
        message: str = "定标已应用。",
    ) -> Dict[str, Any]:
        """按实际轴提交原位定标（支持任意 X / Y / E 子集与代数校验）。"""
        if self._closed:
            return _fail(ErrorCode.STALE_INSTANCE if hasattr(ErrorCode, "STALE_INSTANCE") else "stale_instance", "定标插件已停用。")
        sid = str(source_id or "").strip()
        if not sid:
            return _fail(ErrorCode.INVALID_PARAMS, "缺少目标数据源标识。")
        kwargs: Dict[str, Any] = {
            "source_id": sid,
            "kind": str(kind or "slice_spacing"),
            "units": dict(units or {}),
            "metadata": dict(metadata or {}),
        }
        if expected_data_generation is not None:
            kwargs["expected_data_generation"] = int(expected_data_generation)
        if x is not None:
            kwargs["x"] = np.asarray(x, dtype=np.float64).reshape(-1).tolist()
        if y is not None:
            kwargs["y"] = np.asarray(y, dtype=np.float64).reshape(-1).tolist()
        if e is not None:
            kwargs["e"] = np.asarray(e, dtype=np.float64).reshape(-1).tolist()
        if not any(k in kwargs for k in ("x", "y", "e")):
            return _fail(ErrorCode.INVALID_PARAMS, "定标至少需要一条新坐标轴。")
        receipt_payload = self._invoke_data_calibration(kwargs)
        if receipt_payload is None or not receipt_payload.get("ok"):
            code = (receipt_payload or {}).get("code", "invalid_params")
            text = (receipt_payload or {}).get("message", "原位定标失败。")
            return _fail(code, str(text))
        resolved_source = str(receipt_payload.get("source_id") or sid)
        meta = dict(metadata or {})
        meta.setdefault("kind", str(kind or "slice_spacing"))
        meta.setdefault("source_id", resolved_source)
        self._write_page_calibration_state(meta, resolved_source, page_id=page_id)
        self._refresh_source_views(resolved_source)
        try:
            fresh = self._source_snapshot_for_source(resolved_source)
        except Exception:
            fresh = None
        return self._record_applied(
            source_id=sid,
            calibrated_source_id=resolved_source,
            meta=meta,
            new_snapshot=fresh,
            message=message,
            mode="in_place",
        )

    def export_source(
        self,
        source_id: Optional[str] = None,
        *,
        path: Optional[str] = None,
        parent: Any = None,
    ) -> Dict[str, Any]:
        """重新抓取指定数据源的完整 source_raw 快照并导出为 NPZ/MAT。

        绝不复用上一次定标留下的 ``last_snapshot``，避免切换数据源后错导其他源。
        """
        if self._closed:
            return _fail("stale_instance", "定标插件已停用。")
        sid = str(source_id or "").strip()
        if not sid and self._workspace is not None:
            try:
                sid = str(self._workspace.active_source_id() or "").strip()
            except Exception:
                sid = ""
        if not sid:
            self._notify("warning", "没有可导出的活动数据源。")
            return _fail(ErrorCode.INVALID_PARAMS, "缺少目标数据源标识。")
        try:
            snapshot = self._source_snapshot_for_source(sid)
        except Exception as exc:
            self._notify("error", f"导出失败：{exc}")
            return _fail(ErrorCode.INVALID_PARAMS, str(exc))
        target_path = str(path or "").strip()
        if not target_path:
            from PyQt5.QtWidgets import QFileDialog

            stem = self._safe_stem(self._source_label(sid))
            default_name = f"{stem}_calibrated.npz"
            chosen, selected = QFileDialog.getSaveFileName(
                self._main_window_parent(parent),
                "导出定标后的完整数据体",
                default_name,
                "NumPy Files (*.npz);;MATLAB Files (*.mat)",
            )
            if not chosen:
                return {"ok": False, "code": "cancelled", "message": "已取消导出。", "source_id": sid}
            lower = str(chosen).lower()
            if not (lower.endswith(".npz") or lower.endswith(".mat")):
                chosen = str(chosen) + (".mat" if "mat" in str(selected).lower() else ".npz")
            target_path = str(chosen)
        outcome = self.export_calibrated(target_path, snapshot=snapshot)
        if outcome.get("ok"):
            self._notify("success", str(outcome.get("message") or "已导出定标数据体。"))
        else:
            self._notify("error", str(outcome.get("message") or "导出定标数据体失败。"))
        return outcome

    # ------------------------------------------------------------------ 导出
    def export_calibrated(self, path: str, *, snapshot: Any = None) -> Dict[str, Any]:
        try:
            target = snapshot
            if target is None:
                target = self.last_snapshot
            if target is None:
                target = self._source_snapshot()
            outcome = snapshot_lib.save_calibrated_payload(str(path), target)
            return _ok(f"已保存定标后的完整数据体：{outcome['path']}", **outcome)
        except Exception as exc:
            return _fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"保存定标数据体失败：{exc}")

    # ------------------------------------------------------------------ 对话框
    def _dialog_alive(self, dialog: Any) -> bool:
        if dialog is None:
            return False
        try:
            from PyQt5 import sip

            if sip.isdeleted(dialog):
                return False
        except Exception:
            pass
        try:
            if dialog in self._dialogs:
                return True
        except Exception:
            return False
        return False

    def _track_dialog(self, kind: str, dialog: Any) -> None:
        key = str(kind)
        self._active_dialogs[key] = dialog
        self._dialogs.append(dialog)
        try:
            dialog.finished.connect(lambda _code=0, dlg=dialog, k=key: self._drop_dialog(k, dlg))
        except Exception:
            pass

    def _drop_dialog(self, kind: str, dialog: Any) -> None:
        if self._active_dialogs.get(str(kind)) is dialog:
            self._active_dialogs.pop(str(kind), None)
        if dialog in self._dialogs:
            self._dialogs.remove(dialog)
        try:
            dialog.deleteLater()
        except Exception:
            pass

    def _focus_existing(self, dialog: Any) -> None:
        try:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
        except Exception:
            pass

    def _prompt_save(self, dialog: Any) -> None:
        try:
            from PyQt5.QtWidgets import QFileDialog

            default_name = "calibrated.npz"
            snapshot = getattr(dialog, "snapshot", None)
            source_id = str(getattr(snapshot, "source_id", "") or "")
            stem = self._safe_stem(self._source_label(source_id))
            default_name = f"{stem}_calibrated.npz"
            path, selected = QFileDialog.getSaveFileName(
                dialog,
                "保存定标后的完整数据体",
                default_name,
                "NumPy Files (*.npz);;MATLAB Files (*.mat)",
            )
            if not path:
                return
            lower = str(path).lower()
            if not (lower.endswith(".npz") or lower.endswith(".mat")):
                path = str(path) + (".mat" if "mat" in str(selected).lower() else ".npz")
            outcome = self.export_calibrated(path, snapshot=getattr(dialog, "snapshot", None))
            dialog.set_saved(bool(outcome.get("ok")), str(outcome.get("message") or ""))
        except Exception as exc:
            try:
                dialog.set_saved(False, f"保存失败：{exc}")
            except Exception:
                pass

    def open_momentum_dialog(
        self,
        *,
        parent: Any = None,
        snapshot: Any = None,
        energy_index: Optional[int] = None,
        scan_index: Optional[int] = None,
        source_id: Optional[str] = None,
    ):
        if self._closed:
            return None
        existing = self._active_dialogs.get("momentum")
        if self._dialog_alive(existing):
            self._focus_existing(existing)
            return existing
        from .dialogs import MomentumCalibrationDialog

        try:
            context = (
                self._resolve_dialog_context(source_id, snapshot)
            )
            target = context["snapshot"]
            energies = context["context"]["energy_index"] if energy_index is None else int(energy_index)
            scans = context["context"]["scan_index"] if scan_index is None else int(scan_index)
            shape = context["context"]["shape"]
            energies = max(0, min(int(energies), max(shape[2] - 1, 0)))
            scans = max(0, min(int(scans), max(shape[3] - 1, 0)))
            dialog = MomentumCalibrationDialog(
                target,
                energy_index=energies,
                scan_index=scans,
                parent=self._main_window_parent(parent),
            )
        except Exception as exc:
            self._notify("error", f"无法打开 Kx / Ky 定标：{exc}")
            return None
        dialog.setModal(False)
        dialog._calibration_source_id = str(
            context["source_id"] or getattr(target, "source_id", "") or ""
        )
        dialog._calibration_page_id = context["context"].get("page_id")

        def _apply(point_a, point_b, target_distance, unit, dlg=dialog):
            result = self.apply_momentum(
                point_a,
                point_b,
                target_distance,
                unit,
                zero_point=getattr(dlg, "zero_point", None),
                snapshot=getattr(dlg, "snapshot", None),
                source_id=getattr(dlg, "_calibration_source_id", None),
                page_id=getattr(dlg, "_calibration_page_id", None),
            )
            if result.get("ok"):
                new_snapshot = self.last_snapshot
                dlg.set_applied(
                    True,
                    "Kx / Ky 定标已应用。",
                    snapshot=new_snapshot if new_snapshot is not None else None,
                )
                return True
            dlg.set_applied(False, str(result.get("message") or "应用失败。"))
            return False

        def _zero(zero_point, dlg=dialog):
            result = self.apply_momentum_zero(
                zero_point,
                snapshot=getattr(dlg, "snapshot", None),
                source_id=getattr(dlg, "_calibration_source_id", None),
                page_id=getattr(dlg, "_calibration_page_id", None),
            )
            if result.get("ok"):
                new_snapshot = self.last_snapshot
                dlg.set_applied(
                    True,
                    "Kx / Ky 零点已应用，原有定标比例保持不变。",
                    snapshot=new_snapshot if new_snapshot is not None else None,
                )
                return True
            dlg.set_applied(False, str(result.get("message") or "应用失败。"))
            return False

        def _save(dlg=dialog):
            self._prompt_save(dlg)

        dialog.apply_requested.connect(_apply)
        dialog.zero_apply_requested.connect(_zero)
        dialog.save_requested.connect(_save)
        self._track_dialog("momentum", dialog)
        dialog.show()
        dialog.raise_()
        return dialog

    def _resolve_dialog_context(
        self, source_id: Optional[str], snapshot: Any
    ) -> Dict[str, Any]:
        if snapshot is None:
            page = self._context_page(source_id)
            page_id = str(getattr(page, "page_id", "") or "") or None
            target = self._source_snapshot(page_id=page_id, source_id=source_id)
        else:
            target = snapshot
        resolved_source = str(
            getattr(target, "source_id", "") or source_id or ""
        )
        if not resolved_source and self._workspace is not None:
            try:
                resolved_source = str(self._workspace.active_source_id() or "")
            except Exception:
                resolved_source = ""
        context = self._calibration_context(resolved_source or source_id, target)
        return {"snapshot": target, "source_id": resolved_source, "context": context}

    def open_energy_dialog(
        self,
        *,
        parent: Any = None,
        snapshot: Any = None,
        plane: str = "XZ",
        normal_index: Optional[int] = None,
        scan_index: Optional[int] = None,
        source_id: Optional[str] = None,
    ):
        if self._closed:
            return None
        existing = self._active_dialogs.get("energy")
        if self._dialog_alive(existing):
            self._focus_existing(existing)
            return existing
        from .dialogs import EnergyCalibrationDialog

        try:
            resolved = self._resolve_dialog_context(source_id, snapshot)
            target = resolved["snapshot"]
            context = resolved["context"]
            shape = context["shape"]
            plane_name = str(plane or "XZ").upper()
            if plane_name not in ("XZ", "YZ"):
                plane_name = "XZ"
            normal_axis = "Y" if plane_name == "XZ" else "X"
            normal_dim = shape[1] if normal_axis == "Y" else shape[0]
            normals = context["normal_index"] if normal_index is None else int(normal_index)
            normals = max(0, min(int(normals), max(int(normal_dim) - 1, 0)))
            scans = context["scan_index"] if scan_index is None else int(scan_index)
            scans = max(0, min(int(scans), max(shape[3] - 1, 0)))
            dialog = EnergyCalibrationDialog(
                target,
                plane=plane_name,
                normal_index=normals,
                scan_index=scans,
                parent=self._main_window_parent(parent),
            )
        except Exception as exc:
            self._notify("error", f"无法打开能量定标：{exc}")
            return None
        dialog.setModal(False)
        dialog._calibration_source_id = str(
            resolved["source_id"] or getattr(target, "source_id", "") or ""
        )
        dialog._calibration_page_id = context.get("page_id")

        def _apply(reference_index, second_index, target_spacing, unit, dlg=dialog):
            result = self.apply_energy(
                reference_index,
                second_index,
                target_spacing,
                unit,
                zero_index=getattr(dlg, "zero_index", None),
                snapshot=getattr(dlg, "snapshot", None),
                source_id=getattr(dlg, "_calibration_source_id", None),
                page_id=getattr(dlg, "_calibration_page_id", None),
            )
            if result.get("ok"):
                new_snapshot = self.last_snapshot
                dlg.set_applied(
                    True,
                    "能量定标已应用。",
                    snapshot=new_snapshot if new_snapshot is not None else None,
                )
                return True
            dlg.set_applied(False, str(result.get("message") or "应用失败。"))
            return False

        def _zero(zero_index, dlg=dialog):
            result = self.apply_energy_zero(
                zero_index,
                snapshot=getattr(dlg, "snapshot", None),
                source_id=getattr(dlg, "_calibration_source_id", None),
                page_id=getattr(dlg, "_calibration_page_id", None),
            )
            if result.get("ok"):
                new_snapshot = self.last_snapshot
                dlg.set_applied(
                    True,
                    "能量零点已应用，原有定标比例保持不变。",
                    snapshot=new_snapshot if new_snapshot is not None else None,
                )
                return True
            dlg.set_applied(False, str(result.get("message") or "应用失败。"))
            return False

        def _save(dlg=dialog):
            self._prompt_save(dlg)

        dialog.apply_requested.connect(_apply)
        dialog.zero_apply_requested.connect(_zero)
        dialog.save_requested.connect(_save)
        self._track_dialog("energy", dialog)
        dialog.show()
        dialog.raise_()
        return dialog

    # ------------------------------------------------------------------ 外部定标求解器扩展点
    def on_solver_menu_requested(self, payload):
        self.solver_menu_page = str(payload.get("page_id") or "") if isinstance(payload, Mapping) else ""

    def on_solver_menu_closed(self, _payload=None):
        self.solver_menu_page = None

    def list_calibration_solvers(self, *, available_only: bool = False) -> tuple:
        return self.solver_catalog.list_solvers(available_only=available_only)

    def confirm_calibration(self, preview: Mapping[str, Any]) -> Optional[bool]:
        from .solver_ui import confirm_preview

        return confirm_preview(self, preview)

    def solve_with_solver(
        self,
        solver_id: str,
        *,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        params: Optional[Mapping[str, Any]] = None,
    ):
        if self._workspace is None or self._data is None:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "工作区或数据服务不可用。")
        if page_id is not None:
            page = self._workspace.get_page(page_id)
            if page is None or not page.source_id or source_id not in (None, page.source_id):
                raise BandScopeError(ErrorCode.PAGE_NOT_FOUND, "目标页面不存在或与数据源不匹配。")
            source_id = page.source_id
        elif source_id is None:
            page = self._workspace.active_page()
            if page is None or not page.source_id:
                raise BandScopeError(ErrorCode.NO_SOURCE_PAGE, "请先选择带有数据源的页面。")
            source_id, page_id = page.source_id, page.page_id
        return self.solver_catalog.solve_candidate(
            solver_id, source_id=source_id, page_id=page_id, data=self._data, params=params
        )

    def commit_solver_candidate(
        self,
        candidate: Any,
        *,
        confirmed: bool,
        page_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        # 兼容原宿主内部调用。助手只能通过申请命令触发独立的本地确认。
        if self._closed:
            return _fail(ErrorCode.STALE_INSTANCE, "定标插件已停用。", committed=False)
        access = self._ctx.get_service("kernel.action_access", required=False)
        if access is not None and access.channel() != "manual":
            return _fail(ErrorCode.NOT_AUTHORIZED, "请通过宿主请求用户确认。", committed=False)
        return self.solver_catalog.commit_candidate(
            candidate, confirmed=confirmed, runtime=self, page_id=page_id
        )


__all__ = ["CalibrationRuntime"]
