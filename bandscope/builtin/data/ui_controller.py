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

import copy
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import SourceReceipt
from bandscope.core.axis_interval import AxisInterval, FourthAxisDragSettings
from bandscope.core.display_style import new_display_style, resolved_display_style
from bandscope.core.drawing_ratio import DrawingRatio, rotation_allowed

#: 视图复现文件后缀（顶栏「打开数据」识别并转交 core.persistence 载入流程）。
RECIPE_FILE_SUFFIX = ".bsview.json"
#: core.persistence 的公开外壳命令（经外壳调用，不导入持久化插件内部）。
COMMAND_LOAD_RECIPE = "builtin.persistence:load_recipe"


def is_recipe_path(path: Any) -> bool:
    """判断所选文件是否为 BandScope 视图复现文件（.bsview.json）。"""
    text = str(path or "").strip().lower()
    return bool(text) and text.endswith(RECIPE_FILE_SUFFIX)


#: 打开文件对话框过滤器。
OPEN_FILE_FILTER = (
    "数据或复现文件 (*.npz *.mat *.bsview.json);;"
    "NumPy 数据 (*.npz);;"
    "MATLAB 数据 (*.mat);;"
    "BandScope 视图复现文件 (*.bsview.json);;"
    "所有文件 (*)"
)


@dataclass(frozen=True)
class OpenSourceOutcome:
    """一次界面「打开数据」操作的结果。"""

    cancelled: bool
    path: str
    receipt: Optional[SourceReceipt] = None
    message: str = ""


@dataclass
class SourceLoadHandle:
    """一次异步「打开数据」请求的句柄（用于等待完成与判定过期）。"""

    token: int
    path: str
    cancelled: bool = False
    stale: bool = False
    outcome: Optional[OpenSourceOutcome] = None
    _done: threading.Event = field(default_factory=threading.Event, repr=False)

    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done.wait(timeout)


@dataclass
class _PendingSourceLoad:
    path: str
    display_name: Optional[str]
    activate: bool
    auto_open: bool
    dispatch: Callable[[Callable[[], None]], None]
    on_done: Optional[Callable[[OpenSourceOutcome], None]]
    handle: SourceLoadHandle
    reader_options: Dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False


@dataclass(frozen=True)
class DrawingRatioSourceAdapter:
    """把数据服务可公开取到的信息装配成 :class:`DrawingRatioDialog` 的只读数据源。"""

    raw_data: np.ndarray
    coords: Mapping[str, np.ndarray]
    coord_sources: Mapping[str, str] = field(default_factory=dict)
    coord_units: Mapping[str, Optional[str]] = field(default_factory=dict)
    default_ratio: Any = None
    display_params: Dict[str, Any] = field(default_factory=dict)
    scan_interval: Tuple[int, int] = (0, 0)
    source_name: str = ""
    has_scan: Optional[bool] = None
    home_page_id: Optional[str] = None
    data_generation: Optional[int] = None


@dataclass
class _RatioEditor:
    dialog: Any
    home_page_id: Optional[str]
    generation: Optional[int]
    axis_dialog: Any = None


def _scan_interval(params: Mapping[str, Any], coords: Optional[np.ndarray]) -> Tuple[int, int]:
    """沿用主页的单帧、闭区间、旧物理区间优先级。只在首次打开时取值。"""
    if coords is None or coords.size < 2:
        return (0, 0)
    try:
        frame = params.get("frame_index")
        if frame is not None:
            low = high = int(frame)
        elif params.get("time_range") is not None:
            low, high = (int(index) for index in params["time_range"])
        else:
            interval = AxisInterval.from_dict(params.get("time_interval"), default_axis_key="delay")
            if interval is None or interval.axis_key != "delay":
                return (0, 0)
            return interval.to_indices(coords)
    except (TypeError, ValueError, OverflowError):
        return (0, 0)
    low, high = sorted((low, high))
    last = int(coords.size) - 1
    return max(0, min(low, last)), max(0, min(high, last))


def _axis_dialog_owner(parent: Any) -> Any:
    """页面树命令只带数据源。两个对话框共用主窗口，隐藏轴分配时仍保留窗口层级。"""
    if parent is not None:
        return parent
    from PyQt5.QtWidgets import QApplication

    active = QApplication.activeWindow()
    if active is not None and active.objectName() == "BandScopeShellWindow":
        return active
    return next((
        window for window in QApplication.topLevelWidgets()
        if window.objectName() == "BandScopeShellWindow" and window.isVisible()
    ), None)


def choose_open_path(parent: Any = None, *, file_filter: Optional[str] = None) -> str:
    """弹出共享文件选择框（记住上次目录），返回所选路径；取消返回空串。"""

    from bandscope.ui.file_dialogs import RememberingFileDialog

    path, _selected_filter = RememberingFileDialog.getOpenFileName(
        parent,
        "打开数据文件",
        "",
        str(file_filter or OPEN_FILE_FILTER),
    )
    return str(path or "")


def choose_reader(readers, parent=None) -> Optional[str]:
    """只在界面线程请求用户选择；同名读取器同时展示注册标识。"""
    from PyQt5.QtWidgets import QApplication, QInputDialog

    if QApplication.instance() is None:
        return None
    labels = [f'{r["display_name"]}（{r["reader_id"]}）' for r in readers]
    selected, ok = QInputDialog.getItem(parent, "选择数据读取器", "多个读取器可以打开这个文件，请选择一个。",
                                        labels, 0, False)
    return readers[labels.index(selected)]["reader_id"] if ok and selected in labels else None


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
        canvas_provider: Optional[Callable[[], Any]] = None,
        settings_store_provider: Optional[Callable[[], Any]] = None,
        display_state_provider: Optional[Callable[[], Any]] = None,
        plugin_id: str = "builtin.data",
    ) -> None:
        self._data = data_service
        self._workspace_provider = workspace_provider
        self._shell_provider = shell_provider
        self._canvas_provider = canvas_provider
        self._settings_store_provider = settings_store_provider
        self._display_state_provider = display_state_provider
        self.plugin_id = str(plugin_id)
        self._widgets: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._fourth_axis_drag: Dict[str, Any] = {}
        self._closed = False
        self._load_lock = threading.RLock()
        self._load_sequence = 0
        self._pending_load: Optional[_PendingSourceLoad] = None
        #: source_id -> {"has_scan_axis": bool}：等待工作区登记后自动打开主页。
        self._pending_auto_open: Dict[str, Dict[str, Any]] = {}
        self._ratio_editors: Dict[str, _RatioEditor] = {}
        self.notices: List[Tuple[str, str]] = []
        self.last_notice: Optional[Tuple[str, str]] = None
        #: 离屏测试可指定交互驱动。
        self.dialog_runner: Optional[Callable[[Any], int]] = None

    # ------------------------------------------------------------------ 生命周期
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def data_service(self) -> Any:
        return self._data

    def close(self) -> None:
        with self._load_lock:
            if self._closed:
                return
            self._closed = True
            self._load_sequence += 1
            pending = self._pending_load
            self._pending_load = None
            if pending is not None:
                pending.cancelled = True
                pending.handle.stale = True
        try:
            self._widgets.clear()
        except Exception:
            pass
        self._fourth_axis_drag.clear()
        self._pending_auto_open.clear()
        for sid in list(self._ratio_editors):
            self._discard_ratio_editor(sid)
        self._data = None
        self._workspace_provider = None
        self._shell_provider = None
        self._canvas_provider = None
        self._settings_store_provider = None
        self._display_state_provider = None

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

    # ------------------------------------------------------------------ 自动打开主页（G2-001 / G3-028）
    def _on_data_source_loaded_event(self, payload: Any = None) -> None:
        self.notify_sources_changed()
        if self._closed or not isinstance(payload, Mapping):
            return
        if bool(payload.get("updated", False)):
            source_id = str(payload.get("source_id") or "").strip()
            if source_id:
                editor = self._ratio_editors.get(source_id)
                if editor is not None and payload.get("data_generation") != editor.generation:
                    self._discard_ratio_editor(source_id)
                self._sync_rotation_availability(source_id)
            return
        if not bool(payload.get("auto_open", False)):
            return
        source_id = str(payload.get("source_id") or "").strip()
        if not source_id:
            return
        has_scan = bool(payload.get("has_scan_axis", False))
        if not has_scan:
            dims = payload.get("dims") or ()
            try:
                has_scan = len(dims) >= 4
            except Exception:
                has_scan = False
        self._pending_auto_open[source_id] = {"has_scan_axis": has_scan}
        self._try_auto_open_home(source_id)

    def _on_data_source_unloaded_event(self, payload: Any = None) -> None:
        if isinstance(payload, Mapping):
            source_id = str(payload.get("source_id") or "").strip()
            if source_id:
                self._pending_auto_open.pop(source_id, None)
                self._discard_ratio_editor(source_id)
        self.notify_sources_changed()

    def _on_workspace_source_changed_event(self, payload: Any = None) -> None:
        self.notify_sources_changed()
        if self._closed:
            return
        self._apply_fourth_axis_drag_to_timeline()
        self._sync_rotation_availability()
        source_id = (
            str(payload.get("source_id") or "").strip()
            if isinstance(payload, Mapping)
            else ""
        )
        if source_id and source_id in self._pending_auto_open:
            self._try_auto_open_home(source_id)
            return
        for pending_id in list(self._pending_auto_open):
            self._try_auto_open_home(pending_id)

    def complete_pending_auto_open(self, source_id: Optional[str] = None) -> None:
        """补完尚未落地的自动主页（如 activate=False 不触发 workspace.source_changed）。"""
        if self._closed:
            return
        if source_id is not None:
            sid = str(source_id).strip()
            if sid in self._pending_auto_open:
                self._try_auto_open_home(sid)
            return
        for pending_id in list(self._pending_auto_open):
            self._try_auto_open_home(pending_id)

    @staticmethod
    def _workspace_source_record(workspace: Any, source_id: str) -> Any:
        try:
            records = list(workspace.list_sources() or ())
        except Exception:
            return None
        for record in records:
            if str(getattr(record, "source_id", "") or "") == source_id:
                return record
        return None

    def _try_auto_open_home(self, source_id: str) -> Any:
        """按 1.x 规则自动打开新数据源主页。

        * 标题对齐工作区去重后的源名（``SourceRecord.display_name``）；
        * 4D 扫描数据主页参数 ``{"frame_index": 0}``，静态 3D 不带 ``frame_index``；
        * 工作区已在激活新数据源时收起旧源网格。用 ``open_view=False`` 激活主页，
          在新源网格里建立首格；重复通知时复用已有主页；
        * 检查 :class:`WorkspaceReceipt`，失败（含资源不足 ``view_limit``）必须提示。
        """
        if self._closed:
            return None
        meta = self._pending_auto_open.get(source_id)
        if meta is None:
            return None
        workspace = self._workspace()
        if workspace is None:
            return None
        source = self._workspace_source_record(workspace, source_id)
        if source is None:
            # 工作区尚未完成 register_source：保留待办，等 workspace.source_changed 再触发。
            return None
        self._pending_auto_open.pop(source_id, None)
        title = str(getattr(source, "display_name", "") or "").strip() or "原始视图"
        is_active = bool(getattr(source, "is_active", True))
        try:
            existing_pages = list(workspace.list_pages(source_id) or ())
        except Exception:
            existing_pages = []
        home = None
        for page in existing_pages:
            if (
                str(getattr(page, "page_kind", "") or "") == "builtin:home"
                and getattr(page, "parent_page_id", None) is None
            ):
                home = page
                break
        try:
            if home is not None:
                if not is_active:
                    return None
                # 已有该源主页（重试或已被创建）：复用已有视图/切回该页，不叠新视图。
                receipt = workspace.activate_page(str(getattr(home, "page_id", "")))
            elif existing_pages:
                return None
            else:
                params = {"frame_index": 0} if bool(meta.get("has_scan_axis")) else {}
                receipt = workspace.create_page(
                    "builtin:home",
                    source_id=source_id,
                    params=params,
                    title=title,
                    open_view=False,
                    activate=is_active,
                )
        except Exception as exc:
            self.notify("error", f"无法自动打开数据源主页：{exc}")
            return None
        if not bool(getattr(receipt, "ok", False)):
            code = str(getattr(receipt, "code", "") or "")
            message = str(getattr(receipt, "message", "") or "").strip()
            if code == "view_limit":
                self.notify(
                    "warning",
                    message
                    or "当前资源不足，数据源主页已登记到页面树。释放资源后可从页面树打开。",
                )
            else:
                self.notify("error", f"无法自动打开数据源主页：{message or code or '未知错误'}")
        return receipt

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

    def _canvas(self) -> Any:
        provider = self._canvas_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    def _settings_store(self) -> Any:
        provider = self._settings_store_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    def _display_state(self) -> Any:
        provider = self._display_state_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    # ------------------------------------------------------------------ 数据源级辅助（G2-011 / G2-024）
    def _source_view_ids(self, source_id: str) -> List[str]:
        """该数据源当前挂载的全部视图 ID（工作区视图记录 → 画布已挂载视图交集）。"""
        sid = str(source_id or "")
        if not sid:
            return []
        workspace = self._workspace()
        views: List[str] = []
        records: List[Any] = []
        if workspace is not None:
            try:
                records = list(workspace.list_views() or ())
            except Exception:
                records = []
            page_source: Dict[str, Optional[str]] = {}
            for record in records:
                view_id = str(getattr(record, "view_id", "") or "")
                if not view_id:
                    continue
                owner = getattr(record, "source_id", None)
                page_id = getattr(record, "page_id", None)
                if not owner and page_id:
                    if str(page_id) not in page_source:
                        try:
                            page = workspace.get_page(str(page_id))
                        except Exception:
                            page = None
                        page_source[str(page_id)] = (
                            str(getattr(page, "source_id", "") or "") or None
                            if page is not None
                            else None
                        )
                    owner = page_source.get(str(page_id))
                if str(owner or "") == sid:
                    views.append(view_id)
        canvas = self._canvas()
        if canvas is not None:
            try:
                attached = {str(item) for item in (canvas.attached_views() or ())}
            except Exception:
                attached = set()
            if attached:
                if views:
                    views = [view_id for view_id in views if view_id in attached]
                elif not records:
                    views = sorted(attached)
        return views

    def _apply_fourth_axis_drag_to_timeline(self, source_id: Optional[str] = None) -> None:
        """把当前源保存的扫描轴滑块停靠设置应用到显示控件的时间轴（G2-011）。"""
        sid = str(source_id or self.active_source_id() or "")
        if not sid or self._data is None:
            return
        getter = getattr(self._data, "fourth_axis_drag", None)
        try:
            settings = getter(sid) if callable(getter) else self._fourth_axis_drag.get(sid)
        except Exception:
            settings = self._fourth_axis_drag.get(sid)
        if settings is None:
            settings = FourthAxisDragSettings()
        state = self._display_state()
        bars: List[Any] = []
        if state is not None:
            try:
                bars = list(state.registered_bars("time") or ())
            except Exception:
                bars = []
        for bar in bars:
            controller = getattr(bar, "time_controller", None)
            setter = getattr(controller, "set_fourth_axis_drag", None)
            if callable(setter):
                try:
                    setter(settings)
                except Exception:
                    continue

    def _sync_rotation_availability(self, source_id: Optional[str] = None) -> None:
        """按 `rotation_allowed` 同步旋转工具禁用状态与 1.x 提示（G2-024）。"""
        # 非模态编辑器可以提交后台数据源；全局旋转工具只反映当前数据源。
        sid = self.active_source_id()
        if not sid or self._data is None or (source_id and source_id != sid):
            return
        allowed = True
        try:
            assignment = self._data.get_assignment(sid)
            units = dict(getattr(assignment, "coord_units", {}) or {})
            ratio = self._data.drawing_ratio(sid)
            allowed = bool(rotation_allowed(units, ratio))
        except Exception:
            allowed = True
        reason = (
            "Z 轴旋转"
            if allowed
            else "X 与 Y 的单位不同，或两者被拉成不同绘制比例：旋转后的图形会变形，已禁用。"
        )
        app = None
        try:
            from PyQt5.QtWidgets import QApplication

            app = QApplication.instance()
        except Exception:
            app = None
        if app is None:
            return
        try:
            widgets = list(app.allWidgets())
        except Exception:
            widgets = []
        for widget in widgets:
            try:
                if str(widget.objectName()) != "display_tool_rotation":
                    continue
                widget.setEnabled(allowed)
                toggle = getattr(widget, "toggle_button", None)
                if toggle is not None:
                    toggle.setEnabled(allowed)
                    toggle.setToolTip(reason)
                panel = getattr(widget, "panel", None)
                if panel is not None:
                    panel.setEnabled(allowed)
            except Exception:
                continue

    def drawing_ratio_changed(self, source_id: str) -> None:
        """刷新该源所有画布及旋转可用性，供对话框和项目恢复共用。"""
        self._sync_rotation_availability(source_id)
        canvas = self._canvas()
        if canvas is None:
            return
        # 新网格生效后由各自的画布按比例调整镜头，刷新前不能重置用户视角。
        for view_id in self._source_view_ids(source_id):
            request = getattr(canvas, "request_refresh", None)
            if callable(request):
                try:
                    request(
                        view_id,
                        cause="drawing_ratio",
                        quality="exact",
                        source_id=str(source_id),
                    )
                    continue
                except Exception:
                    pass
            refresh = getattr(canvas, "refresh_view", None)
            if callable(refresh):
                try:
                    refresh(view_id)
                except Exception:
                    pass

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
        auto_open: bool = True,
        reader_id: Optional[str] = None,
        dataset_keys=None,
        reader_params=None,
    ) -> SourceReceipt:
        if self._closed:
            return SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
        shell = self._shell()
        if shell is None:
            return SourceReceipt(False, "shell_unavailable", "外壳服务不可用，无法执行加载命令。")
        from bandscope.builtin.data.entry import COMMAND_LOAD_SOURCE

        kwargs: Dict[str, Any] = {
            "path": str(path),
            "activate": bool(activate),
            "auto_open": bool(auto_open),
        }
        if display_name is not None:
            kwargs["display_name"] = display_name
        if reader_id is not None:
            kwargs["reader_id"] = reader_id
        if dataset_keys is not None:
            kwargs["dataset_keys"] = dataset_keys
        if reader_params is not None:
            kwargs["reader_params"] = reader_params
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
        if outcome.ok or getattr(outcome, "partial", False):
            self.notify_sources_changed()
            if bool(auto_open):
                self.complete_pending_auto_open(outcome.source_id)
        return outcome

    # ------------------------------------------------------------------ 打开数据（异步：读盘/解析在工作线程）
    def _cancel_pending_locked(self) -> Optional[_PendingSourceLoad]:
        pending = self._pending_load
        self._pending_load = None
        if pending is not None:
            pending.cancelled = True
            pending.handle.stale = True
        return pending

    def cancel_pending_load(self, *, notify: bool = True) -> bool:
        """取消当前尚未完成的异步加载；迟到的结果在回到界面线程时被丢弃。"""
        with self._load_lock:
            self._load_sequence += 1
            pending = self._cancel_pending_locked()
        if pending is not None and notify and not self._closed:
            self.notify("info", "已取消加载数据源。")
        return pending is not None

    @staticmethod
    def _complete_handle(handle: SourceLoadHandle, outcome: OpenSourceOutcome) -> None:
        handle.outcome = outcome
        handle._done.set()

    @staticmethod
    def _invoke_done(
        callback: Optional[Callable[[OpenSourceOutcome], None]],
        outcome: OpenSourceOutcome,
    ) -> None:
        if callback is None:
            return
        try:
            callback(outcome)
        except Exception:
            pass

    def begin_open_source_file(
        self,
        path: str,
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
        auto_open: bool = True,
        reader_id: Optional[str] = None,
        dataset_keys=None,
        reader_params=None,
        dispatch: Optional[Callable[[Callable[[], None]], None]] = None,
        on_done: Optional[Callable[[OpenSourceOutcome], None]] = None,
    ) -> SourceLoadHandle:
        """异步打开数据文件。

        读盘、解压与轴推理在工作线程完成；登记数据源、发布事件、建页与首帧渲染
        通过 dispatch 回到界面线程执行。新请求、取消或界面层关闭后，旧请求的
        迟到结果只清理临时文件，不再登记数据源。未提供 dispatch 时退化为
        同步语义（与 open_source_file 相同）。
        """
        text = str(path or "").strip()
        with self._load_lock:
            self._load_sequence += 1
            token = self._load_sequence
            self._cancel_pending_locked()
        if not text:
            message = "已取消选择数据文件。"
            self.notify("info", message)
            outcome = OpenSourceOutcome(cancelled=True, path="", receipt=None, message=message)
            handle = SourceLoadHandle(token=token, path="")
            self._complete_handle(handle, outcome)
            self._invoke_done(on_done, outcome)
            return handle
        if self._closed or self._data is None:
            receipt = SourceReceipt(False, "stale_instance", "数据插件界面层已停用。")
            message = "无法加载数据源：数据插件界面层已停用。"
            self.notify("error", message)
            outcome = OpenSourceOutcome(cancelled=False, path=text, receipt=receipt, message=message)
            handle = SourceLoadHandle(token=token, path=text)
            self._complete_handle(handle, outcome)
            self._invoke_done(on_done, outcome)
            return handle
        if is_recipe_path(text):
            outcome = self._open_recipe_file(text)
            handle = SourceLoadHandle(token=token, path=text)
            self._complete_handle(handle, outcome)
            self._invoke_done(on_done, outcome)
            return handle
        reader_options = {
            "reader_id": reader_id, "dataset_keys": copy.deepcopy(dataset_keys),
            "reader_params": copy.deepcopy(reader_params),
        }
        if dispatch is None:
            outcome = self.open_source_file(None, text, display_name=display_name, activate=activate,
                                            auto_open=auto_open, **reader_options)
            handle = SourceLoadHandle(token=token, path=text)
            self._complete_handle(handle, outcome)
            self._invoke_done(on_done, outcome)
            return handle
        handle = SourceLoadHandle(token=token, path=text)
        request = _PendingSourceLoad(
            path=text,
            display_name=display_name,
            activate=bool(activate),
            auto_open=bool(auto_open),
            dispatch=dispatch,
            on_done=on_done,
            handle=handle,
            reader_options=reader_options,
        )
        with self._load_lock:
            self._pending_load = request
        self._start_source_worker(request)
        return handle

    def _start_source_worker(self, request: _PendingSourceLoad) -> None:
        worker = threading.Thread(
            target=self._run_source_load,
            args=(request,),
            name="bandscope-data-load",
            daemon=True,
        )
        try:
            worker.start()
        except Exception as exc:
            with self._load_lock:
                if self._pending_load is request:
                    self._pending_load = None
            receipt = SourceReceipt(False, "invalid_params", f"无法启动加载线程：{exc}")
            message = f"无法加载数据源：{exc}"
            self.notify("error", message)
            outcome = OpenSourceOutcome(
                cancelled=False, path=request.path, receipt=receipt, message=message
            )
            self._complete_handle(request.handle, outcome)
            self._invoke_done(request.on_done, outcome)

    def _run_source_load(self, request: _PendingSourceLoad) -> None:
        """工作线程主体：只做可独立计算的读盘/解析，不触碰 Qt 与注册状态。"""
        data = self._data
        prepared = None
        error = None
        try:
            if data is None:
                error = SourceReceipt(False, "stale_instance", "数据服务已停用。")
            else:
                prepared, error = data.prepare_source(request.path, cancel=request, **request.reader_options)
        except Exception as exc:
            prepared = None
            error = SourceReceipt(False, "input_unavailable", f"加载数据文件失败：{exc}")
        delivered = False
        try:
            request.dispatch(lambda: self._finish_source_load(request, prepared, error, data))
            delivered = True
        except Exception:
            delivered = False
        if not delivered:
            self._discard_source_load(request, prepared, data)

    def _discard_source_load(
        self,
        request: _PendingSourceLoad,
        prepared: Any,
        data: Any,
    ) -> None:
        if prepared is not None and data is not None:
            try:
                data.discard_prepared_source(prepared)
            except Exception:
                pass
        with self._load_lock:
            if self._pending_load is request:
                self._pending_load = None
        handle = request.handle
        handle.cancelled = True
        handle.stale = True
        if not handle.done():
            self._complete_handle(
                handle,
                OpenSourceOutcome(
                    cancelled=True,
                    path=request.path,
                    receipt=None,
                    message="加载已取消或已过期。",
                ),
            )

    def _finish_source_load(
        self,
        request: _PendingSourceLoad,
        prepared: Any,
        error: Optional[SourceReceipt],
        data: Any = None,
    ) -> None:
        """界面线程续体：校验请求仍然有效后登记数据源并发布加载事件。"""
        readers = getattr(error, "readers", ())
        with self._load_lock:
            current = self._pending_load is request
            stale = (
                (not current)
                or request.cancelled
                or self._closed
                or request.handle.stale
            )
            if current and not readers:
                self._pending_load = None
        if stale:
            self._discard_source_load(request, prepared, data if data is not None else self._data)
            return
        if readers:
            reader_id = choose_reader(readers)
            # 模态选择期间可能已切换文件或停用插件；此处不能重新激活过期任务。
            with self._load_lock:
                stale = self._pending_load is not request or request.cancelled or self._closed
                if not stale and not reader_id:
                    self._pending_load = None
            if stale:
                self._discard_source_load(request, prepared, data)
            elif not reader_id:
                request.handle.cancelled = True
                outcome = OpenSourceOutcome(True, request.path, message="已取消选择数据读取器。")
                self._complete_handle(request.handle, outcome)
                self._invoke_done(request.on_done, outcome)
            else:
                request.reader_options["reader_id"] = reader_id
                self._start_source_worker(request)
            return
        if data is None:
            data = self._data
        if data is None:
            receipt = SourceReceipt(False, "stale_instance", "数据服务已停用。")
        elif error is not None:
            receipt = error
        elif prepared is None:
            receipt = SourceReceipt(False, "input_unavailable", "加载数据文件失败：未生成有效数据源。")
        else:
            try:
                receipt = data.commit_prepared_source(
                    prepared,
                    display_name=request.display_name,
                    activate=request.activate,
                    auto_open=request.auto_open,
                )
            except Exception as exc:
                try:
                    data.discard_prepared_source(prepared)
                except Exception:
                    pass
                receipt = SourceReceipt(False, "invalid_result", f"登记数据源失败：{exc}")
        if receipt.ok or getattr(receipt, "partial", False):
            message = receipt.message or "数据源已加载。"
            self.notify("info" if receipt.ok else "warning", message)
            self.notify_sources_changed()
            if bool(request.auto_open) and receipt.source_id:
                self.complete_pending_auto_open(receipt.source_id)
        else:
            message = f"无法加载数据源：{receipt.message or receipt.code}"
            self.notify("error", message)
        outcome = OpenSourceOutcome(
            cancelled=False, path=request.path, receipt=receipt, message=message
        )
        self._complete_handle(request.handle, outcome)
        self._invoke_done(request.on_done, outcome)

    def open_source_file(
        self,
        _parent: Any = None,
        path: Optional[str] = None,
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
        auto_open: bool = True,
        reader_id: Optional[str] = None,
        dataset_keys=None,
        reader_params=None,
    ) -> OpenSourceOutcome:
        text = str(path or "").strip()
        if not text:
            message = "已取消选择数据文件。"
            self.notify("info", message)
            return OpenSourceOutcome(cancelled=True, path="", receipt=None, message=message)
        if is_recipe_path(text):
            return self._open_recipe_file(text)
        receipt = self.load_source_via_command(
            text, display_name=display_name, activate=activate, auto_open=auto_open,
            reader_id=reader_id, dataset_keys=dataset_keys, reader_params=reader_params,
        )
        if getattr(receipt, "readers", ()):
            selected = choose_reader(receipt.readers, _parent)
            if not selected:
                return OpenSourceOutcome(True, text, message="已取消选择数据读取器。")
            receipt = self.load_source_via_command(
                text, display_name=display_name, activate=activate, auto_open=auto_open,
                reader_id=selected, dataset_keys=dataset_keys, reader_params=reader_params,
            )
        if receipt.ok or getattr(receipt, "partial", False):
            message = receipt.message or "数据源已加载。"
            self.notify("info" if receipt.ok else "warning", message)
        else:
            message = f"无法加载数据源：{receipt.message or receipt.code}"
            self.notify("error", message)
        return OpenSourceOutcome(
            cancelled=False, path=text, receipt=receipt, message=message
        )

    # ------------------------------------------------------------------ 打开复现文件（G2-005）
    def _load_recipe_via_command(self, path: str) -> SourceReceipt:
        """把 .bsview.json 经外壳公开命令交给 builtin.persistence 载入流程。"""
        text = str(path or "").strip()
        shell = self._shell()
        if shell is None:
            return SourceReceipt(False, "shell_unavailable", "外壳服务不可用，无法载入视图复现文件。")
        try:
            command_receipt = shell.execute_command(COMMAND_LOAD_RECIPE, source_path=text)
        except Exception as exc:
            return SourceReceipt(False, "command_failed", f"载入视图复现命令执行失败：{exc}")
        if not bool(getattr(command_receipt, "ok", False)):
            code = str(getattr(command_receipt, "code", "") or "command_failed")
            message = str(getattr(command_receipt, "message", "") or "").strip()
            if code == "unknown_command":
                message = "载入视图复现命令不可用：持久化插件可能尚未激活。"
            elif not message:
                message = "载入视图复现命令未成功执行。"
            return SourceReceipt(False, code, message)
        result = getattr(command_receipt, "result", None)
        if result is None:
            return SourceReceipt(False, "invalid_result", "载入视图复现命令未返回回执。")
        return SourceReceipt(
            bool(getattr(result, "ok", False)),
            str(getattr(result, "code", "") or ("ok" if bool(getattr(result, "ok", False)) else "failed")),
            str(getattr(result, "message", "") or ""),
            source_id=None,
            file_path=text,
        )

    def _open_recipe_file(self, path: str) -> OpenSourceOutcome:
        text = str(path or "").strip()
        receipt = self._load_recipe_via_command(text)
        if receipt.ok:
            message = receipt.message or "视图复现文件已载入。"
            level = "warning" if "占位" in message and "0 个" not in message else "info"
            self.notify(level, message)
            self.notify_sources_changed()
        else:
            message = f"无法载入视图复现文件：{receipt.message or receipt.code}"
            self.notify("error", message)
        return OpenSourceOutcome(cancelled=False, path=text, receipt=receipt, message=message)

    def open_file_filter(self) -> str:
        """动态拼装打开对话框过滤器，自动包含所有可用外部数据读取器与视图复现文件。"""
        data = self._data
        getter = getattr(data, "file_dialog_filters", None) if data is not None else None
        if not callable(getter):
            return OPEN_FILE_FILTER
        try:
            raw = str(getter() or "").strip()
        except Exception:
            return OPEN_FILE_FILTER
        if not raw:
            return OPEN_FILE_FILTER
        if "*.bsview.json" in raw:
            return raw
        parts = [p for p in raw.split(";;") if p]
        if parts and parts[0].endswith(")"):
            parts[0] = parts[0][:-1] + " *.bsview.json)"
        insert_at = len(parts) - 1 if parts and "(*" in parts[-1] else len(parts)
        parts.insert(insert_at, "BandScope 视图复现文件 (*.bsview.json)")
        return ";;".join(parts)

    def pick_and_open_source(
        self,
        parent: Any = None,
        *,
        picker: Optional[Callable[[Any], str]] = None,
    ) -> OpenSourceOutcome:
        if picker is not None:
            chooser = picker
        else:
            flt = self.open_file_filter()
            chooser = lambda p: choose_open_path(p, file_filter=flt)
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
        candidate_units = None
        automatic_candidates = None
        automatic_candidate_units = None
        try:
            units_getter = getattr(self._data, "coordinate_candidate_units", None)
            if callable(units_getter):
                candidate_units = units_getter(sid)
            original_getter = getattr(self._data, "original_coordinate_candidates", None)
            if callable(original_getter):
                automatic_candidates = original_getter(sid)
            original_units_getter = getattr(self._data, "original_coordinate_candidate_units", None)
            if callable(original_units_getter):
                automatic_candidate_units = original_units_getter(sid)
        except Exception:
            pass
        fourth_axis_drag = None
        try:
            drag_getter = getattr(self._data, "fourth_axis_drag", None)
            if callable(drag_getter):
                fourth_axis_drag = drag_getter(sid)
        except Exception:
            fourth_axis_drag = None
        if fourth_axis_drag is None:
            fourth_axis_drag = self._fourth_axis_drag.get(sid)
        from bandscope.builtin.data.axis_assignment_dialog import AxisAssignmentDialog

        parent = _axis_dialog_owner(parent)
        as_new_source = self._source_has_analysis(sid)
        dialog = AxisAssignmentDialog(
            assignment,
            automatic,
            candidates,
            candidate_units=candidate_units,
            automatic_candidates=automatic_candidates,
            automatic_candidate_units=automatic_candidate_units,
            fourth_axis_drag=fourth_axis_drag,
            as_new_source=as_new_source,
            parent=parent,
        )
        dialog.source_id = sid
        dialog.setWindowTitle(f"{dialog.windowTitle()} · {self._source_display_name(sid)}")
        dialog.drawing_ratio_requested.connect(
            lambda: self.open_drawing_ratio_dialog(parent, source_id=sid, axis_dialog=dialog)
        )
        return dialog

    def _persist_fourth_axis_drag(self) -> None:
        store = self._settings_store()
        snapshot_getter = getattr(self._data, "fourth_axis_drag_snapshot", None)
        if store is None or not callable(snapshot_getter):
            return
        try:
            store.set("fourth_axis_drag", dict(snapshot_getter()))
        except Exception:
            pass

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
        setter = getattr(self._data, "set_fourth_axis_drag", None)
        if callable(setter):
            try:
                setter(sid, settings)
            except Exception:
                self._fourth_axis_drag[sid] = settings
        else:
            self._fourth_axis_drag[sid] = settings
        self._persist_fourth_axis_drag()
        restore_original = bool(dialog.restore_original_requested())
        if not dialog.assignment_changed() and not restore_original:
            if dialog.fourth_axis_drag_changed():
                message = "扫描轴滑块停靠设置已更新。"
                self.notify("info", message)
                if str(self.active_source_id() or "") == sid:
                    self._apply_fourth_axis_drag_to_timeline(sid)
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
            message = str(getattr(receipt, "message", "") or "轴分配已更新。")
            self.notify("warning" if "清除" in message else "info", message)
            self.notify_sources_changed()
            if not as_new_source and str(getattr(receipt, "source_id", "") or "") == sid:
                canvas = self._canvas()
                for view_id in self._source_view_ids(sid):
                    request = getattr(canvas, "request_refresh", None) if canvas is not None else None
                    if callable(request):
                        try:
                            request(
                                view_id,
                                cause="axis_assignment",
                                quality="exact",
                                source_id=sid,
                            )
                        except Exception:
                            pass
                self._sync_rotation_availability(sid)
                if str(self.active_source_id() or "") == sid:
                    self._apply_fourth_axis_drag_to_timeline(sid)
        else:
            self.notify(
                "error",
                f"无法应用轴分配：{getattr(receipt, 'message', '') or getattr(receipt, 'code', '失败')}",
            )
        return receipt

    def open_axis_dialog(self, parent: Any = None, source_id: Optional[str] = None) -> Any:
        from PyQt5.QtCore import QEventLoop
        from PyQt5.QtWidgets import QDialog

        sid = str(source_id or self.active_source_id() or "")
        if sid in self._ratio_editors:
            self.open_drawing_ratio_dialog(parent, source_id=sid)
            return None
        dialog = self.build_axis_dialog(sid, parent)
        if dialog is None:
            return None
        try:
            if self.dialog_runner is not None:
                result = int(self.dialog_runner(dialog))
                if result == int(QDialog.Accepted):
                    return self.apply_axis_dialog(dialog, source_id=sid)
                return None
            # QDialog.exec_ 在临时隐藏时就会返回。只等真正的 finished，保留
            # 同步命令回执。若用户已打开另一源的窗口，外层事件循环可能较晚
            # 才返回，轴调整仍须在用户按确认的那一刻提交。
            loop = QEventLoop()
            receipt = None

            def finish(result):
                nonlocal receipt
                try:
                    if result == int(QDialog.Accepted):
                        receipt = self.apply_axis_dialog(dialog, source_id=sid)
                except Exception as exc:
                    self.notify("error", f"无法应用轴分配：{exc}")
                finally:
                    loop.quit()

            dialog.finished.connect(finish)
            dialog.destroyed.connect(loop.quit)
            dialog.show()
            loop.exec_()
            return receipt
        finally:
            try:
                dialog.deleteLater()
            except Exception:
                pass

    # ------------------------------------------------------------------ 绘制比例
    def _source_display_name(self, source_id: str) -> str:
        return next(
            (item.display_name for item in self.list_source_items() if item.source_id == source_id),
            source_id,
        )

    def _source_home(self, source_id: str) -> Any:
        """原始主页不随视口、焦点、页面改名或同名副本移动。"""
        workspace = self._workspace()
        if workspace is None:
            return None
        fallback = None
        for page in workspace.list_pages(source_id):
            if page.source_id != source_id or page.page_kind != "builtin:home" or page.parent_page_id:
                continue
            if page.provenance.get("root_page"):
                return page
            if fallback is None:
                fallback = page
        return fallback

    @staticmethod
    def _ratio_display_params(page: Any) -> Dict[str, Any]:
        # 按主页合并后的参数取值，不能使用当前视口或显示卡片上的临时编辑目标。
        from bandscope.rendering.color_mapping import DEFAULT_COLORMAP

        raw = page.provenance.get("params") if page is not None else None
        params = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}
        style = params.get("display_style")
        params["display_style"] = (
            resolved_display_style(dict(style)) if isinstance(style, Mapping) else new_display_style()
        )
        params["colormap"] = str(params.get("colormap") or DEFAULT_COLORMAP)
        return params

    def _on_ratio_page_updated(self, payload: Mapping[str, Any]) -> None:
        editor = self._ratio_editors.get(str(payload.get("source_id") or ""))
        if editor is None or not editor.home_page_id or payload.get("page_id") != editor.home_page_id:
            return
        changes = payload.get("params")
        if isinstance(changes, Mapping) and not changes.keys() & {
            "colormap", "colormap_snapshot", "display_style", "local_enhancement",
            "display_smoothing", "e_flipped",
        }:
            return
        page = payload.get("page")
        if page is None:
            workspace = self._workspace()
            page = workspace.get_page(editor.home_page_id) if workspace is not None else None
        if page is not None:
            editor.dialog.set_display_style(self._ratio_display_params(page))

    def _on_ratio_page_deleted(self, payload: Mapping[str, Any]) -> None:
        sid = str(payload.get("source_id") or "")
        editor = self._ratio_editors.get(sid)
        if editor is not None and editor.home_page_id == payload.get("page_id"):
            self._discard_ratio_editor(sid)

    def drawing_ratio_source(self, source_id: str) -> DrawingRatioSourceAdapter:
        data = self._data
        if data is None:
            raise RuntimeError("数据服务已停用。")
        home = self._source_home(source_id)
        page_id = home.page_id if home is not None else None
        snapshot = data.capture_view_data(page_id=page_id, scope="source_raw")
        if str(getattr(snapshot, "source_id", "")) != str(source_id):
            raise ValueError("无法解析该数据源的原始数据体。")
        params = self._ratio_display_params(home)
        axes = data.list_axes(source_id)
        assignment = data.get_assignment(source_id)
        coords: Dict[str, np.ndarray] = {}
        units: Dict[str, Optional[str]] = {}
        for axis in axes or ():
            role = str(getattr(axis, "role", "") or "").upper()
            if role in ("X", "Y", "E", "T"):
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
            display_params=params,
            scan_interval=_scan_interval(params, coords.get("T")),
            source_name=self._source_display_name(source_id),
            has_scan=bool(snapshot.metadata.get("has_scan_axis", "T" in coords)),
            home_page_id=page_id,
            data_generation=snapshot.data_generation,
        )

    def build_drawing_ratio_dialog(
        self, source_id: Optional[str] = None, parent: Any = None
    ) -> Any:
        sid = str(source_id) if source_id else self.active_source_id()
        if not sid or self._data is None:
            self.notify("warning", "请先打开数据源，再设置绘制比例。")
            return None
        existing = self._ratio_editors.get(sid)
        if existing is not None:
            return existing.dialog
        try:
            source = self.drawing_ratio_source(sid)
            ratio = self._data.drawing_ratio(sid)
        except Exception as exc:
            self.notify("error", f"无法打开绘制比例设置：{exc}")
            return None
        from PyQt5 import sip
        from bandscope.builtin.data.drawing_ratio_dialog import DrawingRatioDialog

        try:
            dialog = DrawingRatioDialog(source, ratio, parent=_axis_dialog_owner(parent))
        except Exception as exc:
            self.notify("error", f"无法打开绘制比例设置：{exc}")
            return None
        dialog.source_id = sid
        editor = _RatioEditor(dialog, source.home_page_id, source.data_generation)
        self._ratio_editors[sid] = editor
        reference = weakref.ref(editor)

        def commit(value: DrawingRatio) -> None:
            current = self._ratio_editors.get(sid)
            if self._closed or current is None or current is not reference():
                return
            if not self._data.is_generation_current(current.generation):
                self.notify("warning", "数据源已更新，请重新打开绘制比例。")
                return
            self.apply_drawing_ratio(sid, value)

        def release(*_args: Any) -> None:
            current = self._ratio_editors.get(sid)
            if current is None or current is not reference():
                return
            self._ratio_editors.pop(sid)
            # 主窗口销毁时，作为同级子窗口的轴分配可能已被 Qt 释放。
            if current.axis_dialog is not None and not sip.isdeleted(current.axis_dialog):
                current.axis_dialog.show()
                current.axis_dialog.raise_()
                current.axis_dialog.activateWindow()

        dialog.ratioCommitted.connect(commit)
        dialog.finished.connect(release)
        dialog.finished.connect(dialog.deleteLater)
        dialog.destroyed.connect(release)
        return dialog

    def _discard_ratio_editor(self, sid: str) -> None:
        """先撤销提交资格，再关窗。旧代次的轴分配草稿也不能重新显示。"""
        editor = self._ratio_editors.pop(sid, None)
        if editor is None:
            return
        editor.dialog.reject()
        if editor.axis_dialog is not None:
            editor.axis_dialog.reject()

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
            self.drawing_ratio_changed(sid)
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
            self.drawing_ratio_changed(sid)
        else:
            self.notify(
                "error",
                f"无法更新绘制比例：{getattr(receipt, 'message', '') or getattr(receipt, 'code', '失败')}",
            )
        return receipt

    def open_drawing_ratio_dialog(
        self, parent: Any = None, source_id: Optional[str] = None, *, axis_dialog: Any = None
    ) -> Any:
        dialog = self.build_drawing_ratio_dialog(source_id, parent)
        if dialog is None:
            return None
        editor = self._ratio_editors[dialog.source_id]
        if axis_dialog is not None and axis_dialog.isVisible():
            editor.axis_dialog = axis_dialog
            axis_dialog.hide()
        if self.dialog_runner is not None:
            try:
                self.dialog_runner(dialog)
            finally:
                if self._ratio_editors.get(dialog.source_id) is editor:
                    dialog.reject()
        else:
            if dialog.isMinimized():
                dialog.showNormal()
            else:
                dialog.show()
            dialog.raise_()
            dialog.activateWindow()
        return dialog
