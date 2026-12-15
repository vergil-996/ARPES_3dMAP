"""数据源界面层控制器（由 ``builtin.data`` 持有）。

界面控件只通过本控制器操作 ``DataService`` 的扩展方法与 ``core.workspace`` /
``core.shell`` 的冻结契约方法：

* 打开数据文件经外壳命令 ``builtin.data.load_source``，再检查 ``CommandReceipt.result``
  （``SourceReceipt``）的真实结果；
* 轴分配直接调用本插件 ``DataService`` 的 ``get_assignment`` / ``auto_assignment`` /
  ``coordinate_candidates`` / ``reassign_axes`` / ``reset_axes``（不在服务代理层暴露）；
* 绘制比例直接调用 ``drawing_ratio`` / ``default_drawing_ratio`` / ``set_drawing_ratio`` /
  ``set_drawing_ratio_axis`` / ``reset_drawing_ratio``；
* 切换数据源走 ``core.workspace`` 的契约方法 ``list_sources`` / ``active_source_id`` /
  ``switch_source``。

控制器不导入 Qt：对话框由交互入口按需延迟导入，``dialog_runner`` 允许离屏测试驱动。
"""
from __future__ import annotations

import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import SourceReceipt
from bandscope.core.drawing_ratio import DrawingRatio

#: 打开文件对话框过滤器。
OPEN_FILE_FILTER = (
    "数据文件 (*.npz *.mat);;"
    "NumPy 数据 (*.npz);;"
    "MATLAB 数据 (*.mat);;"
    "所有文件 (*)"
)


@dataclass(frozen=True)
class OpenSourceOutcome:
    """一次界面「打开数据」操作的结果。"""

    cancelled: bool
    path: str
    receipt: Optional[SourceReceipt] = None
    message: str = ""


@dataclass(frozen=True)
class DrawingRatioSourceAdapter:
    """把数据服务可公开取到的信息装配成 :class:`DrawingRatioDialog` 的只读数据源。"""

    raw_data: np.ndarray
    coords: Mapping[str, np.ndarray]
    coord_sources: Mapping[str, str] = field(default_factory=dict)
    coord_units: Mapping[str, Optional[str]] = field(default_factory=dict)
    default_ratio: Any = None


def choose_open_path(parent: Any = None) -> str:
    """弹出共享文件选择框（记住上次目录），返回所选路径；取消返回空串。"""

    from bandscope.ui.file_dialogs import RememberingFileDialog

    path, _selected_filter = RememberingFileDialog.getOpenFileName(
        parent,
        "打开数据文件",
        "",
        OPEN_FILE_FILTER,
    )
    return str(path or "")


def _assignment_matches(updated: Any, automatic: Any) -> bool:
    if updated is None or automatic is None:
        return False
    try:
        return (
            list(updated.role_order) == list(automatic.role_order)
            and dict(updated.axis_roles) == dict(automatic.axis_roles)
            and dict(updated.coord_keys) == dict(automatic.coord_keys)
            and dict(updated.coord_units) == dict(automatic.coord_units)
            and str(updated.scan_kind) == str(automatic.scan_kind)
            and str(updated.scan_name) == str(automatic.scan_name)
        )
    except Exception:
        return False


class DataUiController:
    """``builtin.data`` 的界面编排层：不持有数据源状态，只编排服务调用与提示。"""

    def __init__(
        self,
        data_service: Any,
        *,
        workspace_provider: Optional[Callable[[], Any]] = None,
        shell_provider: Optional[Callable[[], Any]] = None,
        plugin_id: str = "builtin.data",
    ) -> None:
        self._data = data_service
        self._workspace_provider = workspace_provider
        self._shell_provider = shell_provider
        self.plugin_id = str(plugin_id)
        self._widgets: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._fourth_axis_drag: Dict[str, Any] = {}
        self._closed = False
        self.notices: List[Tuple[str, str]] = []
        self.last_notice: Optional[Tuple[str, str]] = None
        #: 交互入口的模态执行钩子：默认 ``dialog.exec_()``，测试可替换为非阻塞驱动。
        self.dialog_runner: Optional[Callable[[Any], int]] = None

    # ------------------------------------------------------------------ 生命周期
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def data_service(self) -> Any:
        return self._data

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._widgets.clear()
        except Exception:
            pass
        self._fourth_axis_drag.clear()
        self._data = None
        self._workspace_provider = None
        self._shell_provider = None

    # ------------------------------------------------------------------ 控件刷新
    def register_widget(self, widget: Any) -> None:
        if self._closed:
            return
        try:
            self._widgets.add(widget)
        except TypeError:
            pass

    def notify_sources_changed(self) -> None:
        if self._closed:
            return
        for widget in list(self._widgets):
            try:
                widget.refresh_sources()
            except RuntimeError:
                # Qt 底层控件已销毁；弱引用会在下一轮回收。
                continue
            except Exception:
                continue

    def _on_sources_event(self, _payload: Any = None) -> None:
        self.notify_sources_changed()

    # ------------------------------------------------------------------ 服务解析
    def _workspace(self) -> Any:
        provider = self._workspace_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    def _shell(self) -> Any:
        provider = self._shell_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    # ------------------------------------------------------------------ 提示
    def notify(self, level: str, message: str) -> None:
        text = str(message or "").strip()
        if not text:
            return
        entry = (str(level or "info"), text)
        self.notices.append(entry)
        if len(self.notices) > 100:
            self.notices = self.notices[-100:]
        self.last_notice = entry
        shell = self._shell()
        if shell is None:
            return
        try:
            shell.show_toast(entry[0], entry[1])
        except Exception:
            pass

    # ------------------------------------------------------------------ 数据源列表与切换
    def list_source_items(self) -> Tuple[Any, ...]:
        workspace = self._workspace()
        if workspace is not None:
            try:
                return tuple(workspace.list_sources() or ())
            except Exception:
                pass
        data = self._data
        if data is not None:
            try:
                return tuple(data.list_sources() or ())
            except Exception:
                pass
        return ()

    def active_source_id(self) -> Optional[str]:
        workspace = self._workspace()
        if workspace is not None:
            try:
                value = workspace.active_source_id()
                if value:
                    return str(value)
            except Exception:
                pass
        data = self._data
        if data is not None:
            try:
                value = data.active_source_id()
                if value:
                    return str(value)
            except Exception:
                pass
        return None

    def switch_source(self, source_id: str) -> Any:
        sid = str(source_id or "").strip()
        if not sid:
            message = "数据源标识为空。"
            self.notify("warning", message)
            return SourceReceipt(False, "invalid_params", message)
        workspace = self._workspace()
        try:
            if workspace is not None:
                receipt = workspace.switch_source(sid)
            elif self._data is not None:
                receipt = self._data.switch_source(sid)
            else:
                receipt = SourceReceipt(False, "stale_instance", "数据服务已停用。")
        except Exception as exc:
            message = f"无法切换数据源：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        message = str(getattr(receipt, "message", "") or "")
        if bool(getattr(receipt, "ok", False)):
            self.notify("info", message or "已切换数据源。")
            self.notify_sources_changed()
        else:
            self.notify("error", f"无法切换数据源：{message or getattr(receipt, 'code', '失败')}")
        return receipt

    # ------------------------------------------------------------------ 打开数据（外壳命令）
    def load_source_via_command(
        self,
        path: str,
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
    ) -> SourceReceipt:
        if self._closed:
            return SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
        shell = self._shell()
        if shell is None:
            return SourceReceipt(False, "shell_unavailable", "外壳服务不可用，无法执行加载命令。")
        from bandscope.builtin.data.entry import COMMAND_LOAD_SOURCE

        kwargs: Dict[str, Any] = {"path": str(path), "activate": bool(activate)}
        if display_name is not None:
            kwargs["display_name"] = display_name
        try:
            receipt = shell.execute_command(COMMAND_LOAD_SOURCE, **kwargs)
        except Exception as exc:
            return SourceReceipt(False, "command_failed", f"加载命令执行失败：{exc}")
        command_ok = bool(getattr(receipt, "ok", False))
        if not command_ok:
            code = str(getattr(receipt, "code", "") or "command_failed")
            message = str(getattr(receipt, "message", "") or "").strip()
            if code == "unknown_command":
                message = "加载数据命令不可用：数据插件可能尚未激活。"
            elif not message:
                message = "加载数据命令未成功执行。"
            return SourceReceipt(False, code, message)
        # CommandReceipt.ok 只表示命令未抛异常；真实结果在 receipt.result。
        result = getattr(receipt, "result", None)
        if isinstance(result, SourceReceipt):
            outcome = result
        elif result is not None and hasattr(result, "ok"):
            outcome = SourceReceipt(
                bool(getattr(result, "ok", False)),
                str(getattr(result, "code", "") or ("ok" if getattr(result, "ok", False) else "failed")),
                str(getattr(result, "message", "") or ""),
                source_id=getattr(result, "source_id", None),
                file_path=getattr(result, "file_path", None),
            )
        else:
            return SourceReceipt(False, "invalid_result", "加载命令未返回数据源回执。")
        if outcome.ok:
            self.notify_sources_changed()
        return outcome

    def open_source_file(
        self,
        _parent: Any = None,
        path: Optional[str] = None,
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
    ) -> OpenSourceOutcome:
        text = str(path or "").strip()
        if not text:
            message = "已取消选择数据文件。"
            self.notify("info", message)
            return OpenSourceOutcome(cancelled=True, path="", receipt=None, message=message)
        receipt = self.load_source_via_command(
            text, display_name=display_name, activate=activate
        )
        if receipt.ok:
            message = receipt.message or "数据源已加载。"
            self.notify("info", message)
        else:
            message = f"无法加载数据源：{receipt.message or receipt.code}"
            self.notify("error", message)
        return OpenSourceOutcome(
            cancelled=False, path=text, receipt=receipt, message=message
        )

    def pick_and_open_source(
        self,
        parent: Any = None,
        *,
        picker: Optional[Callable[[Any], str]] = None,
    ) -> OpenSourceOutcome:
        chooser = picker or choose_open_path
        try:
            path = chooser(parent)
        except Exception as exc:
            message = f"无法打开文件选择框：{exc}"
            self.notify("error", message)
            return OpenSourceOutcome(cancelled=True, path="", receipt=None, message=message)
        return self.open_source_file(parent, path)

    # ------------------------------------------------------------------ 轴分配
    def _source_has_analysis(self, source_id: str) -> bool:
        """判断该源是否已有分析页（源级原地重设会改变代次，已有分析时应另开新源）。"""

        workspace = self._workspace()
        if workspace is None:
            return False
        try:
            pages = list(workspace.list_pages(source_id) or ())
        except Exception:
            return False
        if len(pages) > 1:
            return True
        return any(getattr(page, "parent_page_id", None) is not None for page in pages)

    def build_axis_dialog(self, source_id: Optional[str] = None, parent: Any = None) -> Any:
        sid = str(source_id) if source_id else self.active_source_id()
        if not sid or self._data is None:
            self.notify("warning", "请先打开数据源，再重新分配轴。")
            return None
        try:
            assignment = self._data.get_assignment(sid)
            automatic = self._data.auto_assignment(sid)
            candidates = self._data.coordinate_candidates(sid)
        except Exception as exc:
            self.notify("error", f"无法读取轴分配信息：{exc}")
            return None
        from bandscope.builtin.data.axis_assignment_dialog import AxisAssignmentDialog

        as_new_source = self._source_has_analysis(sid)
        dialog = AxisAssignmentDialog(
            assignment,
            automatic,
            candidates,
            fourth_axis_drag=self._fourth_axis_drag.get(sid),
            as_new_source=as_new_source,
            parent=parent,
        )
        dialog.source_id = sid
        dialog.drawing_ratio_requested.connect(
            lambda s=sid, d=dialog: self.open_drawing_ratio_dialog(d, source_id=s)
        )
        return dialog

    def apply_axis_dialog(
        self, dialog: Any, source_id: Optional[str] = None
    ) -> SourceReceipt:
        if self._closed or self._data is None:
            return SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
        sid = str(source_id or getattr(dialog, "source_id", "") or self.active_source_id() or "")
        if not sid:
            message = "没有活动数据源。"
            self.notify("warning", message)
            return SourceReceipt(False, "source_not_found", message)
        settings = dialog.fourth_axis_drag()
        self._fourth_axis_drag[sid] = settings
        restore_original = bool(dialog.restore_original_requested())
        if not dialog.assignment_changed() and not restore_original:
            if dialog.fourth_axis_drag_changed():
                message = "扫描轴滑块停靠设置已更新。"
                self.notify("info", message)
                return SourceReceipt(True, "ok", message, source_id=sid)
            return SourceReceipt(True, "ok", "未更改轴分配。", source_id=sid)
        try:
            updated = dialog.assignment()
        except Exception as exc:
            message = f"无法应用轴分配：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        as_new_source = bool(getattr(dialog, "is_new_source_target", lambda: False)())
        automatic = None
        try:
            automatic = self._data.auto_assignment(sid)
        except Exception:
            automatic = None
        try:
            if restore_original and _assignment_matches(updated, automatic):
                receipt = self._data.reset_axes(sid, as_new_source=as_new_source)
            else:
                receipt = self._data.reassign_axes(
                    sid,
                    updated,
                    as_new_source=as_new_source,
                    restore_original_coordinates=restore_original,
                )
        except Exception as exc:
            message = f"无法应用轴分配：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        if bool(getattr(receipt, "ok", False)):
            self.notify("info", str(getattr(receipt, "message", "") or "轴分配已更新。"))
            self.notify_sources_changed()
        else:
            self.notify(
                "error",
                f"无法应用轴分配：{getattr(receipt, 'message', '') or getattr(receipt, 'code', '失败')}",
            )
        return receipt

    def _run_dialog(self, dialog: Any) -> int:
        runner = self.dialog_runner
        if runner is not None:
            return int(runner(dialog))
        return int(dialog.exec_())

    def open_axis_dialog(self, parent: Any = None, source_id: Optional[str] = None) -> Any:
        from PyQt5.QtWidgets import QDialog

        dialog = self.build_axis_dialog(source_id, parent)
        if dialog is None:
            return None
        try:
            result = self._run_dialog(dialog)
            if result == int(QDialog.Accepted):
                return self.apply_axis_dialog(dialog, source_id=source_id)
            return None
        finally:
            try:
                dialog.deleteLater()
            except Exception:
                pass

    # ------------------------------------------------------------------ 绘制比例
    def _capture_source_raw(self, source_id: str) -> Any:
        data = self._data
        if data is None:
            raise RuntimeError("数据服务已停用。")
        page_id = None
        workspace = self._workspace()
        if workspace is not None:
            try:
                pages = list(workspace.list_pages(source_id) or ())
            except Exception:
                pages = []
            if pages:
                page_id = getattr(pages[0], "page_id", None)
        if page_id:
            snapshot = data.capture_view_data(page_id=str(page_id), scope="source_raw")
        else:
            snapshot = data.capture_view_data(scope="source_raw")
        if str(getattr(snapshot, "source_id", "")) != str(source_id):
            raise ValueError("无法解析该数据源的原始数据体。")
        return snapshot

    def drawing_ratio_source(self, source_id: str) -> DrawingRatioSourceAdapter:
        data = self._data
        if data is None:
            raise RuntimeError("数据服务已停用。")
        snapshot = self._capture_source_raw(source_id)
        axes = data.list_axes(source_id)
        assignment = data.get_assignment(source_id)
        coords: Dict[str, np.ndarray] = {}
        units: Dict[str, Optional[str]] = {}
        for axis in axes or ():
            role = str(getattr(axis, "role", "") or "").upper()
            if role in ("X", "Y", "E"):
                coords[role] = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
                units[role] = str(getattr(axis, "unit", "") or "")
        for role in ("X", "Y", "E"):
            if role not in coords:
                raise ValueError(f"缺少 {role} 轴坐标。")
        sources: Dict[str, str] = {}
        for role in ("X", "Y", "E"):
            key = assignment.coord_keys.get(role) if assignment is not None else None
            sources[role] = "file" if key else "index"
        default = data.default_drawing_ratio(source_id)
        return DrawingRatioSourceAdapter(
            raw_data=np.asarray(snapshot.array),
            coords=coords,
            coord_sources=sources,
            coord_units=units,
            default_ratio=default,
        )

    def build_drawing_ratio_dialog(
        self, source_id: Optional[str] = None, parent: Any = None
    ) -> Any:
        sid = str(source_id) if source_id else self.active_source_id()
        if not sid or self._data is None:
            self.notify("warning", "请先打开数据源，再设置绘制比例。")
            return None
        try:
            source = self.drawing_ratio_source(sid)
            ratio = self._data.drawing_ratio(sid)
        except Exception as exc:
            self.notify("error", f"无法打开绘制比例设置：{exc}")
            return None
        from bandscope.builtin.data.drawing_ratio_dialog import DrawingRatioDialog

        try:
            dialog = DrawingRatioDialog(source, ratio, parent=parent)
        except Exception as exc:
            self.notify("error", f"无法打开绘制比例设置：{exc}")
            return None
        dialog.source_id = sid
        dialog.ratioCommitted.connect(lambda value, s=sid: self.apply_drawing_ratio(s, value))
        return dialog

    def apply_drawing_ratio(self, source_id: str, ratio: Any) -> SourceReceipt:
        if self._closed or self._data is None:
            return SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
        sid = str(source_id or self.active_source_id() or "")
        if not sid:
            message = "没有活动数据源。"
            self.notify("warning", message)
            return SourceReceipt(False, "source_not_found", message)
        try:
            normalized = ratio if isinstance(ratio, DrawingRatio) else DrawingRatio.from_mapping(ratio)
        except Exception as exc:
            message = f"绘制比例无效：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        try:
            if normalized.is_default():
                receipt = self._data.reset_drawing_ratio(sid)
            else:
                receipt = self._data.set_drawing_ratio(sid, normalized)
        except Exception as exc:
            message = f"无法应用绘制比例：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        if bool(getattr(receipt, "ok", False)):
            self.notify("info", str(getattr(receipt, "message", "") or "绘制比例已更新。"))
        else:
            self.notify(
                "error",
                f"无法应用绘制比例：{getattr(receipt, 'message', '') or getattr(receipt, 'code', '失败')}",
            )
        return receipt

    def apply_drawing_ratio_axis(
        self, source_id: Optional[str], axis: str, value: Any
    ) -> SourceReceipt:
        if self._closed or self._data is None:
            return SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
        sid = str(source_id or self.active_source_id() or "")
        if not sid:
            message = "没有活动数据源。"
            self.notify("warning", message)
            return SourceReceipt(False, "source_not_found", message)
        try:
            receipt = self._data.set_drawing_ratio_axis(sid, str(axis), value)
        except Exception as exc:
            message = f"无法更新绘制比例：{exc}"
            self.notify("error", message)
            return SourceReceipt(False, "invalid_params", message, source_id=sid)
        if bool(getattr(receipt, "ok", False)):
            self.notify("info", str(getattr(receipt, "message", "") or "绘制比例已更新。"))
        else:
            self.notify(
                "error",
                f"无法更新绘制比例：{getattr(receipt, 'message', '') or getattr(receipt, 'code', '失败')}",
            )
        return receipt

    def open_drawing_ratio_dialog(
        self, parent: Any = None, source_id: Optional[str] = None
    ) -> Any:
        dialog = self.build_drawing_ratio_dialog(source_id, parent)
        if dialog is None:
            return None
        try:
            self._run_dialog(dialog)
            return dialog
        finally:
            try:
                dialog.deleteLater()
            except Exception:
                pass
