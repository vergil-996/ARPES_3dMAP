"""数据源界面控件：打开数据按钮、数据源切换器、轴分配/绘制比例入口。

控件不持有数据模型；全部操作委托给 :class:`bandscope.builtin.data.ui_controller.DataUiController`。
"""
from __future__ import annotations

from typing import Any, List, Optional, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QComboBox, QPushButton, QSizePolicy


class OpenDataButton(QPushButton):
    """顶栏 ``anchor:tb.open_data``：选择 NPZ / MAT 文件并经外壳命令加载。"""

    def __init__(self, parent=None, controller: Optional[Any] = None):
        super().__init__("打开数据", parent)
        self.setObjectName("data_open_button")
        self.setAccessibleName("打开数据文件")
        self.setToolTip("打开 NPZ 或 MAT 数据文件")
        self.setMinimumHeight(30)
        self._controller = controller
        self.file_picker = None
        self.last_outcome = None
        self.clicked.connect(self._on_clicked)
        if controller is not None:
            controller.register_widget(self)
            self.refresh_sources()
        else:
            self.setEnabled(False)
            self.setToolTip("数据插件尚未激活")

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

        return choose_open_path(self)

    def _on_clicked(self, _checked: bool = False) -> None:
        controller = self._controller
        if controller is None:
            return
        try:
            path = self._choose_path()
            self.last_outcome = controller.open_source_file(self, path)
        except Exception as exc:
            controller.notify("error", f"打开数据文件失败：{exc}")
            return
        # 打开成功后刷新切换器等依赖活动源的控件。
        controller.notify_sources_changed()


class SourceSwitcherWidget(QComboBox):
    """顶栏 ``anchor:tb.source_switcher``：按工作区数据源列表切换活动数据源。"""

    def __init__(self, parent=None, controller: Optional[Any] = None):
        super().__init__(parent)
        self.setObjectName("data_source_switcher")
        self.setAccessibleName("数据源切换器")
        self.setToolTip("切换当前活动数据源")
        self.setMinimumWidth(160)
        self.setMinimumHeight(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._controller = controller
        self._updating = False
        self.currentIndexChanged.connect(self._on_index_changed)
        if controller is not None:
            controller.register_widget(self)
            self.refresh_sources()
        else:
            self.addItem("（数据源不可用）", None)
            self.setEnabled(False)

    def refresh_sources(self) -> None:
        self._updating = True
        blocker = self.blockSignals(True)
        try:
            self.clear()
            controller = self._controller
            if controller is None or getattr(controller, "closed", False):
                self.addItem("（数据源不可用）", None)
                self.setEnabled(False)
                return
            try:
                records = list(controller.list_source_items())
            except Exception:
                records = []
            if not records:
                self.addItem("（无数据源）", None)
                self.setEnabled(False)
                self.setToolTip("尚未加载数据源")
                return
            active = controller.active_source_id()
            active_index = 0
            lines: List[str] = []
            for index, record in enumerate(records):
                source_id = str(getattr(record, "source_id", "") or "")
                display_name = str(getattr(record, "display_name", "") or source_id)
                self.addItem(display_name, source_id)
                if source_id and str(source_id) == str(active):
                    active_index = index
                path = getattr(record, "file_path", None)
                lines.append(f"{display_name}" + (f"：{path}" if path else ""))
            self.setEnabled(True)
            self.setCurrentIndex(active_index)
            self.setToolTip("已加载的数据源：\n" + "\n".join(lines))
        finally:
            self.blockSignals(blocker)
            self._updating = False

    def _on_index_changed(self, index: int) -> None:
        if self._updating:
            return
        controller = self._controller
        if controller is None or getattr(controller, "closed", False) or index < 0:
            return
        source_id = self.itemData(index)
        if not source_id:
            return
        controller.switch_source(str(source_id))

    def source_id(self) -> str:
        data = self.currentData()
        return str(data) if data else ""

    def items(self) -> List[Tuple[str, str]]:
        return [
            (str(self.itemData(index)), self.itemText(index))
            for index in range(self.count())
            if self.itemData(index)
        ]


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
