# -*- coding: utf-8 -*-
"""builtin.calibration 运行时：定标派生数据源、对话框生命周期与定标体导出。"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional

from bandscope.contracts.data import (
    DataKind,
    DataScope,
    DataSnapshot,
    NumericVolumeResult,
    Volume3D,
    Volume4D,
)
from bandscope.contracts.errors import ErrorCode

from . import snapshot as snapshot_lib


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


class CalibrationRuntime:
    """插件级运行时：只经冻结契约方法访问工作区/数据/画布/外壳。"""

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
        self.last_snapshot: Optional[DataSnapshot] = None
        self.events: list = []

    # ------------------------------------------------------------------ 基础
    def deactivate(self) -> None:
        self._closed = True
        for dialog in list(self._dialogs):
            try:
                dialog.close()
                dialog.deleteLater()
            except Exception:
                pass
        self._dialogs.clear()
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

    def _source_snapshot(
        self,
        *,
        view_id: Optional[str] = None,
        page_id: Optional[str] = None,
    ) -> DataSnapshot:
        if self._data is None:
            raise ValueError("数据服务不可用。")
        kwargs: Dict[str, Any] = {}
        if view_id:
            kwargs["view_id"] = str(view_id)
        if page_id:
            kwargs["page_id"] = str(page_id)
        if not kwargs and self._workspace is not None:
            try:
                page = self._workspace.active_page()
                view = self._workspace.active_view()
            except Exception:
                page = None
                view = None
            if page is not None and getattr(page, "page_id", None):
                kwargs["page_id"] = str(page.page_id)
            elif view is not None and getattr(view, "view_id", None):
                kwargs["view_id"] = str(view.view_id)
        snapshot = self._data.capture_view_data(scope="source_raw", **kwargs)
        if not isinstance(snapshot, DataSnapshot):
            raise ValueError("数据服务未返回 DataSnapshot。")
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
        self, meta: Mapping[str, Any], calibrated_source_id: Optional[str]
    ) -> None:
        """把已应用的定标记录写回当前页面参数（经工作区契约 update_page_params）。"""
        workspace = self._workspace
        if workspace is None:
            return
        try:
            page = workspace.active_page()
        except Exception:
            page = None
        if page is None:
            return
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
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
            updater(page_id, {"calibration_applied": record}, recompute=True)
        except Exception:
            pass

    def _register_volume(self, result: NumericVolumeResult, meta: Mapping[str, Any], *, activate: bool) -> Dict[str, Any]:
        if self._data is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "数据服务不可用。")
        try:
            receipt = self._data.register_derived_volume(result, activate=bool(activate))
        except Exception as exc:
            return _fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"定标派生体登记失败：{exc}")
        if not getattr(receipt, "ok", False):
            return {
                "ok": False,
                "code": str(getattr(receipt, "code", "output_validation_failed")),
                "message": str(getattr(receipt, "message", "定标派生体登记失败。")),
            }
        if activate:
            self._activate_workspace_source(receipt.source_id)
        self._write_page_calibration_state(meta, receipt.source_id)
        new_snapshot = self._snapshot_from_result(result, receipt.source_id)
        self.last_snapshot = new_snapshot
        payload = _ok(
            str(getattr(receipt, "message", "") or "定标已应用。"),
            source_id=receipt.source_id,
            file_path=receipt.file_path,
            calibration=dict(meta),
        )
        if self._workspace is not None and receipt.source_id:
            payload["calibrated_source_id"] = receipt.source_id
        self._publish(
            "builtin.calibration.applied",
            {
                "source_id": receipt.source_id,
                "origin_source_id": str(meta.get("source_id") or ""),
                "kind": str(meta.get("kind") or ""),
            },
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
                metadata={"scope": "source_raw"},
            )
        if isinstance(volume, Volume3D):
            return DataSnapshot(
                scope=DataScope.SOURCE_RAW,
                kind=DataKind.VOLUME_3D,
                source_id=str(source_id or ""),
                array=volume.array,
                axes=tuple(volume.axes),
                data_generation=0,
                metadata={"scope": "source_raw"},
            )
        return None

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
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot()
            data = snapshot_lib.prepare_snapshot(snapshot)
            label = self._source_label(str(getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or ""))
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
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "动量定标失败。"))
        return self._register_volume(result, meta, activate=activate)

    def apply_momentum_zero(
        self,
        zero_point: Any,
        *,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot()
            data = snapshot_lib.prepare_snapshot(snapshot)
            label = self._source_label(str(getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or ""))
            target_title = str(title or f"{self._safe_stem(label)}_momentum_zero")
            result, meta = snapshot_lib.momentum_zero_result(
                snapshot,
                _float_point(zero_point, "zero_point"),
                title=target_title,
            )
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "动量零点标定失败。"))
        return self._register_volume(result, meta, activate=activate)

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
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot()
            data = snapshot_lib.prepare_snapshot(snapshot)
            label = self._source_label(str(getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or ""))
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
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "能量定标失败。"))
        return self._register_volume(result, meta, activate=activate)

    def apply_energy_zero(
        self,
        zero_index: float,
        *,
        snapshot: Any = None,
        activate: bool = True,
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            if snapshot is None:
                snapshot = self._source_snapshot()
            data = snapshot_lib.prepare_snapshot(snapshot)
            label = self._source_label(str(getattr(data.snapshot, "source_id", "") or getattr(snapshot, "source_id", "") or ""))
            target_title = str(title or f"{self._safe_stem(label)}_energy_zero")
            result, meta = snapshot_lib.energy_zero_result(
                snapshot, float(zero_index), title=target_title
            )
        except Exception as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc or "能量零点标定失败。"))
        return self._register_volume(result, meta, activate=activate)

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
    def _track_dialog(self, dialog: Any) -> None:
        self._dialogs.append(dialog)
        try:
            dialog.finished.connect(lambda _code=0, dlg=dialog: self._drop_dialog(dlg))
        except Exception:
            pass

    def _drop_dialog(self, dialog: Any) -> None:
        if dialog in self._dialogs:
            self._dialogs.remove(dialog)
        try:
            dialog.deleteLater()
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
        energy_index: int = 0,
        scan_index: int = 0,
    ):
        from .dialogs import MomentumCalibrationDialog

        target = snapshot if snapshot is not None else self._source_snapshot()
        dialog = MomentumCalibrationDialog(
            target,
            energy_index=int(energy_index),
            scan_index=int(scan_index),
            parent=parent,
        )

        def _apply(point_a, point_b, target_distance, unit, dlg=dialog):
            result = self.apply_momentum(
                point_a,
                point_b,
                target_distance,
                unit,
                zero_point=getattr(dlg, "zero_point", None),
                snapshot=getattr(dlg, "snapshot", None),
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
                zero_point, snapshot=getattr(dlg, "snapshot", None)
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
        self._track_dialog(dialog)
        dialog.show()
        return dialog

    def open_energy_dialog(
        self,
        *,
        parent: Any = None,
        snapshot: Any = None,
        plane: str = "XZ",
        normal_index: int = 0,
        scan_index: int = 0,
    ):
        from .dialogs import EnergyCalibrationDialog

        target = snapshot if snapshot is not None else self._source_snapshot()
        dialog = EnergyCalibrationDialog(
            target,
            plane=str(plane or "XZ"),
            normal_index=int(normal_index),
            scan_index=int(scan_index),
            parent=parent,
        )

        def _apply(reference_index, second_index, target_spacing, unit, dlg=dialog):
            result = self.apply_energy(
                reference_index,
                second_index,
                target_spacing,
                unit,
                zero_index=getattr(dlg, "zero_index", None),
                snapshot=getattr(dlg, "snapshot", None),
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
                zero_index, snapshot=getattr(dlg, "snapshot", None)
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
        self._track_dialog(dialog)
        dialog.show()
        return dialog


__all__ = ["CalibrationRuntime"]
