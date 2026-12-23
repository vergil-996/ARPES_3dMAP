"""数据源界面控件：打开数据按钮、轴分配/绘制比例入口。

控件不持有数据模型；全部操作委托给 :class:`bandscope.builtin.data.ui_controller.DataUiController`。
"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtCore import QObject, QSize, Qt, pyqtSignal
from PyQt5.QtWidgets import QPushButton

import bandscope.ui.theme as theme


class _UiDispatch(QObject):
    """把工作线程的完成回调排队投递到按钮所在的界面线程。"""

    _posted = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._posted.connect(self._deliver, Qt.QueuedConnection)

    def _deliver(self, callback) -> None:
        try:
            callback()
        except RuntimeError:
            pass

    def __call__(self, callback) -> None:
        self._posted.emit(callback)


class OpenDataButton(QPushButton):
    """顶栏 ``anchor:tb.open_data``：选择 NPZ / MAT 文件并经外壳命令加载（1.x 安静图标按钮）。"""

    def __init__(self, parent=None, controller: Optional[Any] = None):
        super().__init__("打开数据", parent)
        self.setObjectName("data_open_button")
        self.setAccessibleName("打开数据文件")
        self.setToolTip("打开 NPZ 或 MAT 数据文件 (Ctrl+O)")
        self.setFixedHeight(32)
        self.setMinimumWidth(96)
        self.setFlat(True)
        self.setCursor(Qt.PointingHandCursor)
        theme.set_button_icon(self, "ic_fluent_folder_open_regular", 16)
        self.setIconSize(QSize(16, 16))
        self.apply_theme()
        self._controller = controller
        self.file_picker = None
        self.last_outcome = None
        self._dispatch = _UiDispatch(self)
        self._loading = False
        self._loading_path = ""
        self._load_handle = None
        self.clicked.connect(self._on_clicked)
        if controller is not None:
            controller.register_widget(self)
            self.refresh_sources()
        else:
            self.setEnabled(False)
            self.setToolTip("数据插件尚未激活")

    def apply_theme(self) -> None:
        theme.set_stylesheet_if_changed(
            self,
            f"QPushButton#data_open_button {{ background: transparent; color: {theme._qss_color('TEXT_1')};"
            " border: none; border-radius: 6px; padding: 0 10px; font-weight: 500; }"
            f"QPushButton#data_open_button:hover {{ background-color: {theme._qss_color('BG_4')}; }}",
        )

    def refresh_sources(self) -> None:
        if self._controller is None or getattr(self._controller, "closed", False):
            self.setEnabled(False)
            return
        self.setEnabled(True)

    def _choose_path(self) -> str:
        chooser = self.file_picker
        if chooser is not None:
            return str(chooser(self) or "")
        from bandscope.builtin.data.ui_controller import choose_open_path

        flt = None
        if self._controller is not None and hasattr(self._controller, "open_file_filter"):
            try:
                flt = self._controller.open_file_filter()
            except Exception:
                flt = None
        return choose_open_path(self, file_filter=flt)

    @property
    def is_loading(self) -> bool:
        return bool(self._loading)

    @property
    def last_load_handle(self):
        return self._load_handle

    def _on_clicked(self, _checked: bool = False) -> None:
        controller = self._controller
        if controller is None:
            return
        try:
            path = self._choose_path()
        except Exception as exc:
            controller.notify("error", f"打开数据文件失败：{exc}")
            return
        self._begin_load(controller, path)

    def _begin_load(self, controller: Any, path: str) -> None:
        """点击后立即返回：读盘与解析在后台线程，登记/建页/首帧回到界面线程。"""

        def _on_done(outcome) -> None:
            self._loading = False
            self._loading_path = ""
            self._load_handle = None
            self.last_outcome = outcome
            if outcome is not None and outcome.receipt is not None and outcome.receipt.ok:
                # 打开成功后刷新切换器等依赖活动源的控件。
                controller.notify_sources_changed()

        self._loading = True
        self._loading_path = str(path or "").strip()
        self.last_outcome = None
        self._load_handle = None
        try:
            handle = controller.begin_open_source_file(
                path,
                dispatch=self._dispatch,
                on_done=_on_done,
            )
        except Exception as exc:
            self._loading = False
            self._loading_path = ""
            controller.notify("error", f"打开数据文件失败：{exc}")
            return
        self._load_handle = handle
        if handle.done():
            self._loading = False
            self._loading_path = ""
            self._load_handle = None
            if self.last_outcome is None and handle.outcome is not None:
                self.last_outcome = handle.outcome
                if handle.outcome.receipt is not None and handle.outcome.receipt.ok:
                    controller.notify_sources_changed()

    def cancel_load(self) -> bool:
        """取消正在进行的异步加载；迟到结果不会再登记数据源。"""
        controller = self._controller
        if controller is None or not self._loading:
            return False
        cancelled = bool(controller.cancel_pending_load())
        if cancelled:
            from bandscope.builtin.data.ui_controller import OpenSourceOutcome

            path = self._loading_path
            self._loading = False
            self._loading_path = ""
            self._load_handle = None
            self.last_outcome = OpenSourceOutcome(
                cancelled=True,
                path=path,
                receipt=None,
                message="已取消加载数据源。",
            )
        return cancelled


class _SourceActionButton(QPushButton):
    """依赖活动数据源的顶栏操作按钮。"""

    def __init__(
        self,
        text: str,
        object_name: str,
        accessible_name: str,
        tooltip: str,
        parent=None,
        controller: Optional[Any] = None,
    ):
        super().__init__(text, parent)
        self.setObjectName(object_name)
        self.setAccessibleName(accessible_name)
        self.setToolTip(tooltip)
        self.setMinimumHeight(30)
        self._controller = controller
        self.clicked.connect(self._on_clicked)
        if controller is not None:
            controller.register_widget(self)
            self.refresh_sources()
        else:
            self.setEnabled(False)
            self.setToolTip("数据插件尚未激活")

    def refresh_sources(self) -> None:
        controller = self._controller
        if controller is None or getattr(controller, "closed", False):
            self.setEnabled(False)
            return
        has_source = bool(controller.active_source_id())
        self.setEnabled(has_source)
        if not has_source:
            self.setToolTip("请先打开数据源")

    def _action(self, controller: Any, window: Any) -> Any:
        raise NotImplementedError

    def _on_clicked(self, _checked: bool = False) -> None:
        controller = self._controller
        if controller is None:
            return
        try:
            self._action(controller, self.window())
        except Exception as exc:
            controller.notify("error", f"操作失败：{exc}")


class AxisAssignmentButton(_SourceActionButton):
    """打开源级轴分配对话框（事务经 ``DataService.reassign_axes/reset_axes``）。"""

    def __init__(self, parent=None, controller: Optional[Any] = None):
        super().__init__(
            "重新分配轴",
            "data_axis_assignment_button",
            "重新分配数据源轴",
            "修改当前数据源的轴角色、坐标来源与扫描轴信息。",
            parent,
            controller,
        )

    def _action(self, controller: Any, window: Any) -> Any:
        return controller.open_axis_dialog(window)


class DrawingRatioButton(_SourceActionButton):
    """打开绘制比例对话框（写入 ``DataService.set_drawing_ratio/reset_drawing_ratio``）。"""

    def __init__(self, parent=None, controller: Optional[Any] = None):
        super().__init__(
            "绘制比例",
            "data_drawing_ratio_button",
            "设置数据源绘制比例",
            "按坐标来源与单位推导默认绘制比例，并可手动拉伸。",
            parent,
            controller,
        )

    def _action(self, controller: Any, window: Any) -> Any:
        return controller.open_drawing_ratio_dialog(window)
